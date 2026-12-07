"""Keeping the main assistant a coordinator.

The prompt tells an assistant with every tool (agents/all_tools.py) and
Delegate to look things up itself and hand the doing to helpers. This adds a
soft reminder, never a block: once it has made a few doing calls itself in one
reply, the next round carries a one-line note to hand the rest over. A block
would strand it where no helper can run (task runs, no key for another model),
so it can always carry on.

Setting COGNITRIX_COORDINATOR_STYLE: balanced (after 3 doing calls, the
default), strict (after 1) or off.
"""
from __future__ import annotations

from typing import Any

from cognitrix.app_settings import get as app_setting
from cognitrix.swarms.tool_sets import BUNDLES

STYLES = {'strict': 1, 'balanced': 3, 'off': 0}

# Calls that do things, as opposed to looking. Reading, searching and
# checking stay the assistant's own work.
DOING = frozenset(
    (BUNDLES['edit'] | BUNDLES['code'] | BUNDLES['computer'])
    - BUNDLES['read'] - {'done with files', 'take screenshot', 'show screenshot', 'list windows', 'look at window'}
) | frozenset({'publish app', 'send email', 'run on device', 'run on tailnet device', 'generate image'})

# Same text every round, so once it appears the prompt stays the same (prompt cache).
NUDGE = ('You have been doing steps yourself in this reply. You coordinate: hand the rest of the doing '
         '(changes, commands, browsing, building) to a helper with Delegate, with a full brief, and keep your own '
         'calls for looking and checking. Carry on yourself only if no helper can do it.')


def _key(name: Any) -> str:
    return str(name or '').strip().lower().replace('_', ' ')


def _call_name(call: Any) -> str:
    if isinstance(call, dict):
        fn = call.get('function') if isinstance(call.get('function'), dict) else None
        return _key((fn or {}).get('name') or call.get('name'))
    fn = getattr(call, 'function', None)
    return _key(getattr(fn, 'name', None) or getattr(call, 'name', None))


def style() -> str:
    value = str(app_setting('COGNITRIX_COORDINATOR_STYLE', 'balanced') or 'balanced').strip().lower()
    return value if value in STYLES else 'balanced'


def coordinates(agent: Any) -> bool:
    """Whether ``agent`` is held to coordinating: it has every tool and Delegate."""
    if not getattr(agent, 'all_tools', None):
        return False
    return any(_key(getattr(t, 'name', '')) == 'delegate' for t in getattr(agent, 'tools', None) or [])


def doing_calls(tool_calls: Any) -> int:
    """How many of ``tool_calls`` do things rather than look."""
    return sum(1 for call in tool_calls or [] if _call_name(call) in DOING)


def nudge(agent: Any, doing_so_far: int) -> str:
    """The reminder for the next round, or '' when none is due."""
    limit = STYLES[style()]
    if not limit or doing_so_far < limit or not coordinates(agent):
        return ''
    from cognitrix.tools.utils import current_execution_context

    if current_execution_context().run_id is not None:
        return ''  # no helpers inside task runs
    return NUDGE
