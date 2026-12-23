"""Timing for computer-use actions: a baseline for speed work.

Every window tool call (cognitrix/tools/computer.py, wherever it runs: the
agent's sandboxed computer, this machine, a paired PC or a linked browser) is
timed at one place, ``ResilientToolManager.run_tool``, and logged as one line:

    computer_action tool=look_at_window computer=sandbox action_ms=812.4 gap_ms=4310.0 n=3 looks=2 agent=...

``gap_ms`` is the time since the same agent's previous computer action ended,
in the same turn: roughly the model's thinking time between actions. A chat
turn (``Session.__call__``) keeps a ``TurnStats`` for the whole turn, and its
``turn_timing`` history record gets ``summary()`` as ``computer``.

Nothing here may break an action: every bookkeeping step swallows its errors.
"""
from __future__ import annotations

import contextvars
import logging
import sys
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

logger = logging.getLogger('cognitrix.log')

# Registered tool names (as ``Tool.name`` has them) of the computer-use tools.
COMPUTER_TOOLS = frozenset({
    'List Windows', 'List Monitors', 'Open App', 'Look At Window', 'Click Element', 'Set Text',
    'Click In Window', 'Move Mouse In Window', 'Drag In Window', 'Mouse Button In Window',
    'Type In Window', 'Press Key In Window', 'Key Hold In Window', 'Scroll Window',
    'Manage Window', 'Clipboard Read', 'Clipboard Write', 'Wait In Window', 'Upload File',
    'Run Page Script', 'Show Screenshot', 'Run Action Plan', 'Show On Screen', 'Do In Window',
})
LOOK_TOOLS = frozenset({'Look At Window'})
# Tools that only run locally/in-sandbox (never forwarded to a paired PC or linked browser).
_LOCAL_ONLY_TOOLS = frozenset({'Show On Screen', 'Do In Window'})
# The ones a paired PC runs itself (cognitrix/computer/paired APP_TOOLS) and Show Screenshot, which looks there.
_PC_TOOLS = COMPUTER_TOOLS - {'Run Page Script'} - _LOCAL_ONLY_TOOLS
# The ones a linked browser runs itself (paired BROWSER_TOOLS + Run Page Script + Show Screenshot).
_BROWSER_TOOLS = COMPUTER_TOOLS - _LOCAL_ONLY_TOOLS

SANDBOX, LOCAL, PAIRED_PC, BROWSER = 'sandbox', 'local', 'paired_pc', 'browser'


def _key(name: str) -> str:
    return str(name or '').strip().lower().replace(' ', '_')


_KEYS = {_key(n): n for n in COMPUTER_TOOLS}


def tool_name(name: Any) -> str | None:
    """The registered name when ``name`` is a computer-use tool, else None."""
    text = str(name or '')
    if text in COMPUTER_TOOLS:
        return text
    return _KEYS.get(_key(text))


def _norm_id(value: Any) -> str | None:
    text = str(value or '').strip()
    return None if (not text or text == '-') else text


class _ActionBucket:
    __slots__ = ('actions', 'looks', 'action_s', 'gap_s', 'last_end')

    def __init__(self) -> None:
        self.actions = 0
        self.looks = 0
        self.action_s = 0.0
        self.gap_s = 0.0
        self.last_end: float | None = None

    def add(self, name: str, started: float, ended: float) -> tuple[float | None, int, int]:
        # Calls made side by side in one round can overlap: no negative gaps.
        gap = max(0.0, started - self.last_end) if self.last_end is not None else None
        self.actions += 1
        if name in LOOK_TOOLS:
            self.looks += 1
        self.action_s += max(0.0, ended - started)
        if gap is not None:
            self.gap_s += gap
        self.last_end = max(ended, self.last_end or ended)
        return gap, self.actions, self.looks

    def summary(self) -> dict[str, Any] | None:
        if not self.actions:
            return None
        return {
            'actions': self.actions,
            'looks': self.looks,
            'action_s': round(self.action_s, 3),
            'gap_s': round(self.gap_s, 3),
        }


