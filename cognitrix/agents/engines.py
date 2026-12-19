"""The engines a new person can run their team on, which one to suggest, and
how to spread the starter team across them (the first-run setup wizard).

An engine is a coding agent CLI (Claude Code, Codex...) signed in with the
person's own plan, or their ChatGPT account (Sign in with ChatGPT). The rows
are built in api/routes/onboarding.py from harness_limits.snapshot() and
chatgpt_plan.status(); everything here is pure so it can be tested alone.
"""
from __future__ import annotations

from typing import Any

MIN_LEFT = 5
"""Never suggest an engine with less than this percent of its week left."""

# The specialists whose work is long and heavy go on the engine with most
# room; the lighter ones on the others. The Operator works on the person's
# screen and stays on the Assistant's engine.
HEAVY = ('coder', 'researcher', 'analyst')
LIGHT = ('reviewer', 'writer', 'designer')
STAYS = ('operator',)


def plan_label(key: str, plan: str) -> str:
    plan = str(plan or '').strip()
    if key == 'claude-code' and plan and not plan.lower().startswith('claude'):
        return f'Claude {plan}'
    return plan


def _is_free(plan: str) -> bool:
    return 'free' in str(plan or '').lower().split()


def room(key: str, windows: list[dict[str, Any]], model: str = '') -> tuple[int | None, str | None, str]:
    """(percent left, when that window resets, 'week'|'month') from the
    tightest weekly window that meters ``model`` (monthly on Free/Go plans).
    None left: no such window is known."""
    from cognitrix.usage.harness_limits import applies

    for kind, period in (('weekly', 'week'), ('monthly', 'month')):
        pool = [w for w in windows or [] if w.get('kind') == kind and applies(key, w, model)]
        if pool:
            tight = max(pool, key=lambda w: float(w.get('used') or 0))
            return max(0, min(100, round(100 - float(tight.get('used') or 0)))), tight.get('resets_at'), period
    return None, None, 'week'


def _probe_failed(reading: dict[str, Any]) -> str:
    """'timeout' or 'error' when the latest limits check failed (its error is
    newer than its last good reading), else ''. A failed check keeps the
    plan and windows of the last good one, which no longer prove a sign-in."""
    from cognitrix.usage.harness_limits import TIMED_OUT, parse_time

    error = str(reading.get('error') or '')
    if not error:
        return ''
    failed_at, checked_at = parse_time(reading.get('error_at')), parse_time(reading.get('checked_at'))
    # A good reading clears the error, so one still here is the latest
    # result unless a newer good reading says otherwise.
    if checked_at and failed_at and failed_at <= checked_at:
        return ''
    low = error.lower()
    return 'timeout' if error == TIMED_OUT or 'timed out' in low or 'timeout' in low else 'error'


def cli_engine(key: str, label: str, models: tuple[str, ...] | list[str], *, installed: bool,
               reading: dict[str, Any] | None, reports_limits: bool, blocked: str | None = None,
               blocked_models: dict[str, str] | None = None) -> dict[str, Any]:
    """One CLI as an engine. ``reading``: its harness_limits.snapshot() row
    (None when it has none). Signed in: the latest limits probe returned a
    plan (or a clean reading of its windows); a failed latest probe is not
    signed in (unknown when it timed out); a CLI that never reports limits
    (Copilot, OpenCode) is None, unknown. ``blocked_models``: model -> why,
    for models whose own limit is used up while others still run; the
    default model is the first one that isn't."""
    reading = reading or {}
    windows = list(reading.get('windows') or [])
    blocked_models = dict(blocked_models or {})
    default_model = next((m for m in models if m not in blocked_models), models[0] if models else '')
    failed = _probe_failed(reading)
    if not installed:
        signed_in: bool | None = False
    elif not reports_limits:
        signed_in = None
    elif failed:
        signed_in = None if failed == 'timeout' else False
    elif reading.get('plan') or windows:
        signed_in = True
    else:
        signed_in = None  # not asked yet
    left, resets_at, _period = room(key, windows, default_model)
    return {
        'id': key, 'label': label, 'kind': 'harness',
        'installed': bool(installed), 'signed_in': signed_in,
        'plan': plan_label(key, reading.get('plan') or ''),
        'left': left if installed else None,
        'windows': windows,
        'resets_at': resets_at,
        'default_model': default_model, 'models': list(models),
        'recommended': False, 'reason': '', 'blocked': blocked,
        'blocked_models': blocked_models,
    }


def chatgpt_engine(*, signed_in: bool, theirs: bool, plan: str, default_model: str,
                   models: list[str] | None = None) -> dict[str, Any]:
    """The ChatGPT account as an engine. Its limits aren't readable: left None."""
    blocked = None
    if signed_in and not theirs:
        blocked = 'This ChatGPT account was connected by someone else on this engine'
    return {
        'id': 'chatgpt', 'label': 'ChatGPT account', 'kind': 'chatgpt',
        'installed': True, 'signed_in': bool(signed_in and theirs),
        'plan': plan if signed_in and theirs else '',
        'left': None, 'windows': [], 'resets_at': None,
        'default_model': default_model,
        'models': list(models or ([default_model] if default_model else [])),
        'recommended': False, 'reason': '', 'blocked': blocked,
        'blocked_models': {},
    }


