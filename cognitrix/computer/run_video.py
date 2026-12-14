"""A video of the screen an agent works on, during runs that are recorded.

The first window tool call of a task run (or of a chat turn) that should be
recorded starts ffmpeg on the machine that owns the screen
(cognitrix/computer/screen_video.py):

- the agent's sandbox desktop: its worker records its own DISPLAY
  (computer/sandbox/worker.py, ``video_*``);
- a paired PC: the PC records its own screen
  (computer/paired/connector.py, ``__screen_video__``).

It stops when the run or turn ends (cancelled ones too), or at the longest
length the server allows; then the file is read back in pieces and handed to
the server's recordings (``cognitrix.recordings``: ``should_record``,
``start``, ``append``, ``finish``).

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
from typing import Any

logger = logging.getLogger('cognitrix.recordings')

UPLOAD_CHUNK = 1 << 20  # bytes per append()
SANDBOX_READ = 1 << 20
PC_READ = 128 << 10  # a PC's answer is cut at 200k characters (paired.MAX_RESULT_CHARS)
DEFAULT_MAX_S = 1800  # when the server doesn't say
HARD_MAX_S = 3600  # ffmpeg's own limit, so it ends even if nobody stops it
_DONE_KEPT = 2000

_live: dict[tuple[str, str], _Recording] = {}
# Runs (and chat turns) already recorded, or not to be: no second recorder.
_done: dict[tuple[str, str], None] = {}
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

    def __init__(self, user_id: str, agent_id: str | None):
        self.user_id, self.agent_id = user_id, agent_id
        self.label = f'sandbox:{user_id}'
        self._driver: Any = None

    async def _do(self, method: str, **args: Any) -> Any:
        def go():
            if self._driver is None:
                from cognitrix.computer.sandbox.client import get_manager
                self._driver = get_manager().driver(self.user_id, self.agent_id)
            return self._driver._call(method, **args)
        return await asyncio.to_thread(go)

    async def start(self, max_seconds: float) -> None:
        from cognitrix.computer import DriverError, Unsupported
        try:
            await self._do('video_start', max_seconds=max_seconds)
        except (Unsupported, DriverError) as exc:  # no ffmpeg, an old image, already recording
            raise _Unavailable(str(exc)) from None

    async def stop(self) -> dict:
        return await self._do('video_stop') or {}

    async def read(self, offset: int) -> bytes:
        out = await self._do('video_read', offset=offset, length=SANDBOX_READ) or {}
        return base64.b64decode(out.get('data') or '')

    async def discard(self) -> None:
        await self._do('video_discard')


class _PcScreen:
    """A paired PC's own screen."""

    def __init__(self, device_id: str):
        self.device_id = device_id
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

    async def start(self, max_seconds: float) -> None:
        await self._do('start', max_seconds=max_seconds)

    async def stop(self) -> dict:
        return await self._do('stop')

    async def read(self, offset: int) -> bytes:
        out = await self._do('read', offset=offset, length=PC_READ)
        return base64.b64decode(out.get('data') or '')

    async def discard(self) -> None:
        await self._do('discard')