class TurnStats:
    """Computer actions in one turn. Shared by reference with the turn's tool
    tasks and threads, so updates are guarded by a lock.

    Bound to the turn's owner (``agent`` / ``session``). Actions run by a
    different agent or session that inherited this turn's ContextVar (for
    example a helper or sub-agent running inside the lead's turn) go into
    separate per-helper buckets so they keep accurate per-action counts and
    gaps without inflating the lead turn's totals.
    """

    def __init__(self, *, agent: Any = None, session: Any = None) -> None:
        self._lock = threading.Lock()
        self.agent: str | None = _norm_id(agent)
        self.session: str | None = _norm_id(session)
        self._own = _ActionBucket()
        self._helpers: dict[tuple[str | None, str | None], _ActionBucket] = {}

    @property
    def actions(self) -> int:
        with self._lock:
            return self._own.actions

    @property
    def looks(self) -> int:
        with self._lock:
            return self._own.looks

    @property
    def action_s(self) -> float:
        with self._lock:
            return self._own.action_s

    @property
    def gap_s(self) -> float:
        with self._lock:
            return self._own.gap_s

    def _belongs_to_owner(self, agent: str | None, session: str | None) -> bool:
        if self.session is not None and session is not None and session != self.session:
            return False
        if self.agent is not None and agent is not None and agent != self.agent:
            return False
        if self._own.actions == 0:
            if self.agent is None and agent is not None:
                self.agent = agent
            if self.session is None and session is not None:
                self.session = session
        return True

    def record(
        self,
        agent: str,
        name: str,
        started: float,
        ended: float,
        session: str | None = None,
    ) -> tuple[float | None, int, int]:
        """Add one action; returns (gap since this actor's previous one, actions, looks)."""
        norm_agent = _norm_id(agent)
        norm_session = _norm_id(session)
        with self._lock:
            if self._belongs_to_owner(norm_agent, norm_session):
                return self._own.add(name, started, ended)
            key = (norm_session, norm_agent)
            bucket = self._helpers.get(key)
            if bucket is None:
                bucket = _ActionBucket()
                self._helpers[key] = bucket
            return bucket.add(name, started, ended)

    def summary(self) -> dict[str, Any] | None:
        with self._lock:
            return self._own.summary()

    def helper_summary(self) -> dict[str, dict[str, Any]]:
        """Per-helper summaries for actions that ran under this turn's context."""
        with self._lock:
            out: dict[str, dict[str, Any]] = {}
            for (sid, aid), bucket in self._helpers.items():
                snap = bucket.summary()
                if snap is None:
                    continue
                label = aid or sid or '-'
                if label in out:
                    candidate = f'{aid or "-"}@{sid}' if sid else label
                    if candidate not in out:
                        label = candidate
                    else:
                        suffix = 2
                        while f'{candidate}#{suffix}' in out:
                            suffix += 1
                        label = f'{candidate}#{suffix}'
                out[label] = snap
            return out


_turn: contextvars.ContextVar[TurnStats | None] = contextvars.ContextVar('computer_turn_stats', default=None)


def _current_turn_owner() -> tuple[str | None, str | None]:
    """(session_id, agent_id) of the turn starting now."""
    session = agent = None
    # Session.__call__ sets live_session right before start_turn(); in a nested
    # helper call (call_agent), current_execution_context() still holds the
    # caller's ids until _run_turn binds child_context, so prefer live_session.
    mod = sys.modules.get('cognitrix.sessions.base')
    live = getattr(mod, 'live_session', None)
    current = live.get() if live is not None else None
    if current is not None:
        session = _norm_id(getattr(current, 'id', None))
        agent = _norm_id(getattr(current, 'agent_id', None))
        if not agent:
            usage_mod = sys.modules.get('cognitrix.usage')
            cur_owner = getattr(usage_mod, 'current_owner', None)
            owner_info = cur_owner() if callable(cur_owner) else None
            if isinstance(owner_info, dict):
                agent = _norm_id(owner_info.get('agent_id'))
        return session, agent
    try:
        from cognitrix.tools.utils import current_execution_context
        ctx = current_execution_context()
        session = _norm_id(getattr(ctx, 'session_id', None))
        agent = _norm_id(getattr(ctx, 'agent_id', None))
    except Exception:
        pass
    return session, agent


