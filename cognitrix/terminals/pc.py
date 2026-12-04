"""Terminals on a paired PC, over the PC's own connection to the server.

Server side: ``PcBackend`` sends the person's typing to the PC and
``on_message`` routes what the PC sends back to the right terminal.

PC side (the connector, cognitrix/computer/paired/connector.py):
``PcShells`` runs the shells, inside the folders the PC shares read & write
and only while Terminal is on and agents aren't paused there.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cognitrix.terminals import MAX_INPUT_CHARS, PC_PREFIX
from cognitrix.terminals.manager import Outbox, TerminalError, manager

logger = logging.getLogger('cognitrix.terminals')

OPEN_TIMEOUT_S = 20
# Output a PC sends in one message at most (more waits for the next one).
MAX_SEND_CHARS = 32_000
MAX_SHELLS_ON_PC = 16
# Typing waiting to go to a PC at most.
MAX_WAITING_INPUT = 1_000_000
# How often a PC looks again at what its person allows, for its open shells.
WATCH_S = 1.0


# ---------------------------------------------------------------------------
# Server side
# ---------------------------------------------------------------------------

class PcBackend:
    """A shell running on a paired PC. Messages to it go out in order."""

    def __init__(self, device_id: str, term_id: str):
        self.device_id = device_id
        self.term_id = term_id
        self._out: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._waiting = 0  # characters of typing not sent yet
        self._loop = asyncio.get_running_loop()
        self._task = self._loop.create_task(self._send_loop())

    async def _send_loop(self) -> None:
        from cognitrix.computer.paired.hub import hub
        while True:
            message = await self._out.get()
            if message is None:
                return
            self._waiting -= len(message.get('data') or '')
            if not await hub.tell(self.device_id, message):
                term = manager._terms.get(self.term_id)
                if term is not None:
                    term.feed('\r\n[The PC went offline.]\r\n')
                    term.ended(None)
                return

    def _put(self, message: dict[str, Any] | None) -> None:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            self._out.put_nowait(message)
        else:
            self._loop.call_soon_threadsafe(self._out.put_nowait, message)

    def write(self, data: str) -> None:
        data = data[:MAX_INPUT_CHARS]
        if self._waiting + len(data) > MAX_WAITING_INPUT:
            # The PC isn't taking typing as fast as it comes: drop it rather
            # than hold an ever longer backlog here.
            term = manager._terms.get(self.term_id)
            if term is not None:
                term.feed('\r\n[The PC is behind: some typing was dropped.]\r\n')
            return
        self._waiting += len(data)
        self._put({'type': 'term_input', 'id': self.term_id, 'data': data})

    def resize(self, cols: int, rows: int) -> None:
        self._put({'type': 'term_resize', 'id': self.term_id, 'cols': int(cols), 'rows': int(rows)})

    def close(self) -> None:
        self._put({'type': 'term_close', 'id': self.term_id})
        self._put(None)


# term id -> the PC's answer to term_open
_opening: dict[str, asyncio.Future] = {}


async def open_on_pc(device_id: str, term_id: str, cwd: str, cols: int, rows: int) -> dict[str, Any]:
    """Ask the PC to start a shell; returns its answer {ok, cwd, shell} or raises TerminalError."""
    from cognitrix.computer.paired.hub import hub
    conn = hub.get(device_id)
    if conn is None:
        raise TerminalError('That PC is offline.', 409)
    fut: asyncio.Future = asyncio.get_running_loop().create_future()
    _opening[term_id] = fut
    try:
        if not await hub.tell(device_id, {'type': 'term_open', 'id': term_id, 'cwd': cwd, 'cols': cols, 'rows': rows}):
            raise TerminalError('That PC is offline.', 409)
        try:
            reply = await asyncio.wait_for(fut, OPEN_TIMEOUT_S)
        except TimeoutError:
            raise TerminalError(f"{conn.name} didn't answer. Its Cognitrix may be too old for terminals: update "
                                'it there.', 409) from None
    finally:
        _opening.pop(term_id, None)
    if not reply.get('ok'):
        raise TerminalError(str(reply.get('error') or "The PC couldn't open a terminal."), 409)
    return reply


def on_message(device_id: str, message: dict[str, Any]) -> None:
    """A terminal message from a paired PC (its connection loop calls this)."""
    kind = message.get('type')
    term_id = str(message.get('id') or '')
    if kind == 'term_opened':
        fut = _opening.get(term_id)
        if fut is not None and not fut.done():
            fut.set_result(message)
        return
    term = manager._terms.get(term_id)
    # Only the PC the terminal is on may speak for it.
    if term is None or term.place != f'{PC_PREFIX}{device_id}':
        return
    if kind == 'term_data':
        term.feed(str(message.get('data') or ''))
    elif kind == 'term_exit':
        code = message.get('code')
        term.ended(code if isinstance(code, int) else None)


def pc_gone(device_id: str) -> None:
    """The PC's connection closed: its shells are out of reach."""
    place = f'{PC_PREFIX}{device_id}'
    for term in list(manager._terms.values()):
        if term.place == place and not term.exited:
            term.feed('\r\n[The PC went offline.]\r\n')
            term.ended(None)


