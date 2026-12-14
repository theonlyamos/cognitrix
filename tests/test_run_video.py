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
    out = video.start(max_seconds=600, token='a')
    assert out['mime'] == 'video/mp4'
    args, proc = procs[0]
    assert ['-f', 'x11grab', '-i', ':1'] == args[args.index('-f'):args.index('-f') + 4]
    assert 'libx264' in args and 'frag_keyframe+empty_moov+default_base_moof' in args
    assert args[args.index('-t') + 1] == '600'
    assert int(args[args.index('-fs') + 1]) > 0  # the file can't grow past what the server keeps
    with pytest.raises(VideoUnavailable):
        video.start(token='b')  # one at a time: busy
    video.stop('b')  # an older or other caller's stop ends nothing
    assert video.running and not proc.stdin.written
    info = video.stop('a')
    assert proc.stdin.written == b'q' and not proc.signals
    assert info['mime'] == 'video/mp4' and not video.running
    # The next recording may start while the last is still being read back.
    video.start(token='c')
    assert len(procs) == 2 and video.token == 'c'
    video.discard('a')  # the old one's clean up leaves the new one running
    assert video.running
    video.discard(None)  # a pause: everything stops and goes
    assert not video.running and procs[1][1].done


def test_screen_video_concurrent_starts_make_one_recorder():
    import threading

    gate = threading.Barrier(2)
    procs = []

    def popen(args, **kwargs):
        procs.append(FakeProc())
        return procs[-1]

    def run(*a, **k):
        try:
            gate.wait(timeout=0.5)  # both inside encoder detection at once, if the lock let them
        except threading.BrokenBarrierError:
            pass
        return types.SimpleNamespace(stdout=b' V..... libx264 H.264\n')

    video = ScreenVideo(lambda: ['-f', 'x11grab', '-i', ':1'], which=lambda name: '/usr/bin/ffmpeg', popen=popen, run=run)
    results = []

    def go(token):
        try:
            video.start(token=token)
            results.append(token)
        except VideoUnavailable:
            results.append('busy')

    threads = [threading.Thread(target=go, args=(t,)) for t in ('x', 'y')]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(procs) == 1 and results.count('busy') == 1
    video.discard(None)
    assert all(p.done for p in procs)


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
    source = 'sandbox'

    def __init__(self, data=b'', missing=False, short=False):
        self.data, self.missing, self.short = data, missing, short
        self.calls = []

    async def start(self, max_seconds, token):
        self.calls.append('start')
        if self.missing:
            raise run_video._Unavailable('ffmpeg is not installed')

    async def stop(self, token):
        self.calls.append('stop')
        return {'size': len(self.data) + (4 if self.short else 0), 'duration_s': 2.0}

    async def read(self, offset, token):
        return self.data[offset:offset + 3]

    async def discard(self, token):
        self.calls.append('discard')


class Calls(list):
    mod = None


@pytest.fixture
def server(monkeypatch):
    calls = Calls()
    mod = types.ModuleType('cognitrix.recordings')
    mod.on = True
    mod.should_record = lambda user_id, run_id=None, chat_id=None: mod.on

    async def start(user_id, run_id=None, chat_id=None, source='desktop'):
        calls.append(('start', run_id, source))
        return types.SimpleNamespace(id='rec1')

    mod.start = start
    mod.append = lambda rec, n, data: calls.append(('append', rec.id, n, data)) or rec
    mod.finish = lambda rec, duration_s=None, complete=True: calls.append(('finish', rec.id, duration_s, complete))
    mod.MAX_SECONDS = 300
    monkeypatch.setitem(sys.modules, 'cognitrix.recordings', mod)
    monkeypatch.setattr(run_video, '_live', {})
    monkeypatch.setattr(run_video, '_done', {})
    monkeypatch.setattr(run_video, '_skipped', {})
    calls.mod = mod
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
    assert screen.calls == ['start']  # one recorder for the run on this screen
    await run_video.end_run('r1')
    assert screen.calls == ['start', 'stop', 'discard']
    assert server == [('start', 'r1', 'sandbox'), ('append', 'rec1', 0, b'0123'), ('append', 'rec1', 1, b'4567'),
                      ('append', 'rec1', 2, b'89'), ('finish', 'rec1', 2.0, True)]
    assert not run_video._live
    # The run is over: no second recorder for it.
    token = _in_run('r1')
    try:
        run_video.note_window_call('Look At Window', {})
    finally:
        reset_execution_context(token)
    await asyncio.sleep(0)
    assert screen.calls == ['start', 'stop', 'discard']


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


