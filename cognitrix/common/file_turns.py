"""Agents that change files in the same folders at the same time.

Swarm workers without a copy of their own, and team members answering an
@all message together, all work in one set of folders at once. Only a file
is taken in turns: before a Write or Edit (``tools/resilient_tool_wrapper``)
the agent claims the file, and waits while another agent of its group that
is still working has it.

When an agent has to wait, the one changing the file is told (a note on its
next tool result) and hands the file over with Done With Files as soon as it
is finished with it; the waiter goes on at once. A file is also free when its
holder's turn ends. Two agents that would wait for each other are told so
straight away instead of waiting.

A group is ``<kind>:<id>``. A kind can say who of its group is still working
(:func:`register`; swarms do, from their running workers); otherwise the
agents inside :func:`editing` are.
"""
from __future__ import annotations

import asyncio
import contextvars
import os
import time
import weakref
from collections.abc import Callable
from contextlib import asynccontextmanager

from cognitrix.app_settings import get as app_setting

# (group, this agent's name) for a turn that shares its folders.
current: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar('file_turns_current', default=None)

# group -> {file: name of the agent changing it}
_CLAIMS: dict[str, dict[str, str]] = {}
# group -> names inside editing()
_ACTIVE: dict[str, set[str]] = {}
# kind -> working(group id, name)
_KINDS: dict[str, Callable[[str, str], bool]] = {}
# group -> {waiting agent: file key it waits for}
_WAITING: dict[str, dict[str, str]] = {}
# (group, holder) -> notes for the holder's next tool result
_NOTES: dict[tuple[str, str], list[str]] = {}
# kind -> tell(group id, holder, text): True when it reached the holder now
_TELLERS: dict[str, Callable[[str, str, str], bool]] = {}
_CHANGED: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Condition] = weakref.WeakKeyDictionary()
# How often a waiter looks again without news (a guard; releases wake it).
RECHECK_SECONDS = 1.0


def _condition() -> asyncio.Condition:
    loop = asyncio.get_running_loop()
    cond = _CHANGED.get(loop)
    if cond is None:
        cond = _CHANGED[loop] = asyncio.Condition()
    return cond


async def _wake() -> None:
    cond = _condition()
    async with cond:
        cond.notify_all()


def wait_seconds() -> float:
    """The most a waiter waits: only a guard against a holder that never lets
    go. A waiter normally goes on the moment the file is handed over."""
    try:
        return max(0.0, float(app_setting('COGNITRIX_SWARM_FILE_WAIT_SECONDS', '') or 900))
    except ValueError:
        return 900.0


def register(kind: str, working: Callable[[str, str], bool],
             tell: Callable[[str, str, str], bool] | None = None) -> None:
    """``working``: is this agent of the group still at it. ``tell``: reach a
    holder at once (a swarm steers the note into the worker's running turn)."""
    _KINDS[kind] = working
    if tell is not None:
        _TELLERS[kind] = tell


async def finished(group: str, name: str) -> None:
    """``name``'s turn ended (for kinds that track their own agents): its
    files are free and whoever waits for one goes on."""
    _NOTES.pop((group, name), None)
    if _release(group, name, None):
        await _wake()


def forget(group: str) -> None:
    _CLAIMS.pop(group, None)
    _ACTIVE.pop(group, None)
    _WAITING.pop(group, None)
    for key in [k for k in _NOTES if k[0] == group]:
        _NOTES.pop(key, None)


def _working(group: str, name: str) -> bool:
    kind, _, rest = group.partition(':')
    check = _KINDS.get(kind)
    if check is not None:
        return check(rest, name)
    return name in _ACTIVE.get(group, ())


def _key(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.expanduser(path.replace('\\', '/'))))


