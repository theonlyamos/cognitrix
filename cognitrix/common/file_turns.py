"""Agents that change files in the same folders at the same time.

Swarm workers without a copy of their own, and team members answering an
@all message together, all work in one set of folders at once. Only a file
is taken in turns: before a Write or Edit (``tools/resilient_tool_wrapper``)
the agent claims the file, and waits while another agent of its group that
is still working has it.

A group is ``<kind>:<id>``. A kind can say who of its group is still working
(:func:`register`; swarms do, from their running workers); otherwise the
agents inside :func:`editing` are.
"""
from __future__ import annotations

import asyncio
import contextvars
import os
import time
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


def wait_seconds() -> float:
    try:
        return max(0.0, float(app_setting('COGNITRIX_SWARM_FILE_WAIT_SECONDS', '') or 300))
    except ValueError:
        return 300.0


def register(kind: str, working: Callable[[str, str], bool]) -> None:
    _KINDS[kind] = working


def forget(group: str) -> None:
    _CLAIMS.pop(group, None)
    _ACTIVE.pop(group, None)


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
        claims = _CLAIMS.get(group)
        if claims:
            for key in [k for k, v in claims.items() if v == name]:
                claims.pop(key, None)
            if not claims and group not in _ACTIVE:
                _CLAIMS.pop(group, None)


async def claim_file(path: str, *, wait: float | None = None) -> str:
    """Take ``path`` for this turn's agent before it changes it. Waits while
    another working agent of the group has it; returns why not ('' = go)."""
    me = current.get()
    if me is None or not path:
        return ''
    group, name = me
    key = _key(path)
    claims = _CLAIMS.setdefault(group, {})
    deadline = time.monotonic() + (wait_seconds() if wait is None else wait)
    while True:
        holder = claims.get(key)
        if holder is None or holder == name or not _working(group, holder):
            claims[key] = name
            return ''
        if time.monotonic() >= deadline:
            return (f'"{holder}" is changing {path} right now, so you cannot change it yet. Do the rest of your '
                    f'job first and try again later, or ask "{holder}".')
        await asyncio.sleep(1.0)
