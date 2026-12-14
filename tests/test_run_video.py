"""Screen videos of recorded runs (cognitrix/computer/run_video.py, screen_video.py)."""
import asyncio
import logging
import subprocess
import sys
import types

import pytest

from cognitrix.computer import run_video
from cognitrix.computer.screen_video import ScreenVideo, VideoUnavailable
from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context


class FakeProc:
    def __init__(self):
        self.stdin = types.SimpleNamespace(written=b'', write=self._write, flush=lambda: None, close=lambda: None)
        self.done = False
        self.signals = []

    def _write(self, data):
        self.stdin.written += data
        self.done = True  # ffmpeg finishes its file on 'q'

    def poll(self):
        return 0 if self.done else None

    def wait(self, timeout=None):
        if not self.done:
            raise subprocess.TimeoutExpired('ffmpeg', timeout)
        return 0

    def send_signal(self, sig):
        self.signals.append(sig)

    def kill(self):
        self.done = True


def _video(which='/usr/bin/ffmpeg', encoders=b' V..... libx264 H.264\n'):
    procs = []

    def popen(args, **kwargs):
        procs.append((args, FakeProc()))
        return procs[-1][1]

    video = ScreenVideo(lambda: ['-f', 'x11grab', '-i', ':1'], which=lambda name: which, popen=popen,
                        run=lambda *a, **k: types.SimpleNamespace(stdout=encoders))
    return video, procs


def test_screen_video_starts_once_and_stops_with_q():
    video, procs = _video()
    out = video.start(max_seconds=600)
    assert out['mime'] == 'video/mp4'
    args, proc = procs[0]
    assert ['-f', 'x11grab', '-i', ':1'] == args[args.index('-f'):args.index('-f') + 4]
    assert 'libx264' in args and 'frag_keyframe+empty_moov+default_base_moof' in args
    assert args[args.index('-t') + 1] == '600'
    with pytest.raises(VideoUnavailable):
        video.start()  # one at a time
    info = video.stop()
    assert proc.stdin.written == b'q' and not proc.signals
    assert info['mime'] == 'video/mp4' and not video.running
    with pytest.raises(VideoUnavailable):
        video.start()  # the stopped file isn't read back yet
    video.discard()
    video.start()
    video.discard()


def test_screen_video_falls_back_to_vp8():
    video, procs = _video(encoders=b' V..... libvpx VP8\n')
    assert video.start()['mime'] == 'video/webm'
    assert 'libvpx' in procs[0][0]
    video.discard()


def test_screen_video_without_ffmpeg():
    video, procs = _video(which=None)
    with pytest.raises(VideoUnavailable, match='ffmpeg'):
        video.start()
    assert not procs


class FakeScreen:
    label = 'fake'

    def __init__(self, data=b'', missing=False):
        self.data, self.missing = data, missing
        self.calls = []

    async def start(self, max_seconds):
        self.calls.append('start')
        if self.missing:
            raise run_video._Unavailable('ffmpeg is not installed')

    async def stop(self):
        self.calls.append('stop')
        return {'size': len(self.data), 'duration_s': 2.0}

    async def read(self, offset):
        return self.data[offset:offset + 3]

    async def discard(self):
        self.calls.append('discard')


@pytest.fixture
def server(monkeypatch):
    calls = []
    mod = types.ModuleType('cognitrix.recordings')
    mod.should_record = lambda user_id, run_id=None, chat_id=None: True

    async def start(user_id, run_id=None, chat_id=None, source='desktop'):
        calls.append(('start', run_id, source))
        return types.SimpleNamespace(id='rec1')

    mod.start = start
    mod.append = lambda rec, n, data: calls.append(('append', rec.id, n, data)) or rec
    mod.finish = lambda rec, duration_s=None: calls.append(('finish', rec.id, duration_s))
    mod.MAX_SECONDS = 300
    monkeypatch.setitem(sys.modules, 'cognitrix.recordings', mod)
    monkeypatch.setattr(run_video, '_live', {})
    monkeypatch.setattr(run_video, '_done', {})
    monkeypatch.setattr(run_video, '_warned', set())
    monkeypatch.setattr(run_video, 'UPLOAD_CHUNK', 4)
    return calls


def _in_run(run_id):
    return set_execution_context(ToolExecutionContext(user_id='u1', run_id=run_id, session_id='s1'))


async def test_one_recorder_per_run_and_saved_when_it_ends(server, monkeypatch):
    screen = FakeScreen(b'0123456789')
    made = []
    monkeypatch.setattr(run_video, '_screen_for', lambda *a: made.append(1) or screen)
    token = _in_run('r1')
    try:
        run_video.note_window_call('Look At Window', {})
        run_video.note_window_call('Click Element', {})
        await asyncio.sleep(0)
    finally:
        reset_execution_context(token)
    assert len(made) == 1 and screen.calls == ['start']
    await run_video.end_run('r1')
    assert screen.calls == ['start', 'stop', 'discard']
    assert server == [('start', 'r1', 'desktop'), ('append', 'rec1', 0, b'0123'), ('append', 'rec1', 1, b'4567'),
                      ('append', 'rec1', 2, b'89'), ('finish', 'rec1', 2.0)]
    assert not run_video._live
    # The run is over: no second recorder for it.
    token = _in_run('r1')
    try:
        run_video.note_window_call('Look At Window', {})
    finally:
        reset_execution_context(token)
    assert len(made) == 1


async def test_missing_ffmpeg_is_skipped_quietly(server, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger='cognitrix.recordings')
    screen = FakeScreen(missing=True)
    monkeypatch.setattr(run_video, '_screen_for', lambda *a: screen)
    token = _in_run('r2')
    try:
        run_video.note_window_call('Open App', {})
        await asyncio.sleep(0)
    finally:
        reset_execution_context(token)
    await asyncio.sleep(0)
    assert not run_video._live  # nothing left to stop
    assert run_video.end_run('r2') is None
    assert screen.calls == ['start']
    assert server == []  # nothing told to the server
    assert 'ffmpeg is not installed' in caplog.text


def test_not_a_window_tool_records_nothing(monkeypatch):
    called = []
    monkeypatch.setattr(run_video, '_spawn', lambda coro: called.append(coro) or coro.close())
    token = _in_run('r3')
    try:
        run_video.note_window_call('Bash', {})
    finally:
        reset_execution_context(token)
    assert not called