@asynccontextmanager
async def editing(group: str, name: str):
    """Run the body as ``name`` of ``group``: its writes take files in turns
    with the others of the group, and its files are free again after."""
    token = current.set((group, name))
    _ACTIVE.setdefault(group, set()).add(name)
    try:
        yield
    finally:
        current.reset(token)
        active = _ACTIVE.get(group)
        if active is not None:
            active.discard(name)
            if not active:
                _ACTIVE.pop(group, None)
        _NOTES.pop((group, name), None)
        released = _release(group, name, None)
        if group not in _ACTIVE and group.partition(':')[0] not in _KINDS:
            # The last of the group is done: nothing of it is kept.
            forget(group)
        if released:
            await _wake()


def _release(group: str, name: str, paths: list[str] | None) -> list[str]:
    """Free files ``name`` holds (all of them when ``paths`` is None)."""
    claims = _CLAIMS.get(group) or {}
    wanted = None if paths is None else {_key(p) for p in paths}
    freed = [k for k, v in claims.items() if v == name and (wanted is None or k in wanted)]
    for key in freed:
        claims.pop(key, None)
    return freed


def held() -> list[str]:
    """The files this turn's agent holds."""
    me = current.get()
    if me is None:
        return []
    return [k for k, v in (_CLAIMS.get(me[0]) or {}).items() if v == me[1]]


async def done_with(paths: list[str] | None = None) -> list[str]:
    """This turn's agent is finished with these files (all when None): anyone
    waiting for them goes on now. Returns the files freed."""
    me = current.get()
    if me is None:
        return []
    freed = _release(me[0], me[1], paths)
    if freed:
        await _wake()
    return freed


def take_notes() -> str:
    """Notes for this turn's agent (someone waits for its file), once."""
    me = current.get()
    if me is None:
        return ''
    notes = _NOTES.pop(me, None) or []
    return '\n'.join(dict.fromkeys(notes))


def _tell(group: str, holder: str, text: str) -> None:
    kind, _, rest = group.partition(':')
    teller = _TELLERS.get(kind)
    try:
        if teller is not None and teller(rest, holder, text):
            return
    except Exception:
        pass
    # Otherwise it comes with the holder's next tool result.
    _NOTES.setdefault((group, holder), []).append(text)


def with_notes(data):
    """A tool result with this turn's notes (someone waits for a file) added."""
    note = take_notes()
    if not note:
        return data
    if isinstance(data, str):
        return f'{data}\n\n[Note] {note}'
    text = getattr(data, 'text', None)
    if isinstance(text, str) and hasattr(data, 'model_copy'):
        return data.model_copy(update={'text': f'{text}\n\n[Note] {note}'})
    _NOTES.setdefault(current.get(), []).append(note)  # type: ignore[arg-type]
    return data


async def claim_file(path: str, *, wait: float | None = None) -> str:
    """Take ``path`` for this turn's agent before it changes it. Waits while
    another working agent of the group has it, and goes on as soon as that
    agent hands it over or stops; returns why not ('' = go)."""
    me = current.get()
    if me is None or not path:
        return ''
    group, name = me
    key = _key(path)
    claims = _CLAIMS.setdefault(group, {})
    deadline = time.monotonic() + (wait_seconds() if wait is None else wait)
    told = False
    waiting = _WAITING.setdefault(group, {})
    try:
        while True:
            holder = claims.get(key)
            if holder is None or holder == name or not _working(group, holder):
                claims[key] = name
                return ''
            # The holder waits for a file this agent has: neither would ever go on.
            theirs = waiting.get(holder)
            if theirs and claims.get(theirs) == name:
                return (f'"{holder}" is changing {path} and is waiting for {theirs}, which you hold. Finish with '
                        f'{theirs} and call Done With Files, then try {path} again.')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return (f'"{holder}" is still changing {path}. Do the rest of your job first and try again later, '
                        f'or ask "{holder}" when it will be done.')
            if not told:
                _tell(group, holder, f'"{name}" is waiting to change {path}, which you hold. As soon as you are '
                                     f'finished with it, call Done With Files so "{name}" can go on.')
                told = True
            waiting[name] = key
            cond = _condition()
            async with cond:
                try:
                    await asyncio.wait_for(cond.wait(), timeout=min(remaining, RECHECK_SECONDS))
                except TimeoutError:
                    pass
    finally:
        if waiting.get(name) == key:
            waiting.pop(name, None)