# ---------------------------------------------------------------------------
# PC side
# ---------------------------------------------------------------------------

def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


class PcShells:
    """The shells the server opened on this PC, one connection's worth.

    What the person here allows is checked when a shell opens, on every
    message for it, and every ``WATCH_S`` while any is open: pausing agents,
    switching Terminal off or no longer sharing its folder ends the shell
    (and everything it started) at once, and its output stops."""

    def __init__(self, ws: Any, loop: asyncio.AbstractEventLoop, load: Callable[[], dict[str, Any]] | None = None):
        self.ws = ws
        self.loop = loop
        self.load = load
        self.shells: dict[str, Any] = {}
        self._outboxes: dict[str, Outbox] = {}
        self._cwds: dict[str, Path] = {}
        self._senders: set[asyncio.Task] = set()
        self._watcher: asyncio.Task | None = None

    async def handle(self, cfg: dict[str, Any], message: dict[str, Any]) -> None:
        kind = message.get('type')
        term_id = str(message.get('id') or '')[:80]
        if not term_id:
            return
        if kind == 'term_open':
            await self._open(cfg, term_id, message)
            return
        if kind in ('term_input', 'term_resize') and term_id in self.shells:
            why = self._revoked(cfg, term_id)
            if why:
                await self._end(term_id, why)
                return
        if kind == 'term_input':
            shell = self.shells.get(term_id)
            if shell is not None:
                await asyncio.to_thread(shell.write, str(message.get('data') or '')[:MAX_INPUT_CHARS])
        elif kind == 'term_resize':
            shell = self.shells.get(term_id)
            if shell is not None:
                shell.resize(int(message.get('cols') or 80), int(message.get('rows') or 24))
        elif kind == 'term_close':
            shell = self.shells.pop(term_id, None)
            if shell is not None:
                await asyncio.to_thread(shell.close)

    def _revoked(self, cfg: dict[str, Any], term_id: str) -> str:
        """Why an open shell may no longer run ('' while it may)."""
        why = self._refusal(cfg)
        cwd = self._cwds.get(term_id)
        if not why and cwd is not None and not any(_inside(cwd, f) for f in self._folders(cfg)):
            why = f'{cfg.get("name") or "This PC"} no longer shares the folder this terminal started in.'
        return why

    async def _end(self, term_id: str, why: str) -> None:
        """End a shell the person here no longer allows: nothing more of its
        output goes out, only the reason and its end."""
        shell = self.shells.pop(term_id, None)
        self._cwds.pop(term_id, None)
        outbox = self._outboxes.get(term_id)
        if outbox is not None:
            outbox.mute()
        await self._say(term_id, f'\r\n[{why}]\r\n')
        if shell is not None:
            await asyncio.to_thread(shell.close)

    async def _watch(self) -> None:
        """While shells are open, end the ones the person stopped allowing."""
        while self.shells:
            await asyncio.sleep(WATCH_S)
            if self.load is None or not self.shells:
                continue
            try:
                cfg = await asyncio.to_thread(self.load)
            except Exception:
                logger.debug('Could not read the PC settings for its terminals', exc_info=True)
                continue
            for term_id in list(self.shells):
                why = self._revoked(cfg, term_id)
                if why:
                    await self._end(term_id, why)

    def _start_watch(self) -> None:
        if self.load is not None and (self._watcher is None or self._watcher.done()):
            self._watcher = self.loop.create_task(self._watch())

    def _refusal(self, cfg: dict[str, Any]) -> str:
        """Why this PC won't run a shell for the server right now ('' when it will)."""
        from cognitrix.computer.paired import TERMINAL, clean_powers
        name = cfg.get('name') or 'This PC'
        if cfg.get('paused'):
            return f'Agents are paused on {name}.'
        if TERMINAL not in clean_powers(cfg.get('powers')):
            return f'Terminal is switched off on {name}. Switch it on there to use a terminal.'
        if not self._folders(cfg):
            return f'{name} shares no read & write folder, so a terminal has nowhere to start.'
        return ''

    async def _say(self, term_id: str, text: str) -> None:
        try:
            await self.ws.send_json({'type': 'term_data', 'id': term_id, 'data': text})
        except Exception:
            logger.debug('Could not send a terminal note', exc_info=True)

    def _folders(self, cfg: dict[str, Any]) -> list[Path]:
        from cognitrix.computer.paired import clean_folders
        out = []
        for item in clean_folders(cfg.get('folders')):
            path = Path(item['path'])
            if item.get('writable', True) and path.is_dir():
                out.append(path.resolve())
        return out

    async def _open(self, cfg: dict[str, Any], term_id: str, message: dict[str, Any]) -> None:
        from cognitrix.terminals.pty import LocalPty, PtyError, default_shell, shell_env

        def refuse(text: str) -> dict[str, Any]:
            return {'type': 'term_opened', 'id': term_id, 'ok': False, 'error': text}

        name = cfg.get('name') or 'This PC'
        why = self._refusal(cfg)
        started = False
        if why:
            reply = refuse(why)
        elif len(self.shells) >= MAX_SHELLS_ON_PC:
            reply = refuse(f'{len(self.shells)} terminals are open on {name} already.')
        else:
            folders = self._folders(cfg)
            wanted = Path(str(message.get('cwd') or '')).expanduser()
            cwd = folders[0]
            if str(wanted) and wanted.is_dir():
                real = wanted.resolve()
                if any(_inside(real, f) for f in folders):
                    cwd = real
            argv, label = default_shell()
            outbox = Outbox(self.loop)
            self._outboxes[term_id] = outbox
            try:
                shell = LocalPty(argv, cwd=cwd, env=shell_env(), cols=int(message.get('cols') or 80),
                                 rows=int(message.get('rows') or 24),
                                 on_data=lambda text: outbox.push('data', text),
                                 on_exit=lambda code: outbox.push('exit', code))
            except PtyError as exc:
                self._outboxes.pop(term_id, None)
                reply = refuse(str(exc))
            else:
                self.shells[term_id] = shell
                self._cwds[term_id] = cwd
                reply = {'type': 'term_opened', 'id': term_id, 'ok': True, 'cwd': str(cwd), 'shell': label}
                started = True
                _log_open(cwd)
        try:
            await self.ws.send_json(reply)
        except Exception:
            logger.debug('Could not answer a terminal open', exc_info=True)
        if started:
            # Output goes out only after the answer, so the server has the
            # terminal listed before its first prompt arrives.
            task = self.loop.create_task(self._send_output(term_id, self._outboxes[term_id]))
            self._senders.add(task)
            task.add_done_callback(self._senders.discard)
            self._start_watch()

    async def _send_output(self, term_id: str, outbox: Outbox) -> None:
        while True:
            items, dropped = await outbox.take()
            parts: list[str] = []
            if dropped:
                parts.append(f'\r\n[{dropped:,} characters of output skipped: the link to the server is slow.]\r\n')
            ended = None
            for kind, value in items:
                if kind == 'data':
                    parts.append(value)
                elif kind == 'exit':
                    ended = value
                    break
            text = ''.join(parts)
            for at in range(0, len(text), MAX_SEND_CHARS):
                try:
                    await self.ws.send_json({'type': 'term_data', 'id': term_id, 'data': text[at:at + MAX_SEND_CHARS]})
                except Exception:
                    logger.debug('Could not send terminal output', exc_info=True)
                    break
            if ended is not None or any(kind == 'exit' for kind, _ in items):
                self.shells.pop(term_id, None)
                self._outboxes.pop(term_id, None)
                self._cwds.pop(term_id, None)
                try:
                    await self.ws.send_json({'type': 'term_exit', 'id': term_id, 'code': ended})
                except Exception:
                    pass
                return

    def close_all(self) -> None:
        """The connection dropped: end every shell it opened."""
        for shell in list(self.shells.values()):
            try:
                shell.close(wait=0.5)
            except Exception:
                pass
        self.shells.clear()
        for task in list(self._senders):
            task.cancel()
        if self._watcher is not None:
            self._watcher.cancel()


def _log_open(cwd: Path) -> None:
    try:
        import time

        from cognitrix.computer.paired.connector import _log
        _log({'at': time.time(), 'tool': 'Terminal', 'ok': True, 'path': str(cwd), 'by': 'person'})
    except Exception:
        pass


def pc_place(device_id: Any) -> str:
    return f'{PC_PREFIX}{device_id}'


def is_pc_place(place: str) -> bool:
    return str(place or '').startswith(PC_PREFIX)


def pc_id(place: str) -> str:
    return str(place or '')[len(PC_PREFIX):]