class _Recording:
    def __init__(self, key: tuple[str, str], user_id: str, run_id: str | None, chat_id: str | None, screen: Any):
        self.key, self.user_id, self.run_id, self.chat_id, self.screen = key, user_id, run_id, chat_id, screen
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
                return
            try:
                await self.screen.start(HARD_MAX_S)
            except _Unavailable as exc:
                _warn_once(self.screen.label, 'No screen video for %s: %s', self.screen.label, exc)
                return
            try:
                self.rec = await _call(server.start, self.user_id, run_id=self.run_id, chat_id=self.chat_id,
                                       source='desktop')
                if getattr(self.rec, 'id', None) is None:
                    raise ValueError('the server gave no recording id')
            except Exception:
                logger.warning('Could not start a screen recording for %s', self.key, exc_info=True)
                await self._quietly(self.screen.stop)
                await self._quietly(self.screen.discard)
                return
            self.recording = True
            limit = float(getattr(server, 'MAX_SECONDS', 0) or DEFAULT_MAX_S)
            self._timer = _spawn(self._stop_after(min(limit, HARD_MAX_S)))
        except Exception:
            logger.warning('Could not start the screen video for %s', self.key, exc_info=True)
        finally:
            # Nothing to stop later: let go of it now (the key stays done).
            if not self.recording and _live.get(self.key) is self:
                del _live[self.key]

    async def _stop_after(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
        await self.end('max_seconds')

    async def end(self, why: str) -> None:
        if self._ended:
            return
        self._ended = True
        if self._timer is not None and self._timer is not asyncio.current_task():
            self._timer.cancel()
        try:
            if self._began is not None:
                await asyncio.shield(self._began)
            if not self.recording:
                return
            self.recording = False
            info = await self.screen.stop()
            await self._upload(int(info.get('size') or 0), info.get('duration_s'))
        except Exception:
            logger.warning('Could not save the screen video for %s (%s)', self.key, why, exc_info=True)
            server = _server()
            if self.rec is not None and server is not None and not self._finished:  # keep what arrived; the recording isn't left open
                await self._quietly(lambda: _call(server.finish, self.rec, duration_s=None))
        finally:
            if self.rec is not None:  # the file there is uploaded (or lost): remove it
                await self._quietly(self.screen.discard)
            if _live.get(self.key) is self:
                del _live[self.key]

    async def _upload(self, size: int, duration_s: Any) -> None:
        server = _server()
        if server is None:
            return
        offset = n = 0
        buffer = b''
        while offset < size:
            piece = await self.screen.read(offset)
            if not piece:
                break
            offset += len(piece)
            buffer += piece
            while len(buffer) >= UPLOAD_CHUNK:
                self.rec = await _call(server.append, self.rec, n, buffer[:UPLOAD_CHUNK]) or self.rec
                buffer, n = buffer[UPLOAD_CHUNK:], n + 1
        if buffer:
            self.rec = await _call(server.append, self.rec, n, buffer) or self.rec
        self._finished = True  # tried once, whatever it answers
        await _call(server.finish, self.rec, duration_s=duration_s)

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


def _mark_done(key: tuple[str, str]) -> None:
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
    window call of a run or chat turn starts its video, in the background.
    Never raises, never waits."""
    try:
        from cognitrix.tools.utils import current_execution_context
        ctx = current_execution_context()
        key = _key(ctx)
        if key is None or key in _live or key in _done or not getattr(ctx, 'user_id', None):
            return
        screen = _screen_for(tool_name, params, ctx)
        if screen is None:
            return
        rec = _Recording(key, str(ctx.user_id), getattr(ctx, 'run_id', None), getattr(ctx, 'session_id', None),
                         screen)
        rec._began = _spawn(rec.begin())
        if rec._began is None:
            return
        _live[key] = rec
        _mark_done(key)
    except Exception:
        logger.debug('Could not start a screen video', exc_info=True)


def _end(key: tuple[str, str], why: str) -> asyncio.Task | None:
    rec = _live.get(key)
    return _spawn(rec.end(why)) if rec is not None else None


def end_run(run_id: Any, why: str = 'run ended') -> asyncio.Task | None:
    """A task run ended (finished, failed or cancelled): stop and save its video."""
    try:
        return _end(('run', str(run_id)), why) if run_id else None
    except Exception:
        logger.debug('Could not stop a screen video', exc_info=True)
        return None


def end_chat(chat_id: Any, why: str = 'turn ended') -> asyncio.Task | None:
    """A chat turn ended (or was stopped): stop and save its video. The
    chat's next turn may record again."""
    try:
        if not chat_id:
            return None
        key = ('chat', str(chat_id))
        task = _end(key, why)
        _done.pop(key, None)
        return task
    except Exception:
        logger.debug('Could not stop a screen video', exc_info=True)
        return None
