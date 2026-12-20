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
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

logger = logging.getLogger('cognitrix.log')

# Registered tool names (as ``Tool.name`` has them) of the computer-use tools.
COMPUTER_TOOLS = frozenset({
    'List Windows', 'Open App', 'Look At Window', 'Click Element', 'Set Text', 'Click In Window',
    'Type In Window', 'Press Key In Window', 'Scroll Window', 'Run Page Script', 'Show Screenshot',
})
LOOK_TOOLS = frozenset({'Look At Window'})
# The ones a paired PC runs itself (cognitrix/computer/paired APP_TOOLS) and Show Screenshot, which looks there.
_PC_TOOLS = COMPUTER_TOOLS - {'Run Page Script'}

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


class TurnStats:
    """Computer actions in one turn. Shared by reference with the turn's tool
    tasks and threads, so updates are guarded by a lock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.actions = 0
        self.looks = 0
        self.action_s = 0.0
        self.gap_s = 0.0
        self._last_end: dict[str, float] = {}  # agent -> when its previous action ended

    def record(self, agent: str, name: str, started: float, ended: float) -> tuple[float | None, int, int]:
        """Add one action; returns (gap since this agent's previous one, actions, looks)."""
        with self._lock:
            prev = self._last_end.get(agent)
            # Calls made side by side in one round can overlap: no negative gaps.
            gap = max(0.0, started - prev) if prev is not None else None
            self.actions += 1
            if name in LOOK_TOOLS:
                self.looks += 1
            self.action_s += max(0.0, ended - started)
            if gap is not None:
                self.gap_s += gap
            self._last_end[agent] = max(ended, prev or ended)
            return gap, self.actions, self.looks

    def summary(self) -> dict[str, Any] | None:
        with self._lock:
            if not self.actions:
                return None
            return {
                'actions': self.actions,
                'looks': self.looks,
                'action_s': round(self.action_s, 3),
                'gap_s': round(self.gap_s, 3),
            }


_turn: contextvars.ContextVar[TurnStats | None] = contextvars.ContextVar('computer_turn_stats', default=None)


def start_turn() -> contextvars.Token:
    return _turn.set(TurnStats())


def end_turn(token: contextvars.Token) -> None:
    try:
        _turn.reset(token)
    except Exception:
        _turn.set(None)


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
    device = getattr(ctx, 'device', None)
    if getattr(ctx, 'browser', None) and not device:
        return BROWSER
    if device and name in _PC_TOOLS:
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
        computer = which(tool, params, ctx)
        stats = _turn.get()
        gap, count, looks = stats.record(agent, tool, started, ended) if stats is not None else (None, None, None)
        logger.info(
            'computer_action tool=%s computer=%s action_ms=%.1f gap_ms=%s n=%s looks=%s agent=%s session=%s%s',
            _key(tool), computer, (ended - started) * 1000.0,
            f'{gap * 1000.0:.1f}' if gap is not None else '-',
            count if count is not None else '-', looks if looks is not None else '-',
            agent, getattr(ctx, 'session_id', None) or '-', f' error={failed}' if failed else '')
        from cognitrix.common import timing_log
        timing_log.emit(
            'computer_action', session=getattr(ctx, 'session_id', None), agent=getattr(ctx, 'agent_id', None),
            tool=_key(tool), route=computer, action_ms=round((ended - started) * 1000.0, 1),
            gap_ms=round(gap * 1000.0, 1) if gap is not None else None, n=count, looks=looks, error=failed)
    except Exception:
        logger.debug('Could not time a computer action', exc_info=True)
