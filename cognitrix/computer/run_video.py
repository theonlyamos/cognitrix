"""A video of the screen an agent works on, during runs that are recorded.

The first window tool call of a task run (or of a chat turn) that should be
recorded starts ffmpeg on the machine that owns the screen
(cognitrix/computer/screen_video.py):

- the agent's sandbox desktop: its worker records its own DISPLAY
  (computer/sandbox/worker.py, ``video_*``);
- a paired PC: the PC records its own screen
  (computer/paired/connector.py, ``__screen_video__``).

It stops when the run or turn ends (cancelled ones too), when recording is
turned off for the chat (checked every few seconds against the stored chat, so
a switch flipped in another process or on another device is seen too), or at
the longest length the server allows; then the file is read back in pieces and
handed to the server's recordings (``cognitrix.recordings``: ``should_record``,
``start``, ``append``, ``finish``).

One recorder per run or chat turn and screen: a run that works on two
agents' sandbox desktops records both. A recorder leaves the list of live ones
as soon as it stops capturing, so the chat's next turn can record while the
last one is still uploading (each recording on a screen has its own token
there). A turn that wasn't recorded asks again after ``RECHECK_S``, so turning
recording on mid-turn takes effect.

Recording must never slow or break the window tools: everything runs in the
background, and every failure is logged and swallowed. A screen that can't
record (no ffmpeg there, an old sandbox image or PC) is logged once.
"""
from __future__ import annotations

import asyncio
import base64
import importlib
import inspect
import json
import logging
import time
import uuid
from typing import Any

logger = logging.getLogger('cognitrix.recordings')

UPLOAD_CHUNK = 1 << 20  # bytes per append()
SANDBOX_READ = 1 << 20
PC_READ = 128 << 10  # a PC's answer is cut at 200k characters (paired.MAX_RESULT_CHARS)
DEFAULT_MAX_S = 1800  # when the server doesn't say
HARD_MAX_S = 3600  # ffmpeg's own limit, so it ends even if nobody stops it
WATCH_S = 3.0  # how often a recorder checks recording is still on
RECHECK_S = 10.0  # a turn not recorded asks again after this long
READ_TRIES = 3
APPEND_TRIES = 3  # a piece is resent this often before the video is saved as incomplete
UPLOAD_WAIT_S = 900.0  # how long a worker waits for a run's video to upload before it goes idle
_DONE_KEPT = 2000

# (kind, id, screen): runs and chat turns recorded per screen.
_live: dict[tuple[str, str, str], _Recording] = {}
# Ones already recorded, or that can't be (no ffmpeg there): no second recorder.
_done: dict[tuple[str, str, str], None] = {}
# Ones not recorded because recording was off: asked again after RECHECK_S.
_skipped: dict[tuple[str, str, str], float] = {}
_tasks: set[asyncio.Task] = set()
_warned: set[str] = set()


def _warn_once(key: str, message: str, *args: Any) -> None:
    if key not in _warned:
        _warned.add(key)
        logger.info(message, *args)


def _server() -> Any:
    try:
        recordings = importlib.import_module('cognitrix.recordings')
    except Exception:
        _warn_once('server', 'Screen videos are off: cognitrix.recordings is not available')
        return None
    return recordings


async def _call(fn: Any, *args: Any, **kwargs: Any) -> Any:
    out = fn(*args, **kwargs)
    return await out if inspect.isawaitable(out) else out


def _spawn(coro: Any) -> asyncio.Task | None:
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:  # no loop: nothing records here
        coro.close()
        return None
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


class _Unavailable(Exception):
    pass