def _why_not(e: dict[str, Any]) -> str:
    """Why ``e`` can't run the team at all ('' when it can)."""
    # Blocked first: on a shared server every CLI is also "not installed",
    # and the reason is that it runs only in the desktop app.
    if e.get('blocked'):
        return f"Not picked: {e['blocked']}"
    if not e.get('installed'):
        return 'Not installed on this computer' if e.get('kind') == 'harness' else 'Not connected'
    if e.get('signed_in') is False:
        return 'Not picked: not signed in' if e.get('kind') == 'harness' else 'Not picked: not connected'
    if _is_free(e.get('plan') or ''):
        return 'Not picked: on a free plan'
    left = e.get('left')
    if left is not None and left < MIN_LEFT:
        _left, _reset, period = room(e['id'], e.get('windows') or [], e.get('default_model') or '')
        return f'Not picked: {100 - left}% of this {period} is used'
    return ''


def usable(e: dict[str, Any]) -> bool:
    return not _why_not(e)


def ranked(engines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The engines that can run the team, best first: known room (most left
    first), then those whose limits aren't known (a confirmed sign-in before
    an unknown one), each group in the given order."""
    ok = [e for e in engines if usable(e)]
    known = sorted((e for e in ok if e.get('left') is not None), key=lambda e: -e['left'])
    unknown = sorted((e for e in ok if e.get('left') is None), key=lambda e: e.get('signed_in') is not True)
    return known + unknown


def recommend(engines: list[dict[str, Any]]) -> str | None:
    """Mark the suggested engine (``recommended``) and give every engine its
    ``reason``, in place. Returns the suggested id, None when none qualifies.

    Among signed-in engines on a paid plan the one with most of its week left
    wins; one under MIN_LEFT never does. An engine whose limits aren't known
    (Copilot, the ChatGPT account) is suggested only when none with known
    room qualifies."""
    order = ranked(engines)
    best = order[0] if order else None
    for e in engines:
        e['recommended'] = e is best
        why = _why_not(e)
        if why:
            e['reason'] = why
        elif e is best:
            if e.get('left') is not None:
                plan = f" on {e['plan']}" if e.get('plan') else ''
                e['reason'] = f"Picked: most room left this week ({e['left']}% left{plan})"
            else:
                e['reason'] = "Picked: signed in, though its usage limits aren't reported"
        elif best.get('left') is not None and e.get('left') is None:
            e['reason'] = f"Not picked: its usage limits aren't reported, and {best['label']} has room"
        else:
            e['reason'] = f"Not picked: {best['label']} has more room this week"
    return best['id'] if best else None


def _model_for(key: str, provider: str, model: str) -> tuple[str, str]:
    """The model a specialist gets on ``provider``/``model``, as
    starter_team._llm_for picks it (the provider's smaller model for the
    fast ones), and a note when it changed."""
    from cognitrix.agents import starter_team
    from cognitrix.providers import catalog

    spec = next((s for s in starter_team.SPECIALISTS if s.key == key), None)
    fast = starter_team.FAST_MODELS.get(str(provider or '').lower())
    if spec is not None and spec.fast and fast:
        note = catalog.note_for(provider, fast) if spec.sees else None
        if not spec.sees or (note is not None and 'vision' in note.tags):
            return fast, ' (its smaller, faster model)'
    return model, ''


def team_plan(engines: list[dict[str, Any]], provider: str, model: str) -> dict[str, Any]:
    """Who runs on which engine: heavy work (code, research, data) on the
    engine with most room, reviews and lighter writing on the others, the
    Operator on the Assistant's engine. With one engine (or an Assistant on
    an API key), everyone uses the Assistant's engine."""
    from cognitrix.agents import starter_team

    provider = str(provider or '').strip().lower()
    by_id = {e['id']: e for e in engines}
    pool = ranked(engines)
    mine = by_id.get(provider)
    label = (mine or {}).get('label') or provider

    def model_on(e: dict[str, Any]) -> str:
        return model if e['id'] == provider and model else (e.get('default_model') or '')

    picks: dict[str, tuple[str, str, str]] = {}
    if mine is None or len(pool) < 2:
        for s in starter_team.SPECIALISTS:
            picks[s.key] = (provider, model, f"Uses the Assistant's engine ({label})")
        if mine is None:
            note = f"Everyone uses the Assistant's engine ({label})."
        else:
            note = f"Only one engine has room, so everyone uses the Assistant's engine ({label})."
    else:
        top, others = pool[0], pool[1:] or pool[:1]
        left = f", {top['left']}% left this week" if top.get('left') is not None else ''
        for key in HEAVY:
            picks[key] = (top['id'], model_on(top), f"Heavy work goes on the engine with most room ({top['label']}{left})")
        for i, key in enumerate(LIGHT):
            e = others[i % len(others)]
            why = (f"A second opinion from another engine ({e['label']})" if key == 'reviewer' and e is not top
                   else f"Lighter work, kept off {top['label']} to save its room" if e is not top
                   else f"Runs on {e['label']}")
            picks[key] = (e['id'], model_on(e), why)
        for key in STAYS:
            picks[key] = (provider, model, f"Works on your screen, so it stays on the Assistant's engine ({label})")
        used = [e['label'] for e in pool if any(p[0] == e['id'] for p in picks.values())]
        if mine is not None and mine['label'] not in used:
            used.append(mine['label'])
        note = (f"Spread across {', '.join(used[:-1])} and {used[-1]}: heavy work on the one with most room."
                if len(used) > 1 else f"Everyone uses {used[0]}.")

    from cognitrix.providers import harness

    agents = []
    for s in starter_team.SPECIALISTS:
        p, m, why = picks[s.key]
        m, changed = _model_for(s.key, p, m)
        agents.append({'key': s.key, 'name': s.name, 'provider': p, 'model': m, 'reason': why + changed,
                       # What a specialist on a CLI may do there (read_only for review and research).
                       'harness_mode': starter_team.default_harness_mode(s.key) if harness.is_harness(p) else None})
    return {'agents': agents, 'note': note}
