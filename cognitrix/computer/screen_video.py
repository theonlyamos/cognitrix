"""Recording a screen as a video with ffmpeg, on the machine that shows it.

Used where the screen is: the sandbox desktop's worker (x11grab of its own
DISPLAY) and a paired PC (gdigrab on Windows, x11grab on Linux). The engine
starts and stops it there and reads the file back in pieces
(cognitrix/computer/run_video.py).

About 5 frames a second, at most 1280 wide, H.264 in a fragmented MP4 (or VP8
in WebM when ffmpeg has no x264), so a recording cut off by a crash still
plays. ffmpeg also gets ``-t``: it ends by itself at the longest allowed
length, even if nobody stops it.

Standard library only: the sandbox image ships just ``cognitrix.computer``.
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from typing import Any

FPS = 5
MAX_WIDTH = 1280
READ_MAX = 4 << 20  # the most one read hands back
STOP_WAIT_S = 8.0
# A stopped recording's file waits this long to be read back before it is deleted.
KEEP_UNREAD_S = 600.0
MAX_BYTES = 500 * 1024 * 1024
"""ffmpeg's own file size limit (-fs), as large as the server keeps (recordings.MAX_BYTES)."""


class VideoUnavailable(Exception):
    """This machine can't record its screen (no ffmpeg, no screen, no encoder)."""


def _host_env() -> dict[str, str]:
    env = dict(os.environ)
    try:
        from cognitrix.common.encoding import strip_pyinstaller_env
    except ImportError:
        return env
    return strip_pyinstaller_env(env)


def screen_input(platform: str | None = None, env: dict[str, str] | None = None,
                 fps: float = FPS) -> list[str]:
    """ffmpeg's input arguments for this machine's whole screen. Raises
    VideoUnavailable where there is none to grab."""
    platform = platform or sys.platform
    env = os.environ if env is None else env
    rate = str(fps)
    if platform == 'win32':
        return ['-f', 'gdigrab', '-framerate', rate, '-draw_mouse', '1', '-i', 'desktop']
    if platform.startswith('linux'):
        display = env.get('DISPLAY')
        if not display:
            raise VideoUnavailable('no X display to record')
        return ['-f', 'x11grab', '-framerate', rate, '-draw_mouse', '1', '-i', display]
    raise VideoUnavailable(f'screen recording is not supported on {platform}')


def live_frame_args(fps: float = FPS, max_width: int = MAX_WIDTH,
                    platform: str | None = None, env: dict[str, str] | None = None) -> list[str]:
    """ffmpeg arguments to stream scaled MJPEG frames to stdout for local change detection."""
    source = screen_input(platform=platform, env=env, fps=fps)
    scale = f"scale='trunc(min({int(max_width)},iw)/2)*2':-2"
    return ['-hide_banner', '-loglevel', 'error', *source, '-vf', scale,
            '-f', 'image2pipe', '-vcodec', 'mjpeg', '-q:v', '5', 'pipe:1']


def encoder_args(encoders: str, max_seconds: float, max_bytes: int = MAX_BYTES) -> tuple[list[str], str, str]:
    """(output arguments, file extension, mime type) for the encoders ffmpeg lists."""
    scale = ['-vf', f"scale='trunc(min({MAX_WIDTH},iw)/2)*2':-2", '-pix_fmt', 'yuv420p']
    limit = ['-t', str(int(max_seconds))] if max_seconds and max_seconds > 0 else []
    if max_bytes and max_bytes > 0:
        limit += ['-fs', str(int(max_bytes))]
    if 'libx264' in encoders:
        return ([*scale, '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '32', '-g', str(FPS * 2),
                 # Fragmented: every few seconds is playable on its own.
                 '-movflags', 'frag_keyframe+empty_moov+default_base_moof', *limit, '-f', 'mp4'],
                'mp4', 'video/mp4')
    if 'libvpx' in encoders:
        return ([*scale, '-c:v', 'libvpx', '-deadline', 'realtime', '-cpu-used', '8', '-crf', '32',
                 '-b:v', '1M', '-g', str(FPS * 2), *limit, '-f', 'webm'],
                'webm', 'video/webm')
    raise VideoUnavailable('ffmpeg has neither libx264 nor libvpx')