class _SandboxScreen:
    """The agent's desktop in the user's sandbox."""

    source = 'sandbox'

    def __init__(self, user_id: str, agent_id: str | None):
        self.user_id, self.agent_id = user_id, agent_id
        self.label = f'sandbox:{user_id}:{agent_id or ""}'
        self._driver: Any = None

    async def _do(self, method: str, **args: Any) -> Any:
        def go():
            if self._driver is None:
                from cognitrix.computer.sandbox.client import get_manager
                self._driver = get_manager().driver(self.user_id, self.agent_id)
            return self._driver._call(method, **args)
        return await asyncio.to_thread(go)

    async def start(self, max_seconds: float, token: str) -> None:
        from cognitrix.computer import DriverError, Unsupported
        try:
            await self._do('video_start', max_seconds=max_seconds, token=token)
        except (Unsupported, DriverError) as exc:  # no ffmpeg, an old image, already recording
            raise _Unavailable(str(exc)) from None

    async def stop(self, token: str) -> dict:
        return await self._do('video_stop', token=token) or {}

    async def read(self, offset: int, token: str) -> bytes:
        out = await self._do('video_read', offset=offset, length=SANDBOX_READ, token=token) or {}
        return base64.b64decode(out.get('data') or '')

    async def discard(self, token: str) -> None:
        await self._do('video_discard', token=token)


class _PcScreen:
    """A paired PC's own screen."""

    source = 'desktop'

    def __init__(self, device_id: str):
        self.device_id = device_id
        # The person allowed its whole screen in this chat (Record Screen card).
        self.person_allowed = False
        self.label = f'pc:{device_id}'

    async def _do(self, action: str, **args: Any) -> dict:
        from cognitrix.computer.paired import APPS, SCREEN_VIDEO
        from cognitrix.computer.paired.hub import DeviceUnavailable, hub
        try:
            text = await hub.call(self.device_id, SCREEN_VIDEO, {'action': action, **args}, power=APPS, timeout=60)
        except DeviceUnavailable as exc:
            raise _Unavailable(str(exc)) from None
        try:
            out = json.loads(text)
        except ValueError:  # 'Error: ...': no ffmpeg there, or a PC from before screen videos
            raise _Unavailable(text[:300]) from None
        return out if isinstance(out, dict) else {}

    async def start(self, max_seconds: float, token: str) -> None:
        await self._do('start', max_seconds=max_seconds, token=token, person_allowed=self.person_allowed)

    async def stop(self, token: str) -> dict:
        return await self._do('stop', token=token)

    async def read(self, offset: int, token: str) -> bytes:
        out = await self._do('read', offset=offset, length=PC_READ, token=token)
        return base64.b64decode(out.get('data') or '')

    async def discard(self, token: str) -> None:
        await self._do('discard', token=token)