class _Screen(FakeScreen):
    def __init__(self, label, data=b'0123456789', **kw):
        super().__init__(data, **kw)
        self.label = label


def _in_chat(chat_id='c1'):
    return set_execution_context(ToolExecutionContext(user_id='u1', session_id=chat_id))


async def test_turned_off_elsewhere_stops_the_capture(server, monkeypatch):
    # The switch was flipped in another process: the recorder sees the stored chat.
    monkeypatch.setattr(run_video, 'WATCH_S', 0.01)
    screen = _Screen('pc:1')
    monkeypatch.setattr(run_video, '_screen_for', lambda *a: screen)
    token = _in_chat()
    try:
        run_video.note_window_call('Click Element', {})
    finally:
        reset_execution_context(token)
    await asyncio.sleep(0.02)
    assert screen.calls == ['start']
    server.mod.on = False
    for _ in range(50):
        await asyncio.sleep(0.01)
        if 'discard' in screen.calls:
            break
    assert screen.calls == ['start', 'stop', 'discard'] and not run_video._live
    assert server[-1] == ('finish', 'rec1', 2.0, True)


async def test_turned_on_later_in_the_turn_records(server, monkeypatch):
    screen = _Screen('pc:1')
    monkeypatch.setattr(run_video, '_screen_for', lambda *a: screen)
    server.mod.on = False
    token = _in_chat()
    try:
        run_video.note_window_call('Click Element', {})
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert screen.calls == []
        server.mod.on = True
        monkeypatch.setattr(run_video, 'RECHECK_S', 0)
        run_video.note_window_call('Click Element', {})
        await asyncio.sleep(0)
    finally:
        reset_execution_context(token)
    await asyncio.sleep(0)
    assert screen.calls == ['start']
    await run_video.end_chat('c1')


async def test_paired_pc_switched_off_waits_for_the_person_to_allow_it_in_the_chat(server, monkeypatch):
    class PcScreen(_Screen):
        source = 'desktop'
        person_allowed = False

        async def start(self, max_seconds, token):
            self.calls.append(('start', self.person_allowed))
            if not self.person_allowed:
                raise run_video._Unavailable('Screen recording is switched off on this PC.')

    screen = PcScreen('pc:1')
    monkeypatch.setattr(run_video, '_screen_for', lambda *a: screen)
    monkeypatch.setattr(run_video, 'RECHECK_S', 0)
    server.mod.allowed = False
    server.mod.whole_screen_allowed = lambda user_id, chat_id=None: server.mod.allowed
    token = _in_chat()
    try:
        run_video.note_window_call('Click Element', {})
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert screen.calls == [('start', False)] and not any(c[0] == 'start' for c in server)
        server.mod.allowed = True  # the person allowed the Record Screen card
        run_video.note_window_call('Click Element', {})
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    finally:
        reset_execution_context(token)
    assert screen.calls[-1] == ('start', True) and ('start', None, 'desktop') in server
    await run_video.end_chat('c1')


