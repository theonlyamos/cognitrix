"""Check Plan Limits: how much of each coding agent CLI's plan is left.

The same readings the chat box gauge, the Usage page and the Dashboard show
(cognitrix/usage/harness_limits.py): each CLI's 5-hour, weekly and per-model
windows, when they reset, and whether a limit has run out. It only reads.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome

PLAN_LIMITS_TOOL_CATEGORY = 'usage'


def _when(value: Any) -> str:
    from cognitrix.usage import harness_limits

    when = harness_limits.parse_time(value)
    if not when:
        return ''
    local = when.astimezone()
    return f"{local.strftime('%a %d %b %H:%M')} ({_in(when)})"


def _in(when: datetime) -> str:
    from cognitrix.usage import harness_limits

    mins = round((when - harness_limits._now()).total_seconds() / 60)
    if mins <= 0:
        return 'now'
    days, rest = divmod(mins, 24 * 60)
    hours, minutes = divmod(rest, 60)
    parts = [f'{days} d'] if days else []
    if hours:
        parts.append(f'{hours} h')
    if minutes and not days:
        parts.append(f'{minutes} m')
    return 'in ' + ' '.join(parts or ['1 m'])


def describe(snapshot: dict[str, Any], cli: str = '', model: str = '', owner: str = '') -> str:
    """The readings as lines an agent can read and repeat. ``owner``: the
    person's sandbox key, for rows read in their sandbox computer."""
    from cognitrix.usage import harness_limits

    rows = [c for c in snapshot.get('clis') or [] if not cli or c['key'] == cli]
    if not rows:
        return ('No coding agent CLI is installed on this computer, and none runs on your plan in your sandbox '
                'computer.' if not cli else f'{cli} is not installed on this computer and has no reading.')
    lines = []
    for c in rows:
        sandbox = c.get('where') == 'sandbox'
        head = c['label'] + (' in your sandbox computer' if sandbox else '') + (f" ({c['plan']})" if c.get('plan') else '')
        if c.get('checked_at'):
            head += f", checked {_when(c['checked_at']).split(' (')[0]}"
        lines.append(head + ':')
        if not c.get('reports_limits'):
            lines.append("  This CLI doesn't report its limits; only a turn that runs out is noticed.")
        for w in c.get('windows') or []:
            left = max(0, round(100 - float(w.get('used') or 0)))
            reset = _when(w.get('resets_at'))
            stale = ' (the window has reset since this reading)' if w.get('stale') else ''
            lines.append(f"  - {w['label']}: {left}% left" + (f', resets {reset}' if reset else '') + stale)
        if not c.get('windows') and c.get('reports_limits'):
            lines.append('  No reading yet' + (f": {c['error']}" if c.get('error') else '.'))
        hit = c.get('hit')
        if hit:
            back = _when(hit.get('resets_at'))
            lines.append('  OUT OF USAGE' + (f' until {back}' if back else '') + (f": {hit['message']}" if hit.get('message') else ''))
        if model and cli and c['key'] == cli:
            # Only for a named model: with none, which model the CLI would use isn't known here.
            state = harness_limits.blocking(c['key'], model, owner=owner if sandbox else '')
            name = model
            if state['blocked']:
                back = _when(state['back_at'])
                lines.append(f'  A turn on {name} is blocked' + (f' until {back}.' if back else ' (no reset time known).'))
            else:
                lines.append(f'  A turn on {name} can run now.')
    return '\n'.join(lines)


@tool(category=PLAN_LIMITS_TOOL_CATEGORY)
async def check_plan_limits(cli: str = '', model: str = '', refresh: bool = False, *, parent: Any | None = None):
    """Check how much of each coding agent CLI's plan is left on this computer (Claude Code, Codex,
    Antigravity, ...), and in the person's sandbox computer when a CLI there runs on their plan: the 5-hour session, the week, per-model weeks such as Claude Code's Fable week,
    when each resets, and whether a limit has run out. It only reads.

    Use it before starting long work on a coding agent CLI, to pick a CLI with room, or to tell the
    person when a plan comes back.

    cli: one CLI ("claude-code", "codex", "antigravity-cli", "gemini-cli", "copilot-cli", "opencode"),
         or empty for all of them.
    model: with cli, also say whether a turn on this model is blocked and until when (a Sonnet turn
           isn't blocked by Claude Code's Fable week).
    refresh: ask the CLIs for a fresh reading first (each at most once a minute).

    Returns:
        str: One block per CLI: plan, each window's % left and reset time, and any limit that ran out.
    """
    from cognitrix.providers import harness
    from cognitrix.tools.utils import HostProcessMode, current_execution_context, signed_in_host_process_mode
    from cognitrix.usage import harness_limits

    local = signed_in_host_process_mode() != HostProcessMode.DENY
    person = getattr(current_execution_context(), 'user_id', None)
    plan_clis = harness_limits.sandbox_plan_clis(person) if person is not None else ()
    if not local and not plan_clis:
        return ToolOutcome.failure(
            'not_here', "Coding agent CLIs don't run on this server, and none runs on the person's plan in their "
            'sandbox computer, so there are no plan limits to check here. A Claude Code plan sign-in for the '
            'sandbox can be added in Settings, Models and keys, Coding agent CLIs.')
    key = str(cli or '').strip().lower()
    if key and key not in harness.HARNESSES:
        return ToolOutcome.failure('unknown_cli', 'Unknown CLI. Use one of: ' + ', '.join(harness.HARNESSES) + '.')
    if refresh:
        jobs = [harness_limits.refresh_sandbox(person)] if plan_clis and (not key or key in plan_clis) else []
        if local:
            jobs.append(harness_limits.refresh([key] if key else None))
        await asyncio.gather(*jobs)
    owner = harness_limits.sandbox_owner(person) if plan_clis else ''
    snap = await asyncio.to_thread(harness_limits.snapshot, local=local, owner=owner, sandbox_clis=plan_clis)
    return ToolOutcome.success(describe(snap, key, str(model or '').strip(), owner))
