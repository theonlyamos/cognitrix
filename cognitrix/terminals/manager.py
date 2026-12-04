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
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Protocol

from cognitrix.terminals import IDLE_CLOSE_S, MAX_PER_PERSON, OUTBOX_CHARS, SCROLLBACK_CHARS, TICKET_TTL_S

logger = logging.getLogger('cognitrix.terminals')

REAP_EVERY_S = 60.0


class TerminalError(RuntimeError):
    """Shown to the person as is. ``status`` is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class Backend(Protocol):
    def write(self, data: str) -> None: ...

    def resize(self, cols: int, rows: int) -> None: ...

    def close(self) -> None: ...


class Outbox:
    """Items waiting for one reader on an event loop, pushed from any thread.

    Output is bounded: past ``limit`` characters waiting, the waiting output
    is dropped and the reader is told how much (``take`` returns it), so a
    slow reader never holds an unbounded backlog. Other items are kept.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop, limit: int = OUTBOX_CHARS):
        self.loop = loop
        self.limit = limit
        self._items: deque[tuple[str, Any]] = deque()
        self._chars = 0
        self._dropped = 0
        self._muted = False
        self._lock = threading.Lock()
        self._wake = asyncio.Event()

    def push(self, kind: str, value: Any) -> None:
        with self._lock:
            if kind == 'data':
                if self._muted:
                    return
                if self._dropped:
                    self._dropped += len(value)
                    return
                if self._chars + len(value) > self.limit:
                    self._dropped = self._chars + len(value)
                    self._items = deque(item for item in self._items if item[0] != 'data')
                    self._chars = 0
                else:
                    self._chars += len(value)
                    self._items.append((kind, value))
            else:
                self._items.append((kind, value))
        try:
            self.loop.call_soon_threadsafe(self._wake.set)
        except RuntimeError:  # the reader's loop is gone
            pass

    def mute(self) -> None:
        """No more output from here on (other items still come)."""
        with self._lock:
            self._muted = True
        self.drop_output()

    def drop_output(self) -> None:
        """Forget waiting output (the reader is about to get it another way)."""
        with self._lock:
            self._items = deque(item for item in self._items if item[0] != 'data')
            self._chars = 0
            self._dropped = 0

    def take_now(self) -> tuple[list[tuple[str, Any]], int]:
        with self._lock:
            items, dropped = list(self._items), self._dropped
            self._items.clear()
            self._chars = 0
            self._dropped = 0
        return items, dropped

    async def take(self) -> tuple[list[tuple[str, Any]], int]:
        """Everything waiting (at least one item, or some output dropped), and
        how many characters of output were dropped first."""
        while True:
            await self._wake.wait()
            self._wake.clear()
            items, dropped = self.take_now()
            if items or dropped:
                return items, dropped


class View(Outbox):
    """One open view of a terminal (a browser socket)."""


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
            # Under the lock, so a view catching up from the scrollback
            # (``catch_up``) never gets the same output twice.
            for view in self._views:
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

    def catch_up(self, view: View) -> str:
        """A view that fell behind: everything it missed is in the scrollback,
        so it starts over from there (its waiting output is dropped)."""
        with self._lock:
            view.drop_output()
            self._trim()
            return self._chunks[0] if self._chunks else ''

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
    user_id: str = ''
    sid: str = ''  # the signed-in device that asked for it ('' for older sign-ins)
    native: bool = False  # asked for by the desktop app's own window (its token)
    issued: float = field(default_factory=time.time)
    expires: float = field(default_factory=lambda: time.monotonic() + TICKET_TTL_S)


class Manager:
    def __init__(self) -> None:
        self._terms: dict[str, Terminal] = {}
        self._tickets: dict[str, Ticket] = {}
        self._ids = itertools.count(1)
        self._guard = threading.Lock()
        self._held: dict[str, str] = {}  # slot -> owner, terminals still starting
        self._reaper: threading.Thread | None = None
        self._stop = threading.Event()

    # -- terminals -----------------------------------------------------------------
    def new_id(self) -> str:
        return f'term-{next(self._ids)}-{secrets.token_hex(3)}'

    def reserve(self, owner: str) -> str:
        """Hold one of the person's terminal slots while a terminal starts, so
        two opens at once can't both take the last one. ``add`` fills the
        slot; ``release`` gives it back when the start failed."""
        self.reap()
        with self._guard:
            mine = sum(1 for t in self._terms.values() if t.owner == owner)
            held = sum(1 for o in self._held.values() if o == owner)
            if mine + held >= MAX_PER_PERSON:
                raise TerminalError(f'{mine + held} terminals are open already. Close one first.', 409)
            slot = secrets.token_hex(6)
            self._held[slot] = owner
        self._start_reaper()
        return slot

    def release(self, slot: str) -> None:
        with self._guard:
            self._held.pop(slot, None)

    def add(self, term: Terminal, slot: str = '') -> Terminal:
        with self._guard:
            self._terms[term.id] = term
            self._held.pop(slot, None)
        self._start_reaper()
        return term

    def forget(self, term_id: str) -> Terminal | None:
        """Take a terminal off the list without closing it (it never started)."""
        with self._guard:
            return self._terms.pop(term_id, None)

    def _start_reaper(self) -> None:
        """Idle terminals close on time even when nobody asks for the list."""
        with self._guard:
            if self._reaper is not None and self._reaper.is_alive():
                return
            self._reaper = threading.Thread(target=self._reap_loop, name='terminal-reaper', daemon=True)
            self._reaper.start()

    def _reap_loop(self) -> None:
        while not self._stop.wait(REAP_EVERY_S):
            try:
                self.reap()
            except Exception:
                logger.debug('Closing idle terminals failed', exc_info=True)
            with self._guard:
                if not self._terms and not self._held:
                    self._reaper = None
                    return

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
        self._stop.set()
        for term in list(self._terms.values()):
            term.close()
        self._terms.clear()

    # -- tickets -----------------------------------------------------------------
    def issue(self, owner: str, kind: str, target: str, *, user_id: str = '', sid: str = '',
              native: bool = False) -> str:
        now = time.monotonic()
        with self._guard:
            for key, t in list(self._tickets.items()):
                if t.expires < now:
                    self._tickets.pop(key, None)
            token = secrets.token_urlsafe(24)
            self._tickets[token] = Ticket(owner=owner, kind=kind, target=target, user_id=user_id, sid=sid,
                                          native=native)
        return token

    def redeem(self, token: str) -> Ticket | None:
        with self._guard:
            ticket = self._tickets.pop(str(token or ''), None)
        if ticket is None or ticket.expires < time.monotonic():
            return None
        return ticket


manager = Manager()