async def test_next_turn_records_while_the_last_uploads_and_two_screens_both_record(server, monkeypatch):
    screens = {'a': _Screen('sandbox:u1:a'), 'b': _Screen('sandbox:u1:b')}
    pick = {'now': 'a'}
    monkeypatch.setattr(run_video, '_screen_for', lambda *a: screens[pick['now']])
    token = _in_run('r9')
    try:
        run_video.note_window_call('Click Element', {})
        pick['now'] = 'b'  # the run moves to another agent's desktop
        run_video.note_window_call('Click Element', {})
        await asyncio.sleep(0)
    finally:
        reset_execution_context(token)
    await asyncio.sleep(0)
    assert screens['a'].calls == ['start'] and screens['b'].calls == ['start']
    await run_video.end_run('r9')
    assert screens['a'].calls[-1] == 'discard' and screens['b'].calls[-1] == 'discard'

    # A chat turn ends; its upload is slow; the next turn's one window call still records.
    slow = _Screen('pc:2')
    release = asyncio.Event()
    real_read = slow.read

    async def read(offset, token):
        await release.wait()
        return await real_read(offset, token)
    slow.read = read
    monkeypatch.setattr(run_video, '_screen_for', lambda *a: slow)
    token = _in_chat('c2')
    try:
        run_video.note_window_call('Click Element', {})
        await asyncio.sleep(0)
    finally:
        reset_execution_context(token)
    await asyncio.sleep(0)
    saving = run_video.end_chat('c2')
    await asyncio.sleep(0)
    token = _in_chat('c2')
    try:
        run_video.note_window_call('Click Element', {})  # the next turn, during the upload
        await asyncio.sleep(0)
    finally:
        reset_execution_context(token)
    await asyncio.sleep(0)
    assert slow.calls.count('start') == 2
    release.set()
    await saving
    await run_video.end_chat('c2')


async def test_a_short_read_is_saved_as_incomplete(server, monkeypatch):
    monkeypatch.setattr(run_video.asyncio, 'sleep', _no_wait(asyncio.sleep))
    screen = _Screen('pc:3', short=True)
    monkeypatch.setattr(run_video, '_screen_for', lambda *a: screen)
    token = _in_run('r10')
    try:
        run_video.note_window_call('Click Element', {})
        await asyncio.sleep(0)
    finally:
        reset_execution_context(token)
    await asyncio.sleep(0)
    await run_video.end_run('r10')
    assert server[-1] == ('finish', 'rec1', None, False)


def _no_wait(real):
    async def sleep(seconds, *a, **k):
        await real(0)
    return sleep


async def test_worker_waits_for_the_upload(server, monkeypatch):
    # A task worker's loop runs only while a job runs: the run's end waits for its video.
    screen = _Screen('pc:4')
    monkeypatch.setattr(run_video, '_screen_for', lambda *a: screen)
    token = _in_run('r11')
    try:
        run_video.note_window_call('Click Element', {})
        await asyncio.sleep(0)
    finally:
        reset_execution_context(token)
    await asyncio.sleep(0)
    saving = run_video.end_run('r11')
    await run_video.wait_saved(saving, timeout=5)
    assert saving.done() and screen.calls[-1] == 'discard'


async def test_paired_pc_ends_its_video_when_paused_or_record_is_off(monkeypatch):
    import json

    from cognitrix.computer.paired import connector

    video, procs = _video()
    monkeypatch.setattr(connector, '_video', video)
    cfg = {'paused': False, 'powers': ['files', 'apps', 'record'], 'folders': [{'path': '/tmp', 'writable': True}]}

    async def call(action, cfg=cfg, **args):
        return await connector.run_call(cfg, {'id': 1, 'tool': '__screen_video__',
                                              'args': {'action': action, 'token': 't1', **args}})

    no_record = {**cfg, 'powers': ['files', 'apps']}
    off = await call('start', cfg=no_record)
    assert off['error'] == 'unavailable' and 'switched off' in off['message']  # the owner didn't allow it
    # ...unless they allowed it in the chat (the Record Screen card).
    assert (await call('start', cfg=no_record, person_allowed=True))['ok'] and connector.screen_recording()
    assert (await call('discard'))['ok'] and not connector.screen_recording()
    assert (await call('start'))['ok'] and connector.screen_recording()
    paused = {**cfg, 'paused': True}
    # Paused: nothing new starts, but stopping and deleting still work.
    out = await call('stop', cfg=paused)
    assert out['ok'] and json.loads(out['text'])['size'] == 0 and not connector.screen_recording()
    assert (await call('discard', cfg=paused))['ok']
    # The device that started it went away, or the owner paused: it stops here.
    assert (await call('start'))['ok']
    connector.link_lost('someone else')
    assert connector.screen_recording()
    connector.stop_screen_video()
    assert not connector.screen_recording() and all(p.done for _, p in procs)
