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
import time
from collections.abc import Callable
from typing import Any

FPS = 5
MAX_WIDTH = 1280
READ_MAX = 4 << 20  # the most one read hands back
STOP_WAIT_S = 8.0
# A stopped recording waits this long to be read back before another may replace it.
KEEP_UNREAD_S = 600.0


class VideoUnavailable(Exception):
    """This machine can't record its screen (no ffmpeg, no screen, no encoder)."""


def screen_input(platform: str | None = None, env: dict[str, str] | None = None) -> list[str]:
    """ffmpeg's input arguments for this machine's whole screen. Raises
    VideoUnavailable where there is none to grab."""
    platform = platform or sys.platform
    env = os.environ if env is None else env
    if platform == 'win32':
        return ['-f', 'gdigrab', '-framerate', str(FPS), '-draw_mouse', '1', '-i', 'desktop']
    if platform.startswith('linux'):
        display = env.get('DISPLAY')
        if not display:
            raise VideoUnavailable('no X display to record')
        return ['-f', 'x11grab', '-framerate', str(FPS), '-draw_mouse', '1', '-i', display]
    raise VideoUnavailable(f'screen recording is not supported on {platform}')


def encoder_args(encoders: str, max_seconds: float) -> tuple[list[str], str, str]:
    """(output arguments, file extension, mime type) for the encoders ffmpeg lists."""
    scale = ['-vf', f"scale='trunc(min({MAX_WIDTH},iw)/2)*2':-2", '-pix_fmt', 'yuv420p']
    limit = ['-t', str(int(max_seconds))] if max_seconds and max_seconds > 0 else []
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
    """One screen recording at a time on this machine."""

    def __init__(self, input_args: Callable[[], list[str]] | None = None, *,
                 which: Callable[[str], str | None] = shutil.which,
                 popen: Callable[..., Any] = subprocess.Popen,
                 run: Callable[..., Any] = subprocess.run,
                 clock: Callable[[], float] = time.monotonic):
        self._input_args = input_args or screen_input
        self._which = which
        self._popen = popen
        self._run = run
        self._clock = clock
        self.proc: Any = None
        self.path = ''
        self.mime = ''
        self._folder = ''
        self._started = 0.0
        self._duration = 0.0
        self._limit = 0.0
        self._stopped = 0.0

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, max_seconds: float = 0) -> dict:
        """Start recording. Raises VideoUnavailable when it can't."""
        if self.running:
            raise VideoUnavailable('already recording')
        if self._folder and self._clock() - self._stopped < KEEP_UNREAD_S:
            raise VideoUnavailable('the last recording is still being saved')
        self.discard()  # one left over by a caller that went away
        ffmpeg = self._which('ffmpeg')
        if not ffmpeg:
            raise VideoUnavailable('ffmpeg is not installed')
        source = self._input_args()
        try:
            listed = self._run([ffmpeg, '-hide_banner', '-encoders'], capture_output=True, timeout=15)
            encoders = (listed.stdout or b'').decode('utf-8', 'replace')
        except (OSError, subprocess.SubprocessError) as exc:
            raise VideoUnavailable(f"couldn't run ffmpeg: {exc}") from None
        out_args, ext, self.mime = encoder_args(encoders, max_seconds)
        self._folder = tempfile.mkdtemp(prefix='cognitrix-video-')
        self.path = os.path.join(self._folder, f'screen.{ext}')
        try:
            # In this process's group (no new session): when the worker is
            # stopped, ffmpeg goes with it.
            self.proc = self._popen([ffmpeg, '-hide_banner', '-loglevel', 'error', '-y', *source, *out_args,
                                     self.path], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        except OSError as exc:
            self.discard()
            raise VideoUnavailable(f"couldn't start ffmpeg: {exc}") from None
        self._started = self._clock()
        self._duration = 0.0
        self._limit = float(max_seconds or 0)
        return {'recording': True, 'mime': self.mime}

    def stop(self, wait_s: float = STOP_WAIT_S) -> dict:
        """Stop cleanly ('q', then an interrupt, then kill) and say what is left."""
        proc, self.proc = self.proc, None
        if proc is not None:
            self._duration = max(0.0, self._clock() - self._started)
            if self._limit > 0:  # ffmpeg stopped itself there
                self._duration = min(self._duration, self._limit)
            _end(proc, wait_s)
            self._stopped = self._clock()
        size = os.path.getsize(self.path) if self.path and os.path.exists(self.path) else 0
        return {'size': size, 'mime': self.mime, 'duration_s': round(self._duration, 1)}

    def read(self, offset: int, length: int) -> bytes:
        if not self.path or not os.path.exists(self.path):
            return b''
        with open(self.path, 'rb') as fh:
            fh.seek(max(0, int(offset)))
            return fh.read(max(0, min(int(length), READ_MAX)))

    def discard(self) -> None:
        if self.running:
            self.stop()
        if self._folder:
            shutil.rmtree(self._folder, ignore_errors=True)
        self._folder = self.path = ''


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
