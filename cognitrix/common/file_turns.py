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
import posixpath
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
# group -> {file key: (version, agent that changed it last)}
_VERSIONS: dict[str, dict[str, tuple[int, str]]] = {}
# group -> {(agent, file key): the version it last read or wrote}
_SEEN: dict[str, dict[tuple[str, str], int]] = {}
# The tools that change a file, and the one that reads it.
CHANGE_TOOLS = frozenset({'Write', 'Edit'})
READ_TOOL = 'Read'
# (group, agent) -> the name people know it by (team agents are keyed by id:
# two agents can share a name)
_LABELS: dict[tuple[str, str], str] = {}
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
    _VERSIONS.pop(group, None)
    _SEEN.pop(group, None)
    for key in [k for k in _LABELS if k[0] == group]:
        _LABELS.pop(key, None)
    for key in [k for k in _NOTES if k[0] == group]:
        _NOTES.pop(key, None)


def _label(group: str, name: str) -> str:
    return _LABELS.get((group, name)) or name


def _cycle(group: str, name: str, holder: str, claims: dict[str, str], waiting: dict[str, str]) -> list[str]:
    """The agents that wait in a circle back to ``name`` (A waits for B, who
    waits for C, who waits for A), or [] when there is no circle."""
    chain, seen, current_holder = [holder], {holder}, holder
    while True:
        wanted = waiting.get(current_holder)
        if not wanted:
            return []
        nxt = claims.get(wanted)
        if nxt == name:
            return chain
        if nxt is None or nxt in seen:
            return []
        chain.append(nxt)
        seen.add(nxt)
        current_holder = nxt


def _working(group: str, name: str) -> bool:
    kind, _, rest = group.partition(':')
    check = _KINDS.get(kind)
    if check is not None:
        return check(rest, name)
    return name in _ACTIVE.get(group, ())


def _key(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.expanduser(path.replace('\\', '/'))))


def file_key(path: str) -> str:
    """One key per real file, where this turn's file tools work: the sandbox
    (a chat folder's path points at its copy there), a paired PC, or this
    machine. Relative paths count from where those tools start them, so
    ``notes.md`` and the same file's full path are one file."""
    raw = str(path or '').strip()
    if not raw:
        return ''
    try:
        from cognitrix.tools.utils import current_execution_context
        ctx = current_execution_context()
    except Exception:
        ctx = None
    try:
        from cognitrix.common import sandbox_work as sw
        ws = sw.for_turn()
    except Exception:
        ws = None
    if ws is not None:
        return 'sandbox:' + _sandbox_path(ws, raw)
    device = str(getattr(ctx, 'device', None) or '')
    if device:
        return f'pc:{device}:' + _pc_path(raw)
    try:
        from cognitrix.common.folders import lexical_path
        full = str(lexical_path(raw))
    except Exception:
        full = os.path.abspath(os.path.expanduser(raw))
    return os.path.normcase(os.path.normpath(full))


def _pc_path(raw: str) -> str:
    """A path on a paired PC. Relative ones start where the PC starts them:
    the first of the project's folders there (never this server's folders).
    Case and slashes don't tell files apart (Windows PCs)."""
    text = raw.replace('\\', '/')
    absolute = text.startswith('/') or (len(text) > 1 and text[1] == ':')
    if not absolute:
        try:
            from cognitrix.projects.context import get as turn_project
            project = turn_project()
            first = (list(getattr(project, 'pc_folders', None) or []) or [''])[0] if project is not None else ''
        except Exception:
            first = ''
        text = f'{str(first).replace(chr(92), "/").rstrip("/")}/{text}' if first else f'./{text}'
    return posixpath.normpath(text).lower()


def _sandbox_path(ws, raw: str) -> str:
    """A file in the sandbox, named by the chat folder it is a copy of when it
    is one: the same key before and after the folder is first copied in."""
    from cognitrix.common import sandbox_work as sw
    text = raw.replace('\\', '/')
    try:
        folders = sorted(sw.chat_folders() or [], key=lambda f: len(str(f.path)), reverse=True)
    except Exception:
        folders = []
    if not text.startswith('/') and not (len(text) > 1 and text[1] == ':'):
        text = f'{ws.root}/{text}'
    if text.startswith(sw.SANDBOX_WORK_ROOT + '/'):
        text = posixpath.normpath(text)
        for folder in folders:
            try:
                name = ws.project_for(folder, copy=False)
            except Exception:
                name = None
            copy_root = f'{ws.root}/{name}' if name else ''
            if copy_root and (text == copy_root or text.startswith(copy_root + '/')):
                rest = text[len(copy_root):].lstrip('/')
                return 'host:' + os.path.normcase(os.path.normpath(os.path.join(str(folder.path), rest)))
        return text
    for folder in folders:
        if sw._host_inside(raw, folder) is not None:
            return 'host:' + os.path.normcase(os.path.normpath(os.path.abspath(os.path.expanduser(raw))))
    return posixpath.normpath(text)


