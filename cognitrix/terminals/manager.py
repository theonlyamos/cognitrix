"""Open terminals, their recent output and who is watching them.

Each terminal has a backend (a local pseudo-terminal, or a shell on a paired
PC) that pushes output in from any thread. The terminal keeps the last
``SCROLLBACK_CHARS`` of it and hands new output to every open view (a
browser socket) on that view's own event loop.
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from cognitrix.terminals import IDLE_CLOSE_S, MAX_PER_PERSON, SCROLLBACK_CHARS, TICKET_TTL_S

logger = logging.getLogger('cognitrix.terminals')


class TerminalError(RuntimeError):
    """Shown to the person as is. ``status`` is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class Backend(Protocol):
    def write(self, data: str) -> None: ...

    def resize(self, cols: int, rows: int) -> None: ...

    def close(self) -> None: ...


class View:
    """One open view of a terminal: output waits in a queue for its socket."""

    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop
        self.queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

    def push(self, kind: str, value: Any) -> None:
        try:
            self.loop.call_soon_threadsafe(self.queue.put_nowait, (kind, value))
        except RuntimeError:  # the view's loop is gone
            pass


@dataclass
class Terminal:
    id: str
    owner: str
    chat: str
    place: str
    place_label: str
    title: str
    cwd: str
    created: float = field(default_factory=time.time)
    backend: Backend | None = None
    exited: bool = False
    exit_code: int | None = None
    last_seen: float = field(default_factory=time.time)
    cols: int = 0
    rows: int = 0
    _chunks: list[str] = field(default_factory=list)
    _size: int = 0
    _views: set[View] = field(default_factory=set)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    # -- output ----------------------------------------------------------------
    def feed(self, text: str) -> None:
        if not text:
            return
        with self._lock:
            self._chunks.append(text)
            self._size += len(text)
            if self._size > SCROLLBACK_CHARS * 2:
                self._trim()
            views = list(self._views)
        for view in views:
            view.push('data', text)

    def _trim(self) -> None:
        joined = ''.join(self._chunks)[-SCROLLBACK_CHARS:]
        self._chunks = [joined]
        self._size = len(joined)

    def scrollback(self) -> str:
        with self._lock:
            self._trim()
            return self._chunks[0] if self._chunks else ''

    def ended(self, code: int | None) -> None:
        with self._lock:
            if self.exited:
                return
            self.exited = True
            self.exit_code = code
            views = list(self._views)
        for view in views:
            view.push('exit', code)

    # -- views -------------------------------------------------------------------
    def attach(self, loop: asyncio.AbstractEventLoop) -> tuple[View, str]:
        """A new view and everything shown so far, with nothing lost in between."""
        view = View(loop)
        with self._lock:
            self._trim()
            seen = self._chunks[0] if self._chunks else ''
            self._views.add(view)
            self.last_seen = time.time()
        return view, seen

    def detach(self, view: View) -> None:
        with self._lock:
            self._views.discard(view)
            self.last_seen = time.time()

    @property
    def watched(self) -> bool:
        return bool(self._views)

    # -- input -------------------------------------------------------------------
    def write(self, data: str) -> None:
        if self.backend is not None and not self.exited:
            self.backend.write(data)

    def resize(self, cols: int, rows: int) -> None:
        if (cols, rows) == (self.cols, self.rows):
            return
        self.cols, self.rows = cols, rows
        if self.backend is not None and not self.exited:
            self.backend.resize(cols, rows)

    def close(self) -> None:
        backend, self.backend = self.backend, None
        if backend is not None:
            try:
                backend.close()
            except Exception:
                logger.debug('Could not close a terminal', exc_info=True)
        self.ended(self.exit_code)
        with self._lock:
            views = list(self._views)
            self._views.clear()
        for view in views:
            view.push('closed', None)

    def view(self) -> dict[str, Any]:
        return {'id': self.id, 'chat': self.chat or None, 'place': self.place, 'place_label': self.place_label,
                'title': self.title, 'cwd': self.cwd, 'created': self.created, 'running': not self.exited,
                'exit_code': self.exit_code}


@dataclass
class Ticket:
    owner: str
    kind: str  # 'terminal' | 'job'
    target: str  # terminal id, or a job key (jobs.py)
    expires: float = field(default_factory=lambda: time.monotonic() + TICKET_TTL_S)


class Manager:
    def __init__(self) -> None:
        self._terms: dict[str, Terminal] = {}
        self._tickets: dict[str, Ticket] = {}
        self._ids = itertools.count(1)
        self._guard = threading.Lock()

    # -- terminals -----------------------------------------------------------------
    def new_id(self) -> str:
        return f'term-{next(self._ids)}-{secrets.token_hex(3)}'

    def check_room(self, owner: str) -> None:
        self.reap()
        mine = [t for t in self._terms.values() if t.owner == owner]
        if len(mine) >= MAX_PER_PERSON:
            raise TerminalError(f'{len(mine)} terminals are open already. Close one first.', 409)

    def add(self, term: Terminal) -> Terminal:
        with self._guard:
            self._terms[term.id] = term
        return term

    def get(self, owner: str, term_id: str) -> Terminal:
        term = self._terms.get(str(term_id or ''))
        if term is None or term.owner != owner:
            raise TerminalError('No such terminal.', 404)
        return term

    def list(self, owner: str, chat: str | None = None) -> list[Terminal]:
        self.reap()
        out = [t for t in self._terms.values() if t.owner == owner and (chat is None or t.chat == chat)]
        return sorted(out, key=lambda t: t.created)

    def close(self, owner: str, term_id: str) -> None:
        term = self.get(owner, term_id)
        with self._guard:
            self._terms.pop(term.id, None)
        term.close()

    def close_place(self, place: str) -> None:
        """Every terminal on a place that went away (a PC went offline)."""
        for term in [t for t in self._terms.values() if t.place == place]:
            term.ended(term.exit_code)

    def reap(self, now: float | None = None) -> None:
        """Close terminals nobody has looked at for IDLE_CLOSE_S."""
        now = now or time.time()
        for term in list(self._terms.values()):
            if not term.watched and now - term.last_seen > IDLE_CLOSE_S:
                with self._guard:
                    self._terms.pop(term.id, None)
                term.close()

    def close_all(self) -> None:
        for term in list(self._terms.values()):
            term.close()
        self._terms.clear()

    # -- tickets -----------------------------------------------------------------
    def issue(self, owner: str, kind: str, target: str) -> str:
        now = time.monotonic()
        with self._guard:
            for key, t in list(self._tickets.items()):
                if t.expires < now:
                    self._tickets.pop(key, None)
            token = secrets.token_urlsafe(24)
            self._tickets[token] = Ticket(owner=owner, kind=kind, target=target)
        return token

    def redeem(self, token: str) -> Ticket | None:
        with self._guard:
            ticket = self._tickets.pop(str(token or ''), None)
        if ticket is None or ticket.expires < time.monotonic():
            return None
        return ticket


manager = Manager()