def start_turn(*, agent: Any = None, session: Any = None) -> contextvars.Token:
    if agent is None and session is None:
        session, agent = _current_turn_owner()
    return _turn.set(TurnStats(agent=agent, session=session))


def end_turn(token: contextvars.Token) -> None:
    try:
        _turn.reset(token)
    except Exception:
        _turn.set(None)


@contextmanager
def bind_turn(stats: TurnStats | None) -> Iterator[TurnStats | None]:
    """Temporarily bind ``stats`` as the active turn (e.g. an isolated helper run)."""
    token = _turn.set(stats)
    try:
        yield stats
    finally:
        end_turn(token)


def turn_summary() -> dict[str, Any] | None:
    """This turn's computer actions so far, or None when it had none."""
    try:
        stats = _turn.get()
        return stats.summary() if stats is not None else None
    except Exception:
        return None


def which(name: str, params: dict[str, Any] | None, ctx: Any = None) -> str:
    """Which computer a call works on: the agent's sandbox, this machine
    (the person's own), a paired PC or the person's linked browser."""
    if ctx is None:
        from cognitrix.tools.utils import current_execution_context
        ctx = current_execution_context()
    canonical = tool_name(name) or name
    device = getattr(ctx, 'device', None)
    if getattr(ctx, 'browser', None) and not device and canonical in _BROWSER_TOOLS:
        return BROWSER
    if device and canonical in _PC_TOOLS:
        return PAIRED_PC
    from cognitrix.computer import PERSON, which_computer
    return LOCAL if which_computer((params or {}).get('computer')) == PERSON else SANDBOX


@contextmanager
def action(name: Any, params: dict[str, Any] | None = None) -> Iterator[None]:
    """Time one tool call when it is a computer action; a no-op otherwise."""
    tool = tool_name(name)
    if tool is None:
        yield
        return
    started = time.monotonic()
    failed: str | None = None
    try:
        yield
    except BaseException as exc:
        failed = type(exc).__name__
        raise
    finally:
        _note(tool, params, started, time.monotonic(), failed)


def _note(tool: str, params: dict[str, Any] | None, started: float, ended: float, failed: str | None) -> None:
    try:
        from cognitrix.tools.utils import current_execution_context
        ctx = current_execution_context()
        agent = str(getattr(ctx, 'agent_id', None) or '-')
        session = getattr(ctx, 'session_id', None)
        computer = which(tool, params, ctx)
        stats = _turn.get()
        gap, count, looks = (
            stats.record(agent, tool, started, ended, session=session)
            if stats is not None else (None, None, None)
        )
        logger.info(
            'computer_action tool=%s computer=%s action_ms=%.1f gap_ms=%s n=%s looks=%s agent=%s session=%s%s',
            _key(tool), computer, (ended - started) * 1000.0,
            f'{gap * 1000.0:.1f}' if gap is not None else '-',
            count if count is not None else '-', looks if looks is not None else '-',
            agent, session or '-', f' error={failed}' if failed else '')
        from cognitrix.common import timing_log
        timing_log.emit(
            'computer_action', session=session, agent=getattr(ctx, 'agent_id', None),
            tool=_key(tool), route=computer, action_ms=round((ended - started) * 1000.0, 1),
            gap_ms=round(gap * 1000.0, 1) if gap is not None else None, n=count, looks=looks, error=failed)
    except Exception:
        logger.debug('Could not time a computer action', exc_info=True)