@asynccontextmanager
async def editing(group: str, name: str, label: str = ''):
    """Run the body as ``name`` of ``group`` (an id; ``label`` is what the
    others are told it is called): its writes take files in turns with the
    others of the group, and its files are free again after."""
    if label:
        _LABELS[(group, name)] = label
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
        _LABELS.pop((group, name), None)
        released = _release(group, name, None)
        if group not in _ACTIVE and group.partition(':')[0] not in _KINDS:
            # The last of the group is done: nothing of it is kept.
            forget(group)
        if released:
            await _wake()


def _release(group: str, name: str, paths: list[str] | None) -> list[str]:
    """Free files ``name`` holds (all of them when ``paths`` is None)."""
    claims = _CLAIMS.get(group) or {}
    wanted = None if paths is None else {file_key(p) or _key(p) for p in paths}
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
    # A local tool's result: ToolCallResult(content=..., outcome=...).
    content, outcome = getattr(data, 'content', None), getattr(data, 'outcome', None)
    if hasattr(data, 'model_copy') and (isinstance(content, str) or outcome is not None):
        update: dict = {}
        if isinstance(content, str):
            update['content'] = f'{content}\n\n[Note] {note}'
        if outcome is not None and isinstance(getattr(outcome, 'text', None), str):
            update['outcome'] = outcome.model_copy(update={'text': f'{outcome.text}\n\n[Note] {note}'})
        if update:
            return data.model_copy(update=update)
    _NOTES.setdefault(current.get(), []).append(note)  # type: ignore[arg-type]
    return data


async def claim_file(path: str, *, wait: float | None = None, whole: bool = False) -> str:
    """Take ``path`` for this turn's agent before it changes it. Waits while
    another working agent of the group has it, and goes on as soon as that
    agent hands it over or stops; returns why not ('' = go). ``whole``: the
    change replaces the whole file, which is refused when another agent of
    the group changed it after this one last read it."""
    me = current.get()
    if me is None or not path:
        return ''
    group, name = me
    key = file_key(path) or _key(path)
    claims = _CLAIMS.setdefault(group, {})
    deadline = time.monotonic() + (wait_seconds() if wait is None else wait)
    told = False
    waiting = _WAITING.setdefault(group, {})
    try:
        while True:
            holder = claims.get(key)
            if holder is None or holder == name or not _working(group, holder):
                claims[key] = name
                return _stale(group, name, key, path) if whole else ''
            # The holder waits (maybe through others) for a file this agent
            # has: nobody in the circle would ever go on.
            circle = _cycle(group, name, holder, claims, waiting)
            if circle:
                mine = [k for k, v in claims.items() if v == name]
                who = ' -> '.join(f'"{_label(group, a)}"' for a in circle)
                return (f'{who} wait for each other and for a file you hold ({", ".join(mine)}). Finish with your '
                        f'files and call Done With Files, then try {path} again.')
            them, me_label = _label(group, holder), _label(group, name)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return (f'"{them}" is still changing {path}. Do the rest of your job first and try again later, '
                        f'or ask "{them}" when it will be done.')
            if not told:
                _tell(group, holder, f'"{me_label}" is waiting to change {path}, which you hold. As soon as you are '
                                     f'finished with it, call Done With Files so "{me_label}" can go on.')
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


def _stale(group: str, name: str, key: str, path: str) -> str:
    version, by = (_VERSIONS.get(group) or {}).get(key, (0, ''))
    # Even the agent that changed it last: a narrow Edit lands on the file as
    # it is without the agent seeing the rest. Only reading the newest version
    # (or writing all of it) counts.
    if not version or (_SEEN.get(group) or {}).get((name, key), 0) >= version:
        return ''
    who = 'The file was changed by others since' if by == name else f'"{_label(group, by)}" changed {path} after'
    return (f'{who} you last read it, so writing the whole file now could undo a change. Read {path} again, then make your change on top of what is there (Edit is best). '
            'The file stays yours until you are done.')


async def before_change(tool_name: str, params: dict) -> str:
    """Before a Write or Edit of this turn's agent: wait for the file (see
    :func:`claim_file`). Returns why it can't go ahead ('' = go)."""
    if tool_name not in CHANGE_TOOLS or current.get() is None:
        return ''
    path = str((params or {}).get('file_path') or '')
    whole = tool_name == 'Write' and not (params or {}).get('append')
    return await claim_file(path, whole=whole)


def after_call(tool_name: str, params: dict, ok: bool) -> None:
    """A Read or a change of this turn's agent went through: note which
    version of the file it has seen (whole-file writes check it)."""
    me = current.get()
    if me is None or not ok or (tool_name not in CHANGE_TOOLS and tool_name != READ_TOOL):
        return
    key = file_key(str((params or {}).get('file_path') or ''))
    if not key:
        return
    group, name = me
    versions = _VERSIONS.setdefault(group, {})
    seen = _SEEN.setdefault(group, {})
    version, _ = versions.get(key, (0, ''))
    if tool_name == READ_TOOL:
        seen[(name, key)] = version
        return
    whole = tool_name == 'Write' and not (params or {}).get('append')
    was_current = seen.get((name, key), 0) >= version
    versions[key] = (version + 1, name)
    # An Edit lands on what is there; only an agent that was up to date (or
    # just wrote the whole file) is still up to date after it.
    if whole or was_current:
        seen[(name, key)] = version + 1