class _Recording:
    def __init__(self, key: tuple[str, str, str], user_id: str, run_id: str | None, chat_id: str | None, screen: Any):
        self.key, self.user_id, self.run_id, self.chat_id, self.screen = key, user_id, run_id, chat_id, screen
        self.token = uuid.uuid4().hex  # this recording's name on the screen's machine
        self.rec: Any = None  # the server's Recording
        self.recording = False  # ffmpeg runs there, for a recording the server knows
        self._began: asyncio.Task | None = None
        self._timer: asyncio.Task | None = None
        self._ended = False
        self._finished = False

    async def begin(self) -> None:
        server = _server()
        if server is None:
            return
        try:
            if not await _call(server.should_record, self.user_id, run_id=self.run_id, chat_id=self.chat_id):
                # Not now: this run or turn may be turned on later.
                _done.pop(self.key, None)
                _skipped[self.key] = time.monotonic()
                return
            if hasattr(self.screen, 'person_allowed') and self.chat_id:
                allowed = getattr(server, 'whole_screen_allowed', None)
                self.screen.person_allowed = bool(allowed and await _call(allowed, self.user_id, chat_id=self.chat_id))
            try:
                await self.screen.start(HARD_MAX_S, self.token)
            except _Unavailable as exc:
                if 'switched off' in str(exc):
                    # Its owner's switch is off: allowed later in the chat (Record Screen card)?
                    _done.pop(self.key, None)
                    _skipped[self.key] = time.monotonic()
                    return
                _warn_once(self.screen.label, 'No screen video for %s: %s', self.screen.label, exc)
                return
            try:
                self.rec = await _call(server.start, self.user_id, run_id=self.run_id, chat_id=self.chat_id,
                                       source=getattr(self.screen, 'source', 'desktop'))
                if getattr(self.rec, 'id', None) is None:
                    raise ValueError('the server gave no recording id')
            except Exception:
                logger.warning('Could not start a screen recording for %s', self.key, exc_info=True)
                await self._quietly(lambda: self.screen.discard(self.token))
                return
            self.recording = True
            limit = float(getattr(server, 'MAX_SECONDS', 0) or DEFAULT_MAX_S)
            self._timer = _spawn(self._watch(min(limit, HARD_MAX_S)))
        except Exception:
            logger.warning('Could not start the screen video for %s', self.key, exc_info=True)
        finally:
            # Nothing to stop later: let go of it now.
            if not self.recording and _live.get(self.key) is self:
                del _live[self.key]

    async def _watch(self, seconds: float) -> None:
        """End at the length limit, or as soon as recording is turned off
        (wherever that was done: the stored chat is what is checked)."""
        server = _server()
        deadline = time.monotonic() + seconds
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                await self.end('max_seconds')
                return
            await asyncio.sleep(min(WATCH_S, left))
            if self._ended:
                return
            try:
                still = await _call(server.should_record, self.user_id, run_id=self.run_id, chat_id=self.chat_id)
            except Exception:
                logger.debug('Could not check recording is still on for %s', self.key, exc_info=True)
                continue
            if not still:
                await self.end('recording turned off')
                return

    async def end(self, why: str) -> None:
        if self._ended:
            return
        self._ended = True
        # No longer capturing: the chat's next turn may record (its own token).
        if _live.get(self.key) is self:
            del _live[self.key]
        if self._timer is not None and self._timer is not asyncio.current_task():
            self._timer.cancel()
        try:
            if self._began is not None:
                await asyncio.shield(self._began)
            if not self.recording:
                return
            self.recording = False
            info = await self.screen.stop(self.token)
            await self._upload(int(info.get('size') or 0), info.get('duration_s'))
        except Exception:
            logger.warning('Could not save the screen video for %s (%s)', self.key, why, exc_info=True)
            server = _server()
            if self.rec is not None and server is not None and not self._finished:
                # Keep what arrived, marked as not all there; the recording isn't left open.
                await self._quietly(lambda: _call(server.finish, self.rec, duration_s=None, complete=False))
        finally:
            if self.rec is not None:  # the file there is uploaded (or lost): remove it
                await self._quietly(lambda: self.screen.discard(self.token))

    async def _read(self, offset: int) -> bytes:
        """A piece of the file, asking again when one comes back empty early."""
        for attempt in range(READ_TRIES):
            piece = await self.screen.read(offset, self.token)
            if piece:
                return piece
            await asyncio.sleep(0.5 * (attempt + 1))
        return b''

    async def _upload(self, size: int, duration_s: Any) -> None:
        server = _server()
        if server is None:
            return
        offset = n = 0
        buffer = b''
        while offset < size:
            piece = await self._read(offset)
            if not piece:
                break
            offset += len(piece)
            buffer += piece
            while len(buffer) >= UPLOAD_CHUNK:
                self.rec = await self._append(server, n, buffer[:UPLOAD_CHUNK])
                buffer, n = buffer[UPLOAD_CHUNK:], n + 1
        if buffer:
            self.rec = await self._append(server, n, buffer)
        self._finished = True  # tried once, whatever it answers
        complete = offset >= size
        if not complete:
            logger.warning('Screen video for %s: read %s of %s bytes', self.key, offset, size)
        await _call(server.finish, self.rec, duration_s=duration_s if complete else None, complete=complete)

    async def _append(self, server: Any, n: int, data: bytes) -> Any:
        """Send one piece, again after a passing failure (a resent piece is not
        written twice). A refusal (full, finished) is final."""
        for attempt in range(APPEND_TRIES):
            try:
                return await _call(server.append, self.rec, n, data) or self.rec
            except Exception as exc:
                status = getattr(exc, 'status', None)
                if attempt == APPEND_TRIES - 1 or (isinstance(status, int) and 400 <= status < 500):
                    raise
                await asyncio.sleep(1.0 * (attempt + 1))
        return self.rec

    @staticmethod
    async def _quietly(fn: Any) -> None:
        try:
            await fn()
        except Exception:
            logger.debug('Screen video clean up failed', exc_info=True)


def _key(ctx: Any) -> tuple[str, str] | None:
    if getattr(ctx, 'run_id', None):
        return ('run', str(ctx.run_id))
    if getattr(ctx, 'session_id', None):
        return ('chat', str(ctx.session_id))
    return None