class ScreenVideo:
    """One screen recording running at a time on this machine.

    Each recording has a ``token`` (its caller's name for it): stop, read and
    discard act only on the recording with that token, so a late clean-up from
    an older recording can't end a newer one. A stopped recording's file is
    kept until it is read back and discarded (or ``KEEP_UNREAD_S``), while a
    new one may already be recording. Calls may come from several threads at
    once (a paired PC's worker threads, the sandbox worker): every change of
    state holds one lock."""

    def __init__(self, input_args: Callable[[], list[str]] | None = None, *,
                 which: Callable[[str], str | None] = shutil.which,
                 popen: Callable[..., Any] = subprocess.Popen,
                 run: Callable[..., Any] = subprocess.run,
                 clock: Callable[[], float] = time.monotonic,
                 max_bytes: int = MAX_BYTES):
        self._input_args = input_args or screen_input
        self._which = which
        self._popen = popen
        self._run = run
        self._clock = clock
        self._max_bytes = max_bytes
        self._lock = threading.RLock()
        self._current: _Take | None = None
        self._kept: dict[str, _Take] = {}

    @property
    def running(self) -> bool:
        take = self._current
        return take is not None and take.proc is not None and take.proc.poll() is None

    @property
    def token(self) -> str:
        """The running recording's token ('' when none)."""
        take = self._current
        return take.token if take is not None and self.running else ''

    def start(self, max_seconds: float = 0, token: str = '') -> dict:
        """Start recording. Raises VideoUnavailable when it can't, or when
        another recording is running here (busy)."""
        with self._lock:
            if self.running:
                raise VideoUnavailable('already recording')
            if self._current is not None:  # ffmpeg ended by itself (-t, -fs): keep its file
                self._keep(self._current)
                self._current = None
            self._forget_old()
            ffmpeg = self._which('ffmpeg')
            if not ffmpeg:
                raise VideoUnavailable('ffmpeg is not installed')
            source = self._input_args()
            env = _host_env()
            try:
                listed = self._run([ffmpeg, '-hide_banner', '-encoders'], capture_output=True, timeout=15, env=env)
                encoders = (listed.stdout or b'').decode('utf-8', 'replace')
            except (OSError, subprocess.SubprocessError) as exc:
                raise VideoUnavailable(f"couldn't run ffmpeg: {exc}") from None
            out_args, ext, mime = encoder_args(encoders, max_seconds, self._max_bytes)
            folder = tempfile.mkdtemp(prefix='cognitrix-video-')
            path = os.path.join(folder, f'screen.{ext}')
            try:
                # In this process's group (no new session): when the worker is
                # stopped, ffmpeg goes with it.
                proc = self._popen([ffmpeg, '-hide_banner', '-loglevel', 'error', '-y', *source, *out_args, path],
                                   stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
            except OSError as exc:
                shutil.rmtree(folder, ignore_errors=True)
                raise VideoUnavailable(f"couldn't start ffmpeg: {exc}") from None
            self._current = _Take(str(token or ''), proc, folder, path, mime, self._clock(), float(max_seconds or 0))
            return {'recording': True, 'mime': mime, 'token': self._current.token}

    def stop(self, token: str | None = None, wait_s: float = STOP_WAIT_S) -> dict:
        """Stop cleanly ('q', then an interrupt, then kill) and say what is left.
        ``token`` None: whatever is recording (the person's own Stop, a pause)."""
        with self._lock:
            take = self._find(token)
            if take is None:
                return {'size': 0, 'mime': '', 'duration_s': 0.0}
            if take is self._current:
                self._current = None
                if take.proc is not None:
                    take.duration = max(0.0, self._clock() - take.started)
                    if take.limit > 0:  # ffmpeg stopped itself there
                        take.duration = min(take.duration, take.limit)
                    _end(take.proc, wait_s)
                    take.proc = None
                self._keep(take)
            size = os.path.getsize(take.path) if take.path and os.path.exists(take.path) else 0
            return {'size': size, 'mime': take.mime, 'duration_s': round(take.duration, 1)}

    def read(self, offset: int, length: int, token: str | None = None) -> bytes:
        with self._lock:
            take = self._find(token, kept_first=True)
            path = take.path if take is not None else ''
        if not path or not os.path.exists(path):
            return b''
        with open(path, 'rb') as fh:
            fh.seek(max(0, int(offset)))
            return fh.read(max(0, min(int(length), READ_MAX)))

    def discard(self, token: str | None = None) -> None:
        """Stop (if it records) and delete the recording with ``token``;
        None: every recording here (pause, revoked powers)."""
        with self._lock:
            takes = [self._current, *self._kept.values()] if token is None else [self._find(token, kept_first=True)]
            for take in takes:
                if take is None:
                    continue
                if take is self._current:
                    self._current = None
                    if take.proc is not None:
                        _end(take.proc, STOP_WAIT_S)
                        take.proc = None
                self._kept.pop(take.token, None)
                shutil.rmtree(take.folder, ignore_errors=True)

    def _find(self, token: str | None, kept_first: bool = False) -> _Take | None:
        if token is None:
            if self._current is not None:
                return self._current
            return max(self._kept.values(), key=lambda t: t.stopped, default=None)
        token = str(token)
        current = self._current if self._current is not None and self._current.token == token else None
        kept = self._kept.get(token)
        return (kept or current) if kept_first else (current or kept)

    def _keep(self, take: _Take) -> None:
        take.stopped = self._clock()
        old = self._kept.pop(take.token, None)
        if old is not None and old is not take:
            shutil.rmtree(old.folder, ignore_errors=True)
        self._kept[take.token] = take

    def _forget_old(self) -> None:
        """Files nobody came back for (their caller went away)."""
        now = self._clock()
        for token, take in list(self._kept.items()):
            if now - take.stopped >= KEEP_UNREAD_S:
                self._kept.pop(token, None)
                shutil.rmtree(take.folder, ignore_errors=True)


class _Take:
    """One recording here: its ffmpeg (while running) and its file."""

    def __init__(self, token: str, proc: Any, folder: str, path: str, mime: str, started: float, limit: float):
        self.token, self.proc, self.folder, self.path, self.mime = token, proc, folder, path, mime
        self.started, self.limit = started, limit
        self.duration = 0.0
        self.stopped = 0.0


def _end(proc: Any, wait_s: float) -> None:
    """ffmpeg finishes its file on 'q'; an interrupt also lets it; kill is the last resort."""
    try:
        if proc.stdin is not None:
            proc.stdin.write(b'q')
            proc.stdin.flush()
            proc.stdin.close()
    except (OSError, ValueError):
        pass
    if _waited(proc, wait_s):
        return
    # Not on Windows: a Ctrl+C event would reach this whole console, us included.
    if sys.platform != 'win32':
        try:
            proc.send_signal(signal.SIGINT)
        except (OSError, ValueError):
            pass
        if _waited(proc, wait_s / 2):
            return
    try:
        proc.kill()
    except OSError:
        pass
    _waited(proc, 5)


def _waited(proc: Any, seconds: float) -> bool:
    try:
        proc.wait(timeout=seconds)
        return True
    except subprocess.TimeoutExpired:
        return False