def _mark_done(key: tuple[str, str, str]) -> None:
    _done[key] = None
    while len(_done) > _DONE_KEPT:
        del _done[next(iter(_done))]


def _screen_for(tool_name: str, params: dict[str, Any], ctx: Any) -> Any:
    """Where this window call works, when it is a screen we can record."""
    from cognitrix.computer.paired import APP_TOOLS
    if tool_name not in APP_TOOLS or getattr(ctx, 'device_host', False) or getattr(ctx, 'browser', None):
        return None
    if getattr(ctx, 'device', None):
        return _PcScreen(str(ctx.device))
    from cognitrix.computer import AGENT, which_computer
    computer = params.get('computer')
    if str(computer or '').strip().lower() == 'browser' or which_computer(computer) != AGENT:
        return None  # the person's linked browser, or this machine's own screen
    from cognitrix.computer.sandbox.client import sandbox_mode
    if not sandbox_mode():
        return None
    parent = params.get('parent')
    agent_id = getattr(parent, 'id', None) or getattr(ctx, 'agent_id', None)
    return _SandboxScreen(str(ctx.user_id), str(agent_id) if agent_id else None)


def note_window_call(tool_name: str, params: dict[str, Any]) -> None:
    """Called before every tool call (resilient_tool_wrapper): the first
    window call of a run or chat turn on a screen starts its video, in the
    background. Never raises, never waits."""
    try:
        from cognitrix.tools.utils import current_execution_context
        ctx = current_execution_context()
        base = _key(ctx)
        if base is None or not getattr(ctx, 'user_id', None):
            return
        screen = _screen_for(tool_name, params, ctx)
        if screen is None:
            return
        key = (*base, screen.label)
        if key in _live or key in _done:
            return
        skipped = _skipped.get(key)
        if skipped is not None and time.monotonic() - skipped < RECHECK_S:
            return
        _skipped.pop(key, None)
        rec = _Recording(key, str(ctx.user_id), getattr(ctx, 'run_id', None), getattr(ctx, 'session_id', None),
                         screen)
        rec._began = _spawn(rec.begin())
        if rec._began is None:
            return
        _live[key] = rec
        _mark_done(key)
    except Exception:
        logger.debug('Could not start a screen video', exc_info=True)


def _end(base: tuple[str, str], why: str) -> asyncio.Task | None:
    """Stop every screen video of this run or chat turn. The task finishes once
    they are all uploaded."""
    recs = [rec for key, rec in list(_live.items()) if key[:2] == base]
    for rec in recs:  # not capturing any more: a next turn may start its own now
        if _live.get(rec.key) is rec:
            del _live[rec.key]
    for key in [k for k in _skipped if k[:2] == base]:
        del _skipped[key]
    if not recs:
        return None
    return _spawn(_gather([rec.end(why) for rec in recs]))


async def _gather(coros: list[Any]) -> None:
    await asyncio.gather(*coros, return_exceptions=True)


def end_run(run_id: Any, why: str = 'run ended') -> asyncio.Task | None:
    """A task run ended (finished, failed or cancelled): stop and save its videos."""
    try:
        return _end(('run', str(run_id)), why) if run_id else None
    except Exception:
        logger.debug('Could not stop a screen video', exc_info=True)
        return None


def end_chat(chat_id: Any, why: str = 'turn ended') -> asyncio.Task | None:
    """A chat turn ended (or was stopped, or recording was turned off): stop
    and save its videos. The chat's next turn may record again."""
    try:
        if not chat_id:
            return None
        base = ('chat', str(chat_id))
        task = _end(base, why)
        for key in [k for k in _done if k[:2] == base]:
            del _done[key]
        return task
    except Exception:
        logger.debug('Could not stop a screen video', exc_info=True)
        return None


async def wait_saved(task: asyncio.Task | None, timeout: float = UPLOAD_WAIT_S) -> None:
    """Wait (at most ``timeout``) for videos that ``end_run`` is saving: a task
    worker drives its event loop only while a job runs, so an upload left
    behind would stall until the next job. Never raises but on cancellation,
    which leaves the upload running."""
    if task is None or task.done():
        return
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout)
    except TimeoutError:
        logger.warning('A run\'s screen video was still uploading after %ss', timeout)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug('Screen video upload failed', exc_info=True)
