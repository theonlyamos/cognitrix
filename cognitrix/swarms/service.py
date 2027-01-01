"""How a swarm runs.

A lead agent starts a swarm from its chat (Spawn Workers). Each worker is a
job with a brief, run by a saved agent or by a copy of the lead in a made-up
role, in a chat of its own with a fresh context. Workers wait their turn
behind a concurrency limit, and behind the workers they depend on. When a
worker ends, its reply is saved to a file in the swarm's folder and a short
summary is kept. The lead is woken once with one combined report, not once
per worker.

Inside a task run (``inline``), workers are copies of the step's agent run in
the task's own process, and Spawn Workers waits for them.

Limits: workers per swarm, workers running at once (per swarm and per
person), tokens per swarm, one level deep (a worker cannot start a swarm).
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cognitrix.app_settings import get as app_setting
from cognitrix.common import file_turns
from cognitrix.providers import catalog
from cognitrix.safety.caller_limits import of_turn
from cognitrix.swarms import fetch_cache, tool_sets, worktrees
from cognitrix.swarms.models import (
    DEFAULT_CONCURRENCY,
    ENDED,
    FINISHED_SWARM_STATUSES,
    SwarmRun,
    SwarmSettings,
    SwarmWorker,
    ceiling_concurrency,
    ceiling_tokens,
    ceiling_workers,
)

logger = logging.getLogger('cognitrix.log')

BRIEF_MAX_CHARS = 8000
INSTRUCTIONS_MAX_CHARS = 6000
WORKER_EFFORTS = ('low', 'medium', 'high', 'xhigh')
# A summary may be this long; with many workers each gets less, so the whole
# report stays near REPORT_SUMMARY_CHARS.
SUMMARY_MAX_CHARS = 2500
# Committing what a worker changed in its own copy (git add, commit, diff;
# a slow hook or a huge folder) may hold its result back at most this long.
COMMIT_WAIT_SECONDS = 180.0
SUMMARY_MIN_CHARS = 600
REPORT_SUMMARY_CHARS = 40_000
# Above this many fresh results, a small model merges the summaries first.
DIGEST_OVER = 10
RESULT_READ_CHARS = 24_000
NAME_MAX = 40
# Messages a worker may be sent after it started (lead and teammates together),
# and how many one teammate may send another.
MAX_MESSAGES_PER_WORKER = 6
MAX_MESSAGES_PER_PAIR = 3
# Jobs one worker may add to the board (Add Work).
MAX_ADDED_PER_WORKER = 3
MAX_COPIED_FILES = 20
MAX_COPIED_BYTES = 20 * 1024 * 1024
RATE_LIMIT_RETRIES = 2
RATE_LIMIT_DELAYS = (20.0, 60.0)
WATCH_SECONDS = 20.0
# Spawn Workers inside a task run waits at most this long for its workers.
INLINE_WAIT_SECONDS = 1500.0

_RATE_LIMIT = re.compile(r'\b(429|rate.?limit|overloaded|too many requests|quota)\b', re.IGNORECASE)
_NON_MODEL_ERROR_KINDS = frozenset({'device_call', 'agent_chat', 'timeout'})


def worker_timeout() -> float:
    """How long one worker turn may take. A worker is told to wrap up before
    then (TIME_WRAP_UP_AT), and one cut off at it still hands back a result
    (see :func:`_salvage`). Long enough for a full test run (one tool call may
    take 15 minutes)."""
    try:
        return max(60.0, float(app_setting('COGNITRIX_SWARM_WORKER_TIMEOUT', '') or 1800))
    except ValueError:
        return 1800.0


def stall_seconds() -> float:
    """A running worker with no new output for this long is called stalled."""
    try:
        return max(30.0, float(app_setting('COGNITRIX_SWARM_STALL_SECONDS', '') or 300))
    except ValueError:
        return 300.0


class SwarmError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def now_iso() -> str:
    return datetime.now(UTC).isoformat().replace('+00:00', 'Z')


# ---------------------------------------------------------------------------
# Settings and limits
# ---------------------------------------------------------------------------

async def get_settings(user_key: str) -> SwarmSettings:
    row = await SwarmSettings.find_one({'user_id': str(user_key)})
    return row or SwarmSettings(user_id=str(user_key))


def effective_limits(settings: SwarmSettings) -> dict[str, int]:
    """The person's own settings, held inside the admin's and the server's ceilings."""
    person_cap = min(ceiling_concurrency(), settings.admin_concurrency or ceiling_concurrency())
    worker_cap = min(ceiling_workers(), settings.admin_max_workers or ceiling_workers())
    return {
        'concurrency': max(1, min(settings.concurrency, person_cap)),
        'per_person': max(1, person_cap),
        'max_workers': max(1, min(settings.max_workers, worker_cap)),
        'token_budget': max(10_000, min(settings.token_budget, ceiling_tokens())),
        'auto_start': max(0, settings.auto_start),
    }


def public_settings(settings: SwarmSettings) -> dict[str, Any]:
    limits = effective_limits(settings)
    return {
        'enabled': bool(settings.enabled),
        'concurrency': limits['concurrency'],
        'max_workers': limits['max_workers'],
        'token_budget': limits['token_budget'],
        'auto_start': limits['auto_start'],
        'reader_cap': settings.reader_cap,
        'editor_cap': settings.editor_cap,
        'worker_models': dict(settings.worker_models or {}),
        'worker_effort': settings.worker_effort or '',
        'blocked_providers': list(settings.blocked_providers or []),
        'admin_providers': list(settings.admin_providers or []),
        'kinds': list(catalog.KINDS),
        'ceilings': {
            'concurrency': limits['per_person'],
            'max_workers': min(ceiling_workers(), settings.admin_max_workers or ceiling_workers()),
            'token_budget': ceiling_tokens(),
        },
    }


def provider_rules(settings: SwarmSettings) -> dict[str, Any]:
    """Which providers workers may use: {'blocked': [...], 'only': [...]}."""
    return {'blocked': list(settings.blocked_providers or []), 'only': list(settings.admin_providers or [])}


def _clean_providers(value: Any) -> list[str]:
    from cognitrix.providers import harness
    from cognitrix.providers.base import CHAT_MODEL_PROVIDERS

    if not isinstance(value, list):
        raise SwarmError('bad_setting', 'Give a list of providers')
    out = []
    for item in value:
        word = str(item or '').strip().lower()
        canonical = harness.harness_key(word)
        if canonical:
            word = canonical
        elif word not in CHAT_MODEL_PROVIDERS and not harness.is_harness(word):
            raise SwarmError('bad_setting', f'"{word}" is not a model provider')
        if word not in out:
            out.append(word)
    return out


def _clean_worker_models(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise SwarmError('bad_setting', 'worker_models must map a kind of job to a model')
    out: dict[str, str] = {}
    for kind, model in value.items():
        kind = str(kind or '').strip().lower()
        if kind != 'default' and kind not in catalog.KINDS:
            raise SwarmError('bad_setting', f'"{kind}" is not a kind of job ({", ".join(catalog.KINDS)}, default)')
        model = str(model or '').strip()
        if len(model) > 200:
            raise SwarmError('bad_setting', 'That model name is too long')
        if model and model.lower() != 'auto':
            out[kind] = model
    return out


def _setting_ceiling(key: str) -> int:
    """Largest value save_settings takes for a number setting: 100,000,000, or the
    server's ceiling for it (COGNITRIX_SWARM_MAX_*) when an admin set that higher."""
    ceiling = {
        'token_budget': ceiling_tokens, 'reader_cap': ceiling_tokens, 'editor_cap': ceiling_tokens,
        'concurrency': ceiling_concurrency, 'admin_concurrency': ceiling_concurrency,
        'max_workers': ceiling_workers, 'admin_max_workers': ceiling_workers,
    }.get(key)
    return max(100_000_000, ceiling() if ceiling else 0)


async def save_settings(user_key: str, changes: dict[str, Any], *, admin: bool = False) -> SwarmSettings:
    allowed = {'enabled', 'concurrency', 'max_workers', 'token_budget', 'auto_start', 'reader_cap', 'editor_cap',
               'worker_models', 'worker_effort', 'blocked_providers'}
    if admin:
        allowed = {'admin_concurrency', 'admin_max_workers', 'admin_providers'}
    clean: dict[str, Any] = {}
    for key, value in changes.items():
        if key not in allowed or value is None:
            continue
        if key == 'enabled':
            clean[key] = bool(value)
            continue
        if key in ('blocked_providers', 'admin_providers'):
            clean[key] = _clean_providers(value)
            continue
        if key == 'worker_models':
            clean[key] = _clean_worker_models(value)
            continue
        if key == 'worker_effort':
            word = str(value or '').strip().lower()
            if word in ('auto', 'default'):
                word = ''
            if word and word not in WORKER_EFFORTS:
                raise SwarmError('bad_setting', f'worker_effort is one of auto, {", ".join(WORKER_EFFORTS)}')
            clean[key] = word
            continue
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise SwarmError('bad_setting', f'{key} must be a whole number') from None
        low = 0 if key in ('auto_start', 'admin_concurrency', 'admin_max_workers', 'reader_cap', 'editor_cap') else 1
        if number < low or number > _setting_ceiling(key):
            raise SwarmError('bad_setting', f'{key} is out of range')
        clean[key] = number
    row = await SwarmSettings.find_one({'user_id': str(user_key)})
    if row is None:
        row = SwarmSettings(user_id=str(user_key), **clean)
        await row.save()
        return row
    if clean:
        await SwarmSettings.update_one({'id': row.id}, clean)
        for key, value in clean.items():
            setattr(row, key, value)
    return row


# ---------------------------------------------------------------------------
# What the lead asks for
# ---------------------------------------------------------------------------

@dataclass
class WorkerSpec:
    brief: str
    name: str = ''
    role: str = ''
    persona: str = ''
    model: str = ''
    may_edit: bool = False
    depends_on: list[str] = field(default_factory=list)
    agent: Any = None
    """The saved agent to run as, when the caller already found it (Project team)."""
    instructions: str = ''
    """A temporary worker's own instructions (it is then no saved agent and no copy of the lead)."""
    effort: str = ''
    tools: list[str] = field(default_factory=list)
    kind: str = ''
    max_tokens: int | None = None
    """None = the person's default cap; 0 = no cap."""


def slug(text: str, fallback: str = 'worker') -> str:
    text = re.sub(r'[^a-z0-9]+', '-', str(text or '').strip().lower()).strip('-')
    return text[:NAME_MAX].strip('-') or fallback


def parse_specs(workers: Any) -> list[WorkerSpec]:
    """Turn the tool's ``workers`` argument into checked specs."""
    if isinstance(workers, str):
        import json

        try:
            workers = json.loads(workers)
        except ValueError:
            raise SwarmError('bad_workers', 'workers must be a list of {"brief": ...} objects') from None
    if isinstance(workers, dict):
        workers = [workers]
    if not isinstance(workers, list) or not workers:
        raise SwarmError('bad_workers', 'Give at least one worker: [{"brief": "..."}]')
    specs: list[WorkerSpec] = []
    for item in workers:
        if isinstance(item, str):
            item = {'brief': item}
        if not isinstance(item, dict):
            raise SwarmError('bad_workers', 'Each worker is an object with at least a "brief"')
        brief = str(item.get('brief') or item.get('task') or '').strip()
        if not brief:
            raise SwarmError('brief_required', 'Every worker needs a brief saying what to do')
        if len(brief) > BRIEF_MAX_CHARS:
            raise SwarmError('brief_too_long', f'A brief holds at most {BRIEF_MAX_CHARS} characters')
        deps = item.get('depends_on') or item.get('after') or []
        if isinstance(deps, str):
            deps = [deps]
        name = str(item.get('name') or '').strip()
        instructions = str(item.get('instructions') or item.get('system_prompt') or '').strip()
        if len(instructions) > INSTRUCTIONS_MAX_CHARS:
            raise SwarmError('instructions_too_long',
                             f'Instructions hold at most {INSTRUCTIONS_MAX_CHARS} characters')
        effort = _check_effort(item.get('effort') or item.get('reasoning_effort'), name)
        kind_word = str(item.get('kind') or '').strip()
        kind = catalog.kind_of(kind_word)
        if kind_word and not kind:
            raise SwarmError('bad_kind', f'Worker "{name or brief[:30]}": kind is one of '
                                         f'{", ".join(catalog.KINDS)}.')
        tools = item.get('tools') or []
        if isinstance(tools, str):
            tools = [t.strip() for t in re.split(r'[,\n]', tools) if t.strip()]
        try:
            tools = tool_sets.check(tools if isinstance(tools, list) else [])
        except ValueError as exc:
            raise SwarmError('bad_tools', f'Worker "{name or brief[:30]}": {exc}') from None
        cap = item.get('max_tokens')
        try:
            cap = None if cap in (None, '') else max(0, int(cap))
        except (TypeError, ValueError):
            raise SwarmError('bad_cap', 'max_tokens must be a whole number (0 for no cap)') from None
        specs.append(WorkerSpec(
            brief=brief,
            name=name,
            role=str(item.get('role') or item.get('agent') or '').strip(),
            persona=str(item.get('persona') or '').strip()[:600],
            model=str(item.get('model') or '').strip(),
            may_edit=bool(item.get('may_edit') or item.get('edit')),
            depends_on=[slug(str(d), '') for d in deps if str(d).strip()],
            instructions=instructions, effort=effort, tools=tools, kind=kind, max_tokens=cap,
        ))
    return specs


def _check_effort(value: Any, name: str = '') -> str:
    """'' (its agent's own), 'auto' (by kind) or a reasoning effort."""
    word = str(value or '').strip().lower()
    if not word or word in ('same', 'default', 'inherit'):
        return ''
    if word == 'auto':
        return 'auto'
    if word not in WORKER_EFFORTS:
        raise SwarmError('bad_effort', f'Worker "{name}": effort is one of auto, {", ".join(WORKER_EFFORTS)}.')
    return word


def fan_out(items: Any, template: str, *, role: str = '', model: str = '', may_edit: bool = False,
            **shared: Any) -> list[dict[str, Any]]:
    """One worker per item: ``template`` with {item} replaced."""
    if isinstance(items, str):
        import json

        try:
            items = json.loads(items)
        except ValueError:
            items = [line.strip() for line in items.splitlines() if line.strip()]
    if not isinstance(items, list) or not items:
        raise SwarmError('bad_items', 'items must be a list')
    template = str(template or '').strip()
    if not template:
        raise SwarmError('brief_required', 'Fan-out needs a brief that says what to do with each item')
    out = []
    for item in items:
        text = item if isinstance(item, str) else _json(item)
        brief = template.replace('{item}', text) if '{item}' in template else f'{template}\n\nItem: {text}'
        out.append({'brief': brief, 'name': slug(text[:NAME_MAX], ''), 'role': role, 'model': model,
                    'may_edit': may_edit, **{k: v for k, v in shared.items() if v not in (None, '', [])}})
    return out


def _json(value: Any) -> str:
    import json

    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def parse_model(value: str, llm: Any, choices: list[catalog.Choice] | None = None) -> dict[str, str]:
    """'' (the agent's own), 'provider/model', a model name, or a size
    (small/fast, medium, large: the best of that size across every provider
    the person can use). 'auto' is handled by :func:`pick_model`."""
    value = str(value or '').strip()
    if not value or value.lower() in ('same', 'default', 'inherit', 'auto'):
        return {}
    provider = str(getattr(llm, 'provider', '') or '').lower()
    size = catalog.SIZE_WORDS.get(value.lower())
    if size:
        choices = catalog.menu(llm) if choices is None else choices
        found = catalog.pick(choices, size=size, tags=('cheap', 'fast') if size == 'small' else (),
                             prefer=provider)
        if found is None:
            from cognitrix.providers import harness, side

            if size == 'small':
                # The agent's own provider's small model, as "fast" always meant.
                from cognitrix.agents.starter_team import FAST_MODELS

                fast = FAST_MODELS.get(provider)
                if not fast and harness.is_harness(provider):
                    fast = side.harness_model_for_tier(provider, 'fast')
                return {'provider': provider, 'model': fast} if fast else {}
            if harness.is_harness(provider):
                tier = 'flagship' if size == 'large' else 'fast'
                picked = side.harness_model_for_tier(provider, tier)
                if picked:
                    return {'provider': provider, 'model': picked}
            raise ValueError(f'No {size} model can be used now: no provider with a working key has one.')
        return {'provider': found.provider, 'model': found.model}
    from cognitrix.providers.base import CHAT_MODEL_PROVIDERS

    from cognitrix.providers.harness import harness_key

    head, _, tail = value.partition('/')
    if tail and head.lower() in CHAT_MODEL_PROVIDERS:
        return {'provider': head.lower(), 'model': tail}
    if tail and harness_key(head):
        # A coding agent CLI's model ('codex/gpt-5.5', 'antigravity-cli/...').
        return {'provider': harness_key(head), 'model': tail.strip()}
    if choices:
        # A bare name another provider serves ("gemini-4-neon" for an Anthropic lead).
        same = next((c for c in choices if c.model == value and c.provider == provider), None)
        other = next((c for c in choices if c.model == value), None)
        if same is None and other is not None:
            return {'provider': other.provider, 'model': other.model}
    return {'provider': provider, 'model': value}


def _check_reachable(model: dict[str, str], agent: Any) -> None:
    """Refuse a model on another provider that has no working key (or is down now)."""
    from cognitrix.providers import harness

    provider = str((model or {}).get('provider') or '').lower()
    own = str(getattr(getattr(agent, 'llm', None), 'provider', '') or '').lower()
    if not provider or provider in (own, 'ollama'):
        return
    if harness.is_harness(provider):
        if catalog._usable(provider, model.get('model', '')):
            return
        why = harness.cannot_run_here(provider)
        if why:
            raise ValueError(f'{why}, so no worker can use {provider}/{model.get("model", "")}.')
        return
    if catalog._usable(provider, model.get('model', '')):
        return
    raise ValueError(f'{provider} has no working key here (or is down now), so no worker can use '
                     f'{provider}/{model.get("model", "")}.')


def _own_provider(agent: Any) -> str:
    return str(getattr(getattr(agent, 'llm', None), 'provider', '') or '').lower()


def _allowed_model(spec: Any, agent: Any, lead: Any, choices: list[catalog.Choice],
                   rules: dict[str, Any]) -> tuple[dict[str, str], str]:
    """A worker that would run on its agent's own model when the person's
    provider rules keep workers off that provider: the best allowed model for
    the job instead (``choices`` is already filtered by the rules)."""
    from cognitrix.providers import harness

    own = _own_provider(agent)
    if not own or catalog.allowed(own, rules):
        return {}, ''
    lead_provider = _own_provider(lead)
    pool = choices
    if not getattr(spec, 'may_edit', False):
        safe_pool = [c for c in choices if not (harness.is_harness(c.provider) and harness.cannot_run_here(c.provider, look_only=True))]
        if safe_pool:
            pool = safe_pool
    found = catalog.pick_for_kind(pool, spec.kind, lead_provider=lead_provider) if spec.kind else None
    if found is None:
        found = catalog.pick(pool, size='medium' if spec.may_edit else 'small',
                             tags=() if spec.may_edit else ('long', 'fast'), prefer=lead_provider)
    if found is None:
        raise ValueError(f'Your settings keep workers off {own}, and no allowed provider has a working key or signed-in CLI.')
    return {'provider': found.provider, 'model': found.model}, 'rules'


def _model_problem(value: str, exc: Exception, choices: list[catalog.Choice]) -> str:
    near = catalog.close_matches(value, choices)
    hint = f' Close matches you can use: {", ".join(near)}.' if near else ''
    return f'{exc}{hint} Swarm (action "models") lists every model you can use.'


def pick_model(spec: WorkerSpec, agent: Any, lead: Any, settings: SwarmSettings, *, temporary: bool,
               choices: list[catalog.Choice]) -> tuple[dict[str, str], str]:
    """(model, how) for a worker: {} keeps its agent's own model.

    In order: what the lead wrote; a saved agent's own model; the person's
    pick in Settings, Swarms for this kind of job; the lead agent's helpers'
    model (its agent page); then picked automatically by kind (a worker that
    only reads goes to a small model, one that edits keeps the lead's)."""
    llm = getattr(agent, 'llm', None)
    lead_llm = getattr(lead, 'llm', None)
    lead_provider = str(getattr(lead_llm, 'provider', '') or '').lower()
    value = str(spec.model or '').strip()
    if value and value.lower() != 'auto':
        return parse_model(value, llm, choices), 'lead'
    saved_agent = agent is not None and lead is not None and str(getattr(agent, 'id', '')) != str(getattr(lead, 'id', ''))
    if saved_agent and not value:
        return {}, 'agent'
    if not value:
        models = settings.worker_models or {}
        named = str((models.get(spec.kind) if spec.kind else '') or models.get('default') or '').strip()
        if named:
            try:
                return parse_model(named, lead_llm, choices), 'settings'
            except ValueError:
                logger.info('The worker model in Settings (%s) cannot be used now', named)
        helper = str(getattr(lead, 'sub_agent_model', '') or '').strip()
        if helper:
            if helper == 'same':
                return {}, 'agent_page'
            try:
                return parse_model(helper, lead_llm, choices), 'agent_page'
            except ValueError:
                logger.info("The lead's helpers' model (%s) cannot be used now", helper)
    found = None
    if spec.kind:
        found = catalog.pick_for_kind(choices, spec.kind, lead_provider=lead_provider)
    elif not spec.may_edit:
        found = catalog.pick(choices, size='small', tags=('long', 'fast'), prefer=lead_provider)
    # {} only when the pick is what this worker's own agent runs on anyway
    # (a saved agent on another model than the lead's keeps the pick).
    own = (str(getattr(llm, 'provider', '') or '').lower(), str(getattr(llm, 'model', '') or ''))
    if found is None or (found.provider, found.model) == own:
        return {}, 'auto'
    return {'provider': found.provider, 'model': found.model}, 'auto'


def pick_effort(spec: WorkerSpec, agent: Any, lead: Any, settings: SwarmSettings, model: dict[str, str]) -> str:
    """The worker's reasoning effort ('' = its agent's own)."""
    saved_agent = agent is not None and lead is not None and str(getattr(agent, 'id', '')) != str(getattr(lead, 'id', ''))
    effort = spec.effort
    if effort == 'auto' or (not effort and not saved_agent):
        effort = (settings.worker_effort if spec.effort != 'auto' else '') or catalog.kind_effort(spec.kind)
        if not effort and not spec.may_edit:
            effort = 'medium'
    return clamp_effort(effort if effort in WORKER_EFFORTS else '', model, agent)


def clamp_effort(effort: str, model: dict[str, str] | None, agent: Any = None) -> str:
    """``effort`` as the model that will run takes it: ``model``, or the
    agent's own when there is no override. '' for a model with no effort
    setting; the nearest one it has otherwise."""
    if not effort or effort not in WORKER_EFFORTS:
        return ''
    provider, name = (model or {}).get('provider', ''), (model or {}).get('model', '')
    if not provider:
        llm = getattr(agent, 'llm', None)
        provider, name = str(getattr(llm, 'provider', '') or ''), str(getattr(llm, 'model', '') or '')
    note = catalog.note_for(provider, name) if provider and name else None
    if note is None:
        return effort
    if not note.efforts:
        return ''  # the model takes no effort setting
    if effort not in note.efforts:
        known = [e for e in WORKER_EFFORTS if e in note.efforts]
        if not known:
            return ''
        return known[-1] if WORKER_EFFORTS.index(effort) > WORKER_EFFORTS.index(known[-1]) else known[0]
    return effort


# ---------------------------------------------------------------------------
# Live state (this process)
# ---------------------------------------------------------------------------

@dataclass
class _Live:
    swarm_id: str
    user_key: str
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    # Chat runs (or inline tasks) of running workers, by worker name.
    runs: dict[str, Any] = field(default_factory=dict)
    tasks: dict[str, asyncio.Task] = field(default_factory=dict)
    # Worker chats by worker name, to find the turn running there now.
    chats: dict[str, str] = field(default_factory=dict)
    spent: dict[str, int] = field(default_factory=dict)
    """Tokens as the budget counts them (see :func:`budget_tokens`), by worker."""
    raw: dict[str, int] = field(default_factory=dict)
    """Tokens as the provider reported them, by worker."""
    cost: dict[str, float] = field(default_factory=dict)
    capped: dict[str, int] = field(default_factory=dict)
    """Workers told to wrap up (1) or stopped (2) at their token cap."""
    activity: dict[str, tuple[int, float]] = field(default_factory=dict)
    pairs: dict[tuple[str, str], int] = field(default_factory=dict)
    added: dict[str, int] = field(default_factory=dict)
    over_budget: bool = False
    inline: bool = False
    # Lead tool calls holding on for the next report (it goes to them, not to a new lead turn).
    waiters: int = 0
    lead: Any = None
    ctx: Any = None
    warmed: dict[str, float] = field(default_factory=dict)
    # The person's provider rules for workers, read again before each turn starts.
    rules: dict[str, Any] = field(default_factory=dict)
    # Chat length when each worker's turn began: a stopped turn's own words come after it.
    turn_start: dict[str, int] = field(default_factory=dict)
    # Inline workers (task runs): the run whose inbox their turn reads, and their brief.
    inboxes: dict[str, Any] = field(default_factory=dict)
    texts: dict[str, str] = field(default_factory=dict)
    # The "time is nearly up" note of each worker's running turn.
    timers: dict[str, asyncio.TimerHandle] = field(default_factory=dict)
    # Workers whose turn has ended and whose result is being saved: a stop
    # now must not wipe it (it has nothing left to stop).
    finishing: set[str] = field(default_factory=set)
    # The in-memory turn of an inline worker cut off at its time limit
    # (its messages and tool results: it has no saved chat).
    worked: dict[str, list] = field(default_factory=dict)
    # Stopped while their result was being saved: no new turn for them.
    stop_requested: set[str] = field(default_factory=set)
    # Workers whose own copy is being committed now (git still running).
    committing: set[str] = field(default_factory=set)
    # A task run's swarm: when its step stops waiting (monotonic clock).
    deadline: float = 0.0
    """When the first worker of each prompt prefix started (see :func:`_prefix_key`)."""
    watchdog: asyncio.Task | None = None

    def total_spent(self) -> int:
        return sum(self.spent.values())

    def notify(self) -> None:
        self.changed.set()
        self.changed = asyncio.Event()


_LIVE: dict[str, _Live] = {}
# Strong references to background work (a bare create_task can be collected).
_BACKGROUND: set[asyncio.Task] = set()

# Editors without a copy of their own share the folder and take only a file
# in turns (cognitrix/common/file_turns.py). A worker is working while its
# turn runs.
def _worker_working(swarm_id: str, name: str) -> bool:
    live = _LIVE.get(swarm_id)
    return live is not None and (name in live.runs or name in live.tasks)


def _run_of(live: _Live | None, name: str) -> Any:
    """The worker's chat run working now. A message that came too late for a
    turn starts another one in the same chat (agent_chats), which the handle
    kept here does not know about: the chat's own current run is asked."""
    if live is None:
        return None
    run = live.runs.get(name)
    if run is not None and not getattr(run, 'running', False) and live.chats.get(name):
        from cognitrix.sessions import runs as chat_runs

        current = chat_runs.get_run(live.user_key, live.chats[name])
        if current is not None and getattr(current, 'running', False):
            live.runs[name] = run = current
    return run


def _tell_worker(swarm_id: str, name: str, text: str) -> bool:
    """A teammate waits for a file this worker holds: it reads so between steps."""
    live = _LIVE.get(swarm_id)
    run = _run_of(live, name)
    if (run is None or not getattr(run, 'running', False)) and live is not None:
        run = live.inboxes.get(name)  # an inline worker (a task run) reads its own inbox
    if run is None or not getattr(run, 'running', False):
        return False
    # Only for this turn: a note it never reads starts no new turn (runs.ADVISORY_SOURCES).
    return run.steer(text, source='file_turns') is not None


file_turns.register('swarm', _worker_working, _tell_worker)


def _editor(swarm_id: str, worker: SwarmWorker, *, shares: bool) -> tuple[str, str] | None:
    # Every worker may change files, so every worker that shares the folders
    # takes its turn on a file.
    return (f'swarm:{swarm_id}', worker.name) if shares else None


async def claim_file(path: str, *, wait: float | None = None) -> str:
    """See :func:`cognitrix.common.file_turns.claim_file`."""
    return await file_turns.claim_file(path, wait=wait)


def _spawn(coro) -> asyncio.Task:
    task = asyncio.get_running_loop().create_task(coro)
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)
    return task


async def settle() -> None:
    """Wait for background work to finish (tests)."""
    for _ in range(2000):
        pending = [t for t in _BACKGROUND if not t.done() and t is not asyncio.current_task()
                   and not getattr(t, '_swarm_watchdog', False)]
        from cognitrix.sessions import agent_chats

        if not pending and not agent_chats._TASKS:
            return
        await asyncio.sleep(0.01)
    raise AssertionError('swarm work did not settle')


def swarms_root() -> Path:
    from cognitrix.config import settings

    return (Path(settings.workdir) / 'swarms').resolve()


def running_workers(user_key: str) -> int:
    return sum(len(live.runs) + len(live.tasks) for live in _LIVE.values() if live.user_key == str(user_key))


async def workers_of(swarm_id: str) -> list[SwarmWorker]:
    rows = await SwarmWorker.find({'swarm_id': str(swarm_id)}) or []
    return sorted(rows, key=lambda w: w.position)


async def get_swarm(user_key: str, swarm_id: str) -> SwarmRun | None:
    row = await SwarmRun.get(str(swarm_id)) if swarm_id else None
    return row if row is not None and str(row.user_id) == str(user_key) else None


async def swarms_for_chat(user_key: str, session_id: str) -> list[SwarmRun]:
    rows = [s for s in await SwarmRun.find({'user_id': str(user_key), 'session_id': str(session_id)}) or []
            if s.status != 'drafting']  # a plan shows once all its parts are saved
    return sorted(rows, key=lambda s: s.started_at or '', reverse=True)


async def latest_for_chat(user_key: str, session_id: str) -> SwarmRun | None:
    rows = await swarms_for_chat(user_key, session_id)
    return next((s for s in rows if s.status in ('running', 'planned')), rows[0] if rows else None)


# ---------------------------------------------------------------------------
# Starting a swarm
# ---------------------------------------------------------------------------

async def start_swarm(
    user_key: str,
    lead: Any,
    specs: list[WorkerSpec],
    *,
    session_id: str = '',
    title: str = '',
    mode: str = 'fanout',
    review: bool = False,
    wake: dict[str, Any] | None = None,
    folders: list[dict[str, Any]] | None = None,
    sandbox: bool = False,
    inline: bool = False,
    ctx: Any = None,
    task_id: str = '',
    run_id: str = '',
    step_index: int = -1,
    planned: bool = False,
    project_id: str = '',
) -> SwarmRun:
    """Start a swarm, or with ``planned`` only write its workers down: they
    wait for the person's Start on the Swarm card (:func:`begin_plan`)."""
    from cognitrix.usage import caps

    capped = await caps.blocked_message(str(user_key))
    if capped:
        raise SwarmError('spending_cap', capped)
    settings = await get_settings(user_key)
    limits = effective_limits(settings)
    if len(specs) > limits['max_workers']:
        raise SwarmError(
            'too_many_workers',
            f'A swarm holds at most {limits["max_workers"]} workers; you asked for {len(specs)}. '
            'Split the job into fewer, larger parts.')
    from cognitrix.tools.chats import _browser_of
    from cognitrix.tools.utils import current_execution_context

    swarm = SwarmRun(
        user_id=str(user_key), session_id=str(session_id or ''), caller_limit=of_turn(ctx),
        agent_id=str(getattr(lead, 'id', '') or ''), agent_name=str(getattr(lead, 'name', '') or 'Lead'),
        title=(title or '').strip()[:80] or 'Swarm', mode=mode if mode in ('fanout', 'best_of') else 'fanout',
        review=bool(review), wake=_clean_wake(wake), folders=list(folders or []), sandbox=bool(sandbox),
        limits={k: limits[k] for k in ('concurrency', 'per_person', 'max_workers', 'token_budget')},
        task_id=str(task_id or ''), run_id=str(run_id or ''), step_index=step_index, started_at=now_iso(),
        project_id=str(project_id or ''), status='drafting' if planned and not inline else 'running',
        target={**await _lead_target(str(user_key), str(session_id or ''), sandbox=bool(sandbox),
                                     work_as=_lead_work_folder(lead) if sandbox else ''),
                # The person's browser the lead works in, for workers that browse (not in a task run).
                **(_browser_of(ctx or current_execution_context()) if not run_id else {})},
    )
    await swarm.save()
    folder = swarms_root() / str(swarm.id)
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.exception('Could not make the swarm folder %s', folder)
    await SwarmRun.update_one({'id': swarm.id}, {'folder': str(folder)})
    swarm.folder = str(folder)
    if swarm.status == 'drafting':
        try:
            await _add_rows(swarm, lead, specs, added_by='')
        except BaseException:
            await SwarmWorker.delete_many({'swarm_id': str(swarm.id)})
            await SwarmRun.delete_many({'id': swarm.id})
            shutil.rmtree(folder, ignore_errors=True)
            raise
        # Only now, with every part saved, can the plan be seen and started.
        await SwarmRun.update_one({'id': swarm.id}, {'status': 'planned'})
        swarm.status = 'planned'
        return swarm
    live = _LIVE[str(swarm.id)] = _Live(swarm_id=str(swarm.id), user_key=str(user_key), inline=inline,
                                         lead=lead, ctx=ctx)
    if inline:
        # The task step waits about this long (tools/swarm.py _inline_report):
        # its workers' turns end in time to hand back what they did.
        live.deadline = time.monotonic() + INLINE_WAIT_SECONDS
    try:
        await _add_rows(swarm, lead, specs, added_by='')
    except SwarmError:
        _LIVE.pop(str(swarm.id), None)
        await SwarmWorker.delete_many({'swarm_id': str(swarm.id)})
        await SwarmRun.delete_many({'id': swarm.id})
        shutil.rmtree(folder, ignore_errors=True)
        raise
    if inline and run_id:
        await _reuse_finished(swarm)
    live.watchdog = _spawn(_watch(str(swarm.id)))
    live.watchdog._swarm_watchdog = True  # type: ignore[attr-defined]
    await _advance(str(swarm.id))
    return swarm


async def begin_plan(user_key: str, swarm_id: str, changes: list[dict[str, Any]] | None = None) -> SwarmRun:
    """The person pressed Start on a planned swarm, after any changes:
    ``[{'name', 'agent_id'?, 'role'?, 'brief'?, 'remove'?}]``. Every part
    that stays must be done by an agent of the swarm's project (or the lead).

    Everything is checked before anything is written, and the same request
    can be sent again after a failure: a part already left out stays out."""
    swarm = await get_swarm(user_key, swarm_id)
    if swarm is None:
        raise SwarmError('swarm_not_found', 'No such swarm.')
    async with _plan_lock(str(swarm_id)):
        swarm = await SwarmRun.get(str(swarm_id)) or swarm
        if swarm.status != 'planned':
            raise SwarmError('not_planned', 'This plan has already been started or dropped.')
        settings = await get_settings(user_key)
        if not settings.enabled:
            raise SwarmError('swarms_off', 'Swarms are turned off in Settings, Swarms. Turn them on to start this plan.')
        from cognitrix.usage import caps

        capped = await caps.blocked_message(str(user_key))
        if capped:
            raise SwarmError('spending_cap', capped)
        lead = await _lead_agent(swarm)
        if lead is None:
            raise SwarmError('agent_not_found', 'The agent that made this plan no longer exists.')
        workers = await workers_of(str(swarm_id))
        by_name = {w.name: w for w in workers}
        team = await _plan_team(swarm)
        if swarm.project_id and not team:
            raise SwarmError('no_team', 'This project no longer has agents to give the parts to.')
        removed: set[str] = set()
        edits: dict[str, dict[str, Any]] = {}
        for change in changes or []:
            if not isinstance(change, dict):
                continue
            worker = by_name.get(str(change.get('name') or ''))
            if worker is None:
                continue  # left out by an earlier try of this same request
            if change.get('remove'):
                removed.add(worker.name)
                continue
            edit: dict[str, Any] = {}
            if 'brief' in change and change['brief'] is not None:
                brief = str(change['brief']).strip()
                if not brief:
                    raise SwarmError('brief_required', f'"{worker.name}" needs a job description.')
                if len(brief) > BRIEF_MAX_CHARS:
                    raise SwarmError('brief_too_long', f'A job description holds at most {BRIEF_MAX_CHARS} characters.')
                if brief != worker.brief:
                    edit['brief'] = brief
            wanted_id = str(change.get('agent_id') or '')
            agent = None
            picked_agent = bool(wanted_id or ('role' in change and change['role'] is not None))
            if picked_agent:
                # Who does it, as the person picked: this comes first.
                agent, role = (await _plan_agent_by_id(swarm, team, lead, wanted_id) if wanted_id
                               else await _plan_agent(swarm, team, lead, str(change['role'])))
                if str(agent.id) != worker.agent_id or role != worker.role:
                    edit.update({'role': role, 'agent_id': str(agent.id), 'agent_name': str(agent.name or ''),
                                 'model': {} if str(agent.id) != worker.agent_id else worker.model})
                    if str(agent.id) != str(lead.id):
                        edit.update({'temporary': False, 'instructions': ''})
            if change.get('instructions') is not None:
                # Made a temporary worker (instructions) or back to a plain part (none).
                text = str(change['instructions']).strip()
                if len(text) > INSTRUCTIONS_MAX_CHARS:
                    raise SwarmError('instructions_too_long',
                                     f'Instructions hold at most {INSTRUCTIONS_MAX_CHARS} characters.')
                assignee = str(edit.get('agent_id') or worker.agent_id)
                if text and picked_agent and assignee != str(lead.id):
                    # Instructions make a worker of the lead's own; a saved agent keeps its own.
                    raise SwarmError('plan_conflict', f'"{worker.name}" is given to {agent.name} and also has '
                                                      'instructions of its own, which only a worker of the lead '
                                                      'can have. Give it to the lead, or clear the instructions.')
                edit.update({'instructions': text, 'temporary': bool(text)})
                if text and assignee != str(lead.id):
                    agent = lead
                    edit.update({'agent_id': str(lead.id), 'agent_name': str(lead.name or ''), 'role': '',
                                 'model': {}})
            runs_as = agent or (lead if (edit.get('agent_id') or worker.agent_id) == str(lead.id) else None)
            if runs_as is None and (change.get('model') is not None or change.get('effort') is not None):
                from cognitrix.agents.access import find_visible_agent

                runs_as = await find_visible_agent(swarm.user_id, agent_id=worker.agent_id) or lead
            if change.get('model') is not None:
                edit['model'] = await _plan_model(swarm, lead, runs_as, worker, str(change['model']))
            if change.get('effort') is not None:
                word = _check_effort(change['effort'], worker.name)
                word = catalog.kind_effort(worker.kind) if word == 'auto' else word
                edit['effort'] = clamp_effort(word, edit.get('model', worker.model), runs_as)
            elif 'model' in edit and worker.effort:
                # The effort the plan had, as the newly picked model takes it.
                edit['effort'] = clamp_effort(worker.effort, edit['model'], runs_as)
            if edit:
                edits[worker.name] = edit
        kept = [w for w in workers if w.name not in removed]
        if not kept:
            raise SwarmError('empty_plan', 'Keep at least one part, or drop the plan instead.')
        settings_limits = effective_limits(settings)
        if len(kept) > settings_limits['max_workers']:
            raise SwarmError('too_many_workers', f'A swarm holds at most {settings_limits["max_workers"]} workers now; '
                                                 f'this plan has {len(kept)}. Leave some parts out.')
        if swarm.project_id:
            # Who the project has now, not when the plan was written.
            allowed = {str(a.id) for a in team} | {str(swarm.agent_id)}
            for worker in kept:
                agent_id = str((edits.get(worker.name) or {}).get('agent_id') or worker.agent_id)
                if agent_id not in allowed:
                    who = (edits.get(worker.name) or {}).get('agent_name') or worker.agent_name or 'Its agent'
                    raise SwarmError('not_in_team', f'{who} is no longer in this project. Pick someone else for '
                                                    f'"{worker.name}", or leave it out.')
        # Claimed in the database first: of two Starts (two tabs, two server
        # processes), only one gets past this line.
        if not await SwarmRun.update_one({'id': swarm.id, 'status': 'planned'}, {'status': 'starting'}):
            raise SwarmError('not_planned', 'This plan has already been started or dropped.')
        try:
            kept_names = {w.name for w in kept}
            for worker in workers:
                if worker.name in removed:
                    await SwarmWorker.delete_many({'id': worker.id})
                    continue
                edit = dict(edits.get(worker.name) or {})
                # Parts left out now or by an earlier try of this request.
                deps = [d for d in worker.depends_on if d in kept_names]
                if deps != list(worker.depends_on):
                    edit['depends_on'] = deps
                if edit:
                    await SwarmWorker.update_one({'id': worker.id}, edit)
            # The limits in Settings now, not when the plan was written.
            limits = {k: settings_limits[k] for k in ('concurrency', 'per_person', 'max_workers', 'token_budget')}
            await SwarmRun.update_one({'id': swarm.id}, {'status': 'running', 'started_at': now_iso(), 'limits': limits})
        except BaseException:
            # Back to a plan: the same Start can be sent again.
            await SwarmRun.update_one({'id': swarm.id, 'status': 'starting'}, {'status': 'planned'})
            raise
        swarm.status = 'running'
        live = _LIVE[str(swarm.id)] = _Live(swarm_id=str(swarm.id), user_key=str(swarm.user_id), lead=lead)
        live.watchdog = _spawn(_watch(str(swarm.id)))
        live.watchdog._swarm_watchdog = True  # type: ignore[attr-defined]
    await _advance(str(swarm.id))
    return await SwarmRun.get(str(swarm.id)) or swarm


_PLAN_LOCKS: dict[str, asyncio.Lock] = {}


async def _plan_model(swarm: SwarmRun, lead: Any, agent: Any, worker: SwarmWorker, value: str) -> dict[str, Any]:
    """A model the person picked for a part on the plan card ('' or auto: as the plan had it picked)."""
    word = value.strip()
    settings = await get_settings(swarm.user_id)
    rules = provider_rules(settings)
    choices = catalog.menu(getattr(lead, 'llm', None), rules=rules)
    how = 'person'
    try:
        if not word or word.lower() == 'auto':
            spec = WorkerSpec(brief=worker.brief or 'x', kind=worker.kind, may_edit=worker.may_edit)
            model, how = pick_model(spec, agent, lead, settings, temporary=worker.temporary, choices=choices)
            if not model:
                # Its own model, unless the rules keep workers off its provider.
                instead, why = _allowed_model(spec, agent, lead, choices, rules)
                if instead:
                    model, how = instead, why
        else:
            model = parse_model(word, getattr(agent, 'llm', None), choices)
        if not model and not catalog.allowed(_own_provider(agent), rules):
            raise ValueError(f'Your settings keep workers off {_own_provider(agent)}, '
                             'so this part cannot use its agent\'s own model.')
        if model and not catalog.allowed(model.get('provider', ''), rules):
            raise ValueError(f'Your settings keep workers off {model.get("provider")}.')
        _check_reachable(model, agent)
        if model and getattr(agent, 'llm', None) is not None:
            from cognitrix.providers.base import build_turn_llm

            build_turn_llm(agent.llm, model['provider'], model['model'])
    except ValueError as exc:
        raise SwarmError('bad_model', f'"{worker.name}": {_model_problem(word, exc, choices)}') from None
    return {**model, 'picked': how} if model else {}


def _plan_lock(swarm_id: str) -> asyncio.Lock:
    return _PLAN_LOCKS.setdefault(swarm_id, asyncio.Lock())


async def _plan_team(swarm: SwarmRun) -> list[Any]:
    """The agents a planned swarm's parts may be given to: its project's agents."""
    if not swarm.project_id:
        return []
    from cognitrix.projects.store import project_of
    from cognitrix.projects.team import team_agents

    project = await project_of(swarm.user_id, swarm.project_id)
    return await team_agents(project, swarm.user_id) if project is not None else []


async def _plan_agent(swarm: SwarmRun, team: list[Any], lead: Any, role: str) -> tuple[Any, str]:
    """The agent and role a part is moved to."""
    from cognitrix.agents.access import find_visible_agent
    from cognitrix.projects.team import role_for

    wanted = role.strip()
    if not wanted or wanted.lower() in ('self', 'me', 'copy') or wanted == str(getattr(lead, 'name', '')):
        return lead, ''
    if team:
        name, problem = role_for(team, lead, wanted)
        if problem:
            raise SwarmError('not_in_team', problem)
        agent = next(a for a in team if str(a.name) == name)
        return agent, name
    agent = await find_visible_agent(swarm.user_id, name=wanted)
    if agent is None:
        raise SwarmError('agent_not_found', f'There is no agent called "{wanted}".')
    return agent, str(agent.name)


async def _plan_agent_by_id(swarm: SwarmRun, team: list[Any], lead: Any, agent_id: str) -> tuple[Any, str]:
    """The agent a part is moved to, by id (two agents can share a name)."""
    if agent_id == str(getattr(lead, 'id', '')):
        return lead, ''
    agent = next((a for a in team if str(a.id) == agent_id), None)
    if agent is not None:
        return agent, str(agent.name)
    if team or swarm.project_id:
        raise SwarmError('not_in_team', 'That agent is not in this project.')
    from cognitrix.agents.access import find_visible_agent

    agent = await find_visible_agent(swarm.user_id, agent_id=agent_id)
    if agent is None:
        raise SwarmError('agent_not_found', 'That agent no longer exists.')
    return agent, str(agent.name)


def _lead_work_folder(lead: Any) -> str:
    """Whose sandbox work folder the lead's turn uses (read inside that turn)."""
    from cognitrix.common.sandbox_work import work_agent

    return str(work_agent(getattr(lead, 'id', None)) or '')


async def _lead_target(user_key: str, session_id: str, *, sandbox: bool, work_as: str = '') -> dict[str, Any]:
    """Where the lead chat works now, kept for every worker turn: its project,
    its paired PC (a linked browser is kept beside it, see start) and whether code runs in the
    sandbox (the lead turn's own choice, so an explicit "this machine" stays)."""
    out: dict[str, Any] = {'sandbox': bool(sandbox)}
    if sandbox and work_as:
        # Workers share the lead's sandbox work folder: its copy of the project.
        out['work_as'] = work_as
    if not session_id:
        return out
    from cognitrix.sessions.base import Session

    session = await Session.get(session_id)
    if session is None:
        return out
    out['project_id'] = str(getattr(session, 'project_id', None) or '')
    computer = str(getattr(session, 'computer', None) or '')
    if computer and await _is_pc(user_key, computer):
        out['computer'] = computer
    return out


async def _is_pc(user_key: str, device_id: str) -> bool:
    try:
        from cognitrix.computer.paired import is_browser
        from cognitrix.computer.paired.store import device_of

        device = await device_of(user_key, device_id)
    except Exception:
        logger.debug('Could not look up device %s', device_id, exc_info=True)
        return False
    return device is not None and not is_browser(device)


async def _target(swarm: SwarmRun) -> dict[str, Any]:
    """The swarm's kept target; worked out now for swarms from before it was kept."""
    if swarm.target:
        return swarm.target
    target = await _lead_target(swarm.user_id, swarm.session_id, sandbox=bool(swarm.sandbox))
    await SwarmRun.update_one({'id': swarm.id}, {'target': target})
    swarm.target = target
    return target


async def _caller_limit(swarm: SwarmRun) -> str:
    """Use the initiating turn even when a different worker or process schedules the next turn."""
    if swarm.caller_limit is None:
        # Older runs did not snapshot the caller. Recover a recorded limit from the lead
        # or an existing worker before starting new workers or resuming old ones.
        from cognitrix.sessions.base import Session

        lead = await Session.get(swarm.session_id) if swarm.session_id else None
        limit = getattr(lead, 'caller_limit', None)
        if not limit:
            for worker in await workers_of(str(swarm.id)):
                if worker.chat_id:
                    chat = await Session.get(worker.chat_id)
                    limit = getattr(chat, 'caller_limit', None)
                    if limit:
                        break
        swarm.caller_limit = limit or ''
        # A missing legacy limit must never overwrite one concurrently recorded on revival.
        if limit:
            await SwarmRun.update_one({'id': swarm.id}, {'caller_limit': limit})
    return swarm.caller_limit


async def check_work_sender(swarm: SwarmRun, *, outside: bool = False) -> str:
    # Briefs, replies and new jobs circulate among running workers. They all need
    # to have the sender's restriction before any of them can take its instructions.
    limit = await _caller_limit(swarm)
    if (outside or of_turn()) and not limit:
        raise SwarmError('caller_limit', 'This swarm is already working with the owner’s permissions. '
                         'Start a new swarm from this turn, or send a follow-up after it finishes.')
    return limit


async def drop_plan(user_key: str, swarm_id: str) -> SwarmRun:
    """The person dropped a plan: nothing runs."""
    swarm = await get_swarm(user_key, swarm_id)
    if swarm is None:
        raise SwarmError('swarm_not_found', 'No such swarm.')
    async with _plan_lock(str(swarm_id)):
        swarm = await SwarmRun.get(str(swarm_id)) or swarm
        workers = await workers_of(str(swarm_id))
        # Claimed in the database first, so a Start elsewhere can't run it
        # after this; parts left waiting by a stop halfway are ended at start-up.
        if not await SwarmRun.update_one({'id': swarm.id, 'status': 'planned'}, {
                'status': 'stopped', 'stop_reason': 'You dropped this plan.', 'finished_at': now_iso(),
                'reported': [w.name for w in workers]}):
            raise SwarmError('not_planned', 'This plan has already been started or dropped.')
        for worker in workers:
            await _end_worker(worker, 'stopped', error='The plan was dropped.')
        if swarm.folder:
            shutil.rmtree(swarm.folder, ignore_errors=True)
    return await SwarmRun.get(str(swarm_id)) or swarm


def _clean_wake(wake: dict[str, Any] | None) -> dict[str, Any]:
    wake = wake or {}
    until = str(wake.get('until') or 'all').lower()
    if until not in ('all', 'count', 'failure'):
        until = 'all'
    try:
        count = max(1, int(wake.get('count') or 1))
    except (TypeError, ValueError):
        count = 1
    return {'until': until, 'count': count}


async def _add_rows(swarm: SwarmRun, lead: Any, specs: list[WorkerSpec], *, added_by: str) -> list[SwarmWorker]:
    """Check the specs against what the swarm already has and save them."""
    from cognitrix.agents.access import find_visible_agent

    live = _LIVE.get(str(swarm.id))
    existing = await workers_of(str(swarm.id))
    limit = int((swarm.limits or {}).get('max_workers') or ceiling_workers())
    if len(existing) + len(specs) > limit:
        raise SwarmError('too_many_workers', f'This swarm is limited to {limit} workers.')
    if swarm.project_id and not (live and live.inline):
        await _team_only(swarm, lead, specs)
    names = {w.name for w in existing}
    order = max((w.position for w in existing), default=0)
    settings = await get_settings(swarm.user_id)
    rules = provider_rules(settings)
    await _ensure_prices()
    choices = catalog.menu(getattr(lead, 'llm', None), rules=rules)
    planned: list[tuple[WorkerSpec, str, Any, dict[str, str], str]] = []
    extras: dict[str, dict[str, Any]] = {}
    for spec in specs:
        base = slug(spec.name or spec.role, 'worker')
        name, n = base, 1
        while name in names:
            n += 1
            name = f'{base[:NAME_MAX - 4]}-{n}'
        names.add(name)
        agent = spec.agent if spec.agent is not None else lead
        role = spec.role
        if spec.agent is None and role and role.lower() not in ('self', 'copy', 'me') \
                and not spec.instructions and not (live and live.inline):
            found = (await find_visible_agent(swarm.user_id, name=role)
                     or await find_visible_agent(swarm.user_id, name=role.title()))
            if found is not None:
                agent = found
        if role.lower() in ('self', 'copy', 'me'):
            role = ''
        is_lead = str(getattr(agent, 'id', '')) == str(getattr(lead, 'id', ''))
        # Made up for this swarm: its own instructions, or a role that is no saved agent.
        temporary = is_lead and bool(spec.instructions or role)
        try:
            model, how = pick_model(spec, agent, lead, settings, temporary=temporary, choices=choices)
            if not model:
                instead, why = _allowed_model(spec, agent, lead, choices, rules)
                if instead:
                    model, how = instead, why
            if model and not catalog.allowed(model.get('provider', ''), rules):
                raise ValueError(f'Your settings keep workers off {model.get("provider")}.')
            _check_reachable(model, agent)
            if model and getattr(agent, 'llm', None) is not None:
                from cognitrix.providers.base import build_turn_llm

                build_turn_llm(agent.llm, model['provider'], model['model'])
        except ValueError as exc:
            raise SwarmError('bad_model', f'Worker "{name}": {_model_problem(spec.model, exc, choices)}') from None
        if model:
            model = {**model, 'picked': how}
        if spec.tools:
            # Tools the lead asked for that this worker can't have: said now,
            # before a worker starts without what its job needs.
            pool = agent.model_copy(update=tool_sets.under_lead(agent, lead)) if hasattr(agent, 'model_copy') \
                else agent
            _tools, missing = tool_sets.select(list(getattr(pool, 'tools', None) or []), spec.tools,
                                               kind=spec.kind, may_edit=spec.may_edit, temporary=temporary)
            if missing:
                raise SwarmError('missing_tools', f'Worker "{name}" asks for tools it cannot have: '
                                                  f'{", ".join(missing)}. Use tool sets or names of tools you hold '
                                                  '(Request Access asks the person for more), or leave them out.')
        effort = pick_effort(spec, agent, lead, settings, model)
        cap = spec.max_tokens
        if cap is None:
            cap = settings.editor_cap if spec.may_edit else settings.reader_cap
        extras[name] = {
            'instructions': spec.instructions, 'temporary': temporary, 'kind': spec.kind,
            'effort': effort, 'tools': list(spec.tools), 'max_tokens': max(0, int(cap or 0)),
        }
        planned.append((spec, name, agent, model, role))
    for spec, name, _agent, _model, _role in planned:
        unknown = [d for d in spec.depends_on if d not in names or d == name]
        if unknown:
            raise SwarmError('bad_dependency',
                             f'Worker "{name}" depends on {", ".join(unknown)}, which is not a worker of this swarm')
    # Workers that wait for each other in a circle would never start.
    graph = {w.name: list(w.depends_on or []) for w in existing}
    graph.update({name: list(spec.depends_on) for spec, name, _a, _m, _r in planned})
    state: dict[str, int] = {}

    def circular(node: str) -> bool:
        if state.get(node) == 1:
            return True
        if state.get(node) == 2:
            return False
        state[node] = 1
        found = any(circular(dep) for dep in graph.get(node, ()))
        state[node] = 2
        return found

    for _spec, name, _a, _m, _r in planned:
        if circular(name):
            raise SwarmError('bad_dependency',
                             f'Worker "{name}" is in a circle of workers that wait for each other. '
                             'Order them so that one can start first.')
    rows: list[SwarmWorker] = []
    for spec, name, agent, model, role in planned:
        order += 1
        row = SwarmWorker(
            swarm_id=str(swarm.id), user_id=swarm.user_id, name=name,
            role=role, persona=spec.persona,
            agent_id=str(getattr(agent, 'id', '') or ''), agent_name=str(getattr(agent, 'name', '') or ''),
            model=model, brief=spec.brief, depends_on=list(dict.fromkeys(spec.depends_on)),
            may_edit=spec.may_edit, position=order, added_by=added_by, **extras.get(name, {}),
        )
        await row.save()
        rows.append(row)
    return rows


async def _team_only(swarm: SwarmRun, lead: Any, specs: list[WorkerSpec]) -> None:
    """A Project team's workers are the project's agents, however they are
    added (the lead's plan or a worker's Add Work)."""
    from cognitrix.projects.team import role_for

    team = await _plan_team(swarm)
    if not team:
        # The project has no agents left: never someone from outside it.
        for spec in specs:
            role = str(spec.role or '').strip().lower()
            if spec.instructions:
                spec.agent = None
                continue
            if spec.agent is not None or role not in ('', 'self', 'me', 'copy'):
                raise SwarmError('not_in_team', 'This project has no agents to give work to now; only copies of the '
                                                'lead (role "self") can be added.')
            spec.agent, spec.role = None, 'self'
        return
    lead_id = str(getattr(lead, 'id', '') or '')
    for spec in specs:
        if spec.instructions:
            # A temporary worker made for this part works as the lead does.
            spec.agent = None
            continue
        if spec.agent is not None and any(str(a.id) == str(spec.agent.id) for a in team):
            continue
        name, problem = role_for(team, lead, spec.role)
        if problem:
            raise SwarmError('not_in_team', problem)
        agent = next((a for a in team if str(a.name) == name), None)
        if agent is None or str(agent.id) == lead_id:
            spec.agent, spec.role = None, 'self'
        else:
            spec.agent, spec.role = agent, name


async def add_workers(user_key: str, swarm_id: str, specs: list[WorkerSpec], *, added_by: str = '') -> list[SwarmWorker]:
    """More jobs for a running swarm (the lead, or a worker through Add Work)."""
    swarm = await get_swarm(user_key, swarm_id)
    live = _LIVE.get(str(swarm_id))
    if swarm is None or live is None or swarm.status != 'running':
        raise SwarmError('not_running', 'That swarm is not running any more.')
    await check_work_sender(swarm)
    if added_by:
        used = live.added.get(added_by, 0)
        if used + len(specs) > MAX_ADDED_PER_WORKER:
            raise SwarmError('too_many_added',
                             f'A worker may add at most {MAX_ADDED_PER_WORKER} jobs. Tell the lead what is left instead.')
        live.added[added_by] = used + len(specs)
    async with live.lock:
        rows = await _add_rows(swarm, live.lead or await _lead_agent(swarm), specs, added_by=added_by)
    await _advance(str(swarm_id))
    return rows


async def _lead_agent(swarm: SwarmRun) -> Any:
    from cognitrix.agents.access import find_visible_agent

    return await find_visible_agent(swarm.user_id, agent_id=swarm.agent_id)


def _brief_key(worker: SwarmWorker) -> str:
    """The job as a whole, for reusing a result of an earlier attempt of the
    same task step: everything that changes what the worker would produce."""
    job = {
        'role': worker.role, 'persona': worker.persona, 'brief': worker.brief, 'agent': worker.agent_id,
        'instructions': worker.instructions, 'tools': sorted(worker.tools or []), 'kind': worker.kind,
        'may_edit': worker.may_edit, 'effort': worker.effort, 'max_tokens': worker.max_tokens,
        'model': {k: v for k, v in (worker.model or {}).items() if k in ('provider', 'model')},
        'depends_on': sorted(worker.depends_on or []),
    }
    return hashlib.sha256(json.dumps(job, sort_keys=True, default=str).encode()).hexdigest()


async def _reuse_finished(swarm: SwarmRun) -> None:
    """A task step that is run again (after a restart or a retry) starts its
    swarm again: workers whose job already finished in the earlier attempt
    keep that result instead of doing it twice."""
    earlier = [s for s in await SwarmRun.find({'run_id': swarm.run_id}) or []
               if str(s.id) != str(swarm.id) and s.step_index == swarm.step_index]
    done: dict[str, SwarmWorker] = {}
    for old in earlier:
        for worker in await workers_of(str(old.id)):
            if worker.status == 'done' and worker.result_path and Path(worker.result_path).is_file():
                done.setdefault(_brief_key(worker), worker)
    if not done:
        return
    for worker in await workers_of(str(swarm.id)):
        old = done.get(_brief_key(worker))
        if old is None:
            continue
        await SwarmWorker.update_one({'id': worker.id}, {
            'status': 'done', 'summary': old.summary, 'result_path': old.result_path,
            'tokens': 0, 'started_at': old.started_at, 'finished_at': old.finished_at,
        })


# ---------------------------------------------------------------------------
# Moving the swarm forward
# ---------------------------------------------------------------------------

def _terminal_status(workers: list[SwarmWorker]) -> str:
    """Swarm status once every worker has ended."""
    if any(w.status == 'failed' for w in workers):
        return 'partial_failed' if any(w.status == 'done' for w in workers) else 'failed'
    return 'done'


async def _advance(swarm_id: str) -> None:
    """Start whatever may start now, then tell the lead if it is time to."""
    live = _LIVE.get(swarm_id)
    if live is None:
        return
    async with live.lock:
        swarm = await SwarmRun.get(swarm_id)
        if swarm is None:
            return
        workers = _held(live, await workers_of(swarm_id))
        if swarm.status == 'running':
            await _start_ready(live, swarm, workers)
            workers = _held(live, await workers_of(swarm_id))
        all_ended = all(w.status in ENDED for w in workers)
        if all_ended and swarm.status == 'running':
            if swarm.mode == 'best_of' and not swarm.judge:
                await _judge(swarm, workers)
            terminal = _terminal_status(workers)
            await SwarmRun.update_one({'id': swarm.id}, {
                'status': terminal, 'finished_at': now_iso(),
                'tokens': sum(w.tokens for w in workers),
            })
            swarm.status = terminal
        report = None
        if (not live.inline and not live.waiters and swarm.session_id and swarm.status != 'stopped'
                and _due(swarm, workers)):
            report = await _take_report(swarm, workers)
    live.notify()
    if report:
        _spawn(_deliver(swarm, report))
    if swarm.status != 'running' and not live.runs and not live.tasks and not live.finishing:
        _retire(swarm_id)


def _held(live: _Live | None, workers: list[SwarmWorker]) -> list[SwarmWorker]:
    """A worker whose result is saved but whose turn is still being wrapped up
    (its copy committed) counts as running for everything that schedules or
    reports: workers waiting for its branch start, the lead hears it ended and
    the swarm ends, only once that is done. Kept in the database too
    (branch_state), so a restart holds it as well."""
    for w in workers:
        if w.status not in ENDED:
            continue
        if w.branch_state == 'pending' or (
                live is not None and w.name in live.finishing and w.branch_state != 'failed'):
            w.status = 'running'
    return workers


async def view_workers(swarm_id: str) -> list[SwarmWorker]:
    """The swarm's workers as the lead and the scheduler see them (:func:`_held`)."""
    return _held(_LIVE.get(str(swarm_id)), await workers_of(str(swarm_id)))


def _retire(swarm_id: str) -> None:
    file_turns.forget(f'swarm:{swarm_id}')
    live = _LIVE.pop(swarm_id, None)
    if live is not None and live.watchdog is not None:
        live.watchdog.cancel()
    _spawn(tidy_swarm(swarm_id))


def keep_unmerged_days() -> float:
    """How long a branch with changes nobody merged is kept after its swarm
    ended (0 keeps it until it is merged or discarded)."""
    try:
        return max(0.0, float(app_setting('COGNITRIX_SWARM_KEEP_UNMERGED_DAYS', '') or 30))
    except ValueError:
        return 30.0


async def tidy_swarm(swarm_id: str) -> int:
    """A swarm is over: take away its workers' copies. Branches with changes
    nobody merged stay (Merge still works) until they are merged, discarded
    or older than :func:`keep_unmerged_days`. Returns copies tidied."""
    count = 0
    # A worker asked for more takes the same lock before it uses its copy, so
    # a copy is never taken away from a worker that is working again.
    async with _tidy_lock(str(swarm_id)):
        for listed in await workers_of(str(swarm_id)):
            worker = await SwarmWorker.get(str(listed.id))
            live = _LIVE.get(str(swarm_id))
            if worker is None or worker.status not in ENDED or (live is not None and (
                    worker.name in live.runs or worker.name in live.tasks)):
                continue
            tree = dict(worker.worktree or {})
            if not tree or tree.get('removed'):
                continue
            try:
                tidied = await asyncio.to_thread(worktrees.tidy, tree)
            except Exception as exc:
                logger.info('Could not tidy the copy of worker %s: %s', worker.name, exc)
                continue
            if tidied.get('tidy_error'):
                logger.info('Kept the copy of worker %s: %s', worker.name, tidied['tidy_error'])
            await SwarmWorker.update_one({'id': worker.id}, {'worktree': tidied})
            count += 1
    return count


# A plan still being written down or started after this long was left so
# by a process that stopped.
ABANDONED_SECONDS = 600


def _older_than(stamp: Any, seconds: float) -> bool:
    if isinstance(stamp, datetime):
        when = stamp
    else:
        try:
            when = datetime.fromisoformat(str(stamp).replace('Z', '+00:00'))
        except ValueError:
            return True
    # Rows keep updated_at in local time without a zone; our own stamps are UTC.
    now = datetime.now(UTC) if when.tzinfo is not None else datetime.now()
    return (now - when).total_seconds() > seconds


_TIDY_LOCKS: dict[str, asyncio.Lock] = {}


def _tidy_lock(swarm_id: str) -> asyncio.Lock:
    return _TIDY_LOCKS.setdefault(swarm_id, asyncio.Lock())


async def sweep() -> dict[str, int]:
    """At start: tidy copies of swarms that ended while the app was down, and
    delete unmerged branches kept longer than :func:`keep_unmerged_days`."""
    out = {'tidied': 0, 'branches': 0}
    days = keep_unmerged_days()
    for swarm in await SwarmRun.find({}) or []:
        if swarm.status in ('running', 'planned') or str(swarm.id) in _LIVE:
            continue
        last_touch = getattr(swarm, 'updated_at', None) or swarm.started_at
        if swarm.status in ('drafting', 'starting') and not _older_than(last_touch, ABANDONED_SECONDS):
            continue  # maybe still being written or started by another process
        if swarm.status == 'starting':
            # The app stopped halfway through a Start: a plan again (Start can be sent again).
            await SwarmRun.update_one({'id': swarm.id, 'status': 'starting'}, {'status': 'planned'})
            continue
        if swarm.status == 'drafting':
            # The app stopped while a plan was being written down: half a plan.
            await SwarmWorker.delete_many({'swarm_id': str(swarm.id)})
            await SwarmRun.delete_many({'id': swarm.id})
            if swarm.folder:
                shutil.rmtree(swarm.folder, ignore_errors=True)
            continue
        try:
            for worker in await workers_of(str(swarm.id)):
                if worker.status not in ENDED:
                    # Its swarm ended but the app stopped before this worker did.
                    await _end_worker(worker, 'stopped', error='The app stopped before it finished.')
            out['tidied'] += await tidy_swarm(str(swarm.id))
            if not days:
                continue
            for worker in await workers_of(str(swarm.id)):
                tree = dict(worker.worktree or {})
                kept_since = float(tree.get('removed_at') or 0)
                if tree.get('kept_branch') and kept_since and time.time() - kept_since > days * 86400:
                    # Git is asked first: new commits on it start its clock again,
                    # and a branch git would not delete stays as it is.
                    dropped = await asyncio.to_thread(worktrees.drop_branch, tree)
                    if dropped is None:
                        continue
                    await SwarmWorker.update_one({'id': worker.id}, {'worktree': dropped})
                    out['branches'] += bool(dropped.get('dropped'))
        except Exception:
            logger.exception('Could not tidy swarm %s', swarm.id)
    return out


def _blocked_by(worker: SwarmWorker, by_name: dict[str, SwarmWorker]) -> tuple[bool, str]:
    """(waiting, failed dependency name)."""
    waiting = False
    for dep in worker.depends_on:
        other = by_name.get(dep)
        if other is None:
            continue
        if other.status in ('failed', 'stopped') or (other.status == 'done' and (
                other.cut_short or other.branch_state == 'failed')):
            return False, dep
        if other.status != 'done':
            waiting = True
    return waiting, ''


async def _start_ready(live: _Live, swarm: SwarmRun, workers: list[SwarmWorker]) -> None:
    limits = swarm.limits or {}
    per_swarm = int(limits.get('concurrency') or DEFAULT_CONCURRENCY)
    per_person = int(limits.get('per_person') or ceiling_concurrency())
    budget = int(limits.get('token_budget') or 0)
    by_name = {w.name: w for w in workers}
    spent = sum((w.budget_tokens or w.tokens) for w in workers if w.name not in live.spent) + live.total_spent()
    if budget and spent >= budget and not live.over_budget:
        live.over_budget = True
        await _note(swarm, f'The swarm reached its token budget ({budget:,}). No more workers were started.')
    editors = [w for w in workers if w.may_edit]
    for worker in workers:
        if worker.status != 'queued' or worker.name in live.tasks or worker.name in live.runs:
            continue  # a worker waiting a moment to start (see _start_worker) is still queued
        waiting, failed = _blocked_by(worker, by_name)
        if failed:
            dep = by_name.get(failed)
            why = ('was cut short before it finished (its partial result is kept)' if dep is not None and
                   dep.status == 'done' and dep.cut_short else
                   'finished, but its changes could not be saved to its branch' if dep is not None and
                   dep.status == 'done' and dep.branch_state == 'failed' else 'did not finish')
            await _end_worker(worker, 'failed', error=f'It needed "{failed}", which {why}.')
            continue
        if live.over_budget:
            await _end_worker(worker, 'stopped', error='Not started: the swarm reached its token budget.')
            continue
        if waiting:
            continue
        active = len(live.runs) + len(live.tasks)
        if active >= per_swarm or running_workers(swarm.user_id) >= per_person:
            break
        key = _prefix_key(worker)
        if key in live.warmed:
            delay = max(0.0, WARM_SECONDS - (time.monotonic() - live.warmed[key]))
        else:
            live.warmed[key], delay = time.monotonic(), 0.0
        try:
            await _start_worker(live, swarm, worker, by_name, shares_folder=len(editors) > 1, delay=delay)
        except Exception as exc:
            logger.exception('Could not start swarm worker %s', worker.name)
            await _end_worker(worker, 'failed', error=f'Could not start: {exc}')


async def _end_worker(worker: SwarmWorker, status: str, *, error: str = '', **more: Any) -> None:
    changes = {'status': status, 'error': error[:1000], 'finished_at': now_iso(), 'stalled': False, **more}
    await SwarmWorker.update_one({'id': worker.id}, changes)
    for key, value in changes.items():
        setattr(worker, key, value)


async def _note(swarm: SwarmRun, text: str) -> None:
    notes = [*(swarm.notes or []), text][-10:]
    swarm.notes = notes
    await SwarmRun.update_one({'id': swarm.id}, {'notes': notes})


def worker_brief(swarm: SwarmRun, worker: SwarmWorker, by_name: dict[str, SwarmWorker], *,
                 edit_note: str = '', decisions: list[str] | None = None, board: bool = False,
                 fetched: list[str] | None = None) -> str:
    """Everything a worker knows: it sees only this message.

    ``decisions`` are the pinned decisions on the swarm's message board;
    ``board`` says the worker has the Board tool (not inside task runs)."""
    who = f' Your role: {worker.role}.' if worker.role else ''
    lines = [
        f'{swarm.agent_name} (agent) started this chat. You are "{worker.name}", one of several workers '
        f'on a bigger job ("{swarm.title}").{who}',
    ]
    if worker.persona:
        lines.append(worker.persona)
    lines += ['', '## Your job', worker.brief]
    deps = [by_name[d] for d in worker.depends_on if d in by_name and by_name[d].status == 'done']
    if deps:
        lines += ['', '## What teammates already found']
        for dep in deps:
            lines.append(f'### {dep.name}\n{dep.summary or "(no summary)"}')
        lines.append('Use Swarm Team (action "result", worker name) to read a teammate\'s full result.')
    if decisions:
        lines += ['', '## Decisions on the swarm board', 'Follow these; they apply to every worker.']
        lines += [f'- {d}' for d in decisions]
    lines += [
        '', '## How to work',
        '- This message is all you know about the job. Make sensible assumptions and list them; '
        'do not ask the person questions unless you cannot go on without an answer.',
        '- Stay inside your job. Other workers are doing the other parts.',
        '- Do what the job needs and no more: stop looking things up once you can answer it well. '
        'Every extra step costs tokens.',
        edit_note or '- You may change files and run commands in the working folders when the job needs it.',
        '- Finish with your complete result as your reply. Begin it with a short summary block the lead '
        'can act on without opening the rest:\n'
        '  Summary:\n'
        '  Answer: the result in one or two lines.\n'
        '  Key facts: the points the lead will rely on, each with its source (file, link).\n'
        '  Confidence: high, medium or low, and why.\n'
        '  Not done: what you left out or could not check ("nothing" if all done).\n'
        '  Then a blank line and the details, under headings. The reply is saved for the lead as a file, '
        'so put everything worth keeping in it. Files you save in your scratch folder are kept with it.',
        '- You cannot start workers yourself. If you find a separate job that is needed, add it with '
        'Swarm Team (action "add_work"), or say so in your result.',
    ]
    if worker.max_tokens:
        lines.append(f'- You have about {int(worker.max_tokens):,} tokens for this job. Plan for it: read only '
                     'what the job needs, and you will be told when to wrap up.')
    if board:
        lines.append(
            '- The swarm has a message board (Board tool). Post a finding there when other workers need it '
            'now (not your whole result), ask a question anyone in the swarm may know, or read what others '
            'found before you repeat their work.')
    already = fetched or []  # read off the event loop by the caller (fetch_cache.seen)
    if already:
        lines += ['', '## Already fetched in this swarm',
                  'Teammates already read these; fetching one again returns the saved copy at no cost:', *already]
    return '\n'.join(lines)


# Workers that share a prompt prefix start this far behind the first one, so
# its prompt is in the provider's cache by the time they send theirs.
WARM_SECONDS = 2.5
# Providers that write the cache only where a request marks it, so workers
# that start together would each pay to write the same prefix.
CACHE_MARKER_PROVIDERS = frozenset({'anthropic'})


def _prefix_key(worker: SwarmWorker) -> str:
    """Workers with the same key send the same tools and system prompt."""
    model = _override(worker)
    return '|'.join((worker.agent_id, worker.instructions if worker.temporary else '', ','.join(worker.tools or []),
                     worker.kind if worker.temporary else '', model.get('provider', ''), model.get('model', ''),
                     '1' if worker.may_edit else '0'))


async def _start_worker(live: _Live, swarm: SwarmRun, worker: SwarmWorker,
                        by_name: dict[str, SwarmWorker], *, shares_folder: bool, delay: float = 0.0) -> None:
    await _refresh_rules(live, swarm)
    if delay > 0 and not live.inline and await _warms_cache(swarm, worker):
        # Waits before anything is written: a restart in the meantime finds it
        # still queued and starts it afresh (no empty chat to "carry on" in).
        async def later() -> None:
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                live.tasks.pop(worker.name, None)
                await asyncio.shield(_end_worker(worker, 'stopped', error='Stopped before it started.'))
                _spawn(_advance(str(swarm.id)))
                raise
            live.tasks.pop(worker.name, None)
            try:
                await _start_worker(live, swarm, worker, by_name, shares_folder=shares_folder)
            except Exception as exc:
                logger.exception('Could not start swarm worker %s', worker.name)
                await _end_worker(worker, 'failed', error=f'Could not start: {exc}')
                await _advance(str(swarm.id))

        # Counts as running (it holds its slot) while it waits.
        live.tasks[worker.name] = _spawn(later())
        return
    await SwarmWorker.update_one({'id': worker.id}, {
        'status': 'running', 'started_at': worker.started_at or now_iso(), 'attempts': worker.attempts + 1,
    })
    worker.status = 'running'
    worker.attempts += 1
    decisions = await _board_decisions(swarm)
    if live.inline:
        fetched = await asyncio.to_thread(fetch_cache.seen, str(swarm.folder or ''))
        text = worker_brief(swarm, worker, by_name, edit_note=(
            '- You may change files in the working folders for this job.'),
            decisions=decisions, fetched=fetched)
        task = asyncio.get_running_loop().create_task(_run_inline(live, swarm, worker, text))
        live.tasks[worker.name] = task
        _BACKGROUND.add(task)
        task.add_done_callback(_BACKGROUND.discard)
        return

    from cognitrix.agents.access import find_visible_agent
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session

    agent = await find_visible_agent(swarm.user_id, agent_id=worker.agent_id)
    if agent is None:
        raise SwarmError('agent_not_found', 'The agent for this worker no longer exists')
    lead_session = await Session.get(swarm.session_id) if swarm.session_id else None
    target = await _target(swarm)
    # Readers look at the lead's PC; editors work on it. Kept from when the
    # swarm began, so a later switch of the lead chat moves no worker.
    pc = str(target.get('computer') or '')
    folders, tree, edit_note = await _worker_folders(
        swarm, worker, by_name, shares_folder=shares_folder, on_server=not pc and not swarm.sandbox)
    started_by = {
        'agent_id': swarm.agent_id, 'agent_name': swarm.agent_name,
        'session_id': swarm.session_id or None,
        'depth': agent_chats.depth_of(lead_session) + 1 if lead_session is not None else 1,
        'report_back': False, 'exchanges': 1,
        'via': 'swarm', 'swarm_id': str(swarm.id), 'worker': worker.name, 'role': worker.role,
        # Personal tools the lead gave this worker by name (swarms/tool_sets.py).
        'keep_tools': tool_sets.named_personal(worker.tools),
        **({'work_as': str(target['work_as'])} if target.get('work_as') else {}),
        **({'browser': str(target['browser'])} if target.get('browser') else {}),
    }
    session = await agent_chats.create_chat(swarm.user_id, agent, started_by, folders=folders,
                                            caller_limit=await _caller_limit(swarm))
    changes: dict[str, Any] = {'title': f'{swarm.title}: {worker.name}'[:120]}
    # Code runs where the lead's turn ran: an explicit "this machine" stays
    # so, instead of falling back to a project's shared sandbox.
    changes['run_in_sandbox'] = bool(swarm.sandbox)
    if swarm.sandbox and getattr(agent, 'code_on_my_computer', False) \
            and getattr(lead_session, 'run_in_sandbox', None) is not True:
        # A worker set to work on the person's own computer (the Operator) goes to the
        # sandbox only when the lead's chat chose it, not when it is there by default.
        changes['run_in_sandbox'] = False
    project_id = swarm.project_id or str(target.get('project_id') or '')
    if project_id:
        # Workers of a chat in a project work in that project (the one the
        # swarm began in): its instructions, knowledge, board channel, shared
        # sandbox or paired PC.
        changes['project_id'] = project_id
    if pc:
        # A worker works on the lead's paired PC like the lead does.
        changes['computer'] = pc
    try:
        from cognitrix.common.folders import scratch_folder

        scratch = scratch_folder(session.scratch_key()).to_dict()
        scratch['primary'] = not folders
        changes['folders'] = [*(folders or []), scratch]
    except Exception:
        logger.debug('No scratch folder for worker %s', worker.name, exc_info=True)
    await Session.update_one({'id': str(session.id)}, changes)
    for key, value in changes.items():
        setattr(session, key, value)
    row_changes: dict[str, Any] = {'chat_id': str(session.id)}
    if tree:
        row_changes['worktree'] = tree
    await SwarmWorker.update_one({'id': worker.id}, row_changes)
    worker.chat_id = str(session.id)
    worker.worktree = tree or worker.worktree
    fetched = await asyncio.to_thread(fetch_cache.seen, str(swarm.folder or ''))
    text = worker_brief(swarm, worker, by_name, edit_note=edit_note, decisions=decisions, board=True,
                        fetched=fetched)
    _run_chat_turn(live, swarm, worker, agent, session, text)


async def _warms_cache(swarm: SwarmRun, worker: SwarmWorker) -> bool:
    """Does this worker's provider cache only after a first request is done
    (so a worker sharing a prompt is worth starting a moment later)?"""
    provider = _override(worker).get('provider') or ''
    if not provider:
        from cognitrix.agents.access import find_visible_agent

        agent = await find_visible_agent(swarm.user_id, agent_id=worker.agent_id)
        provider = str(getattr(getattr(agent, 'llm', None), 'provider', '') or '')
    return provider.lower() in CACHE_MARKER_PROVIDERS


async def _board_decisions(swarm: SwarmRun) -> list[str]:
    try:
        from cognitrix.board.service import swarm_decisions

        return await swarm_decisions(swarm.user_id, str(swarm.id))
    except Exception:
        logger.debug('Could not read the board of swarm %s', swarm.id, exc_info=True)
        return []


def _stand_in(agent: Any, *, look_only: bool = False, rules: dict[str, Any] | None = None) -> tuple[Any, str, str]:
    """``(agent, why, failure)`` for a worker turn. An agent on a coding CLI
    that can't run here (a web server, CLI not installed) works on an API
    model instead (the same one the chat review and memory tidy use): the
    agent returned is a copy on that model and ``why`` says why. ``failure``
    is set (and the agent None) when there is no API model either."""
    from cognitrix.providers import backup
    from cognitrix.providers.harness import cannot_run_here
    from cognitrix.providers.side import background_llm

    llm = getattr(agent, 'llm', None)
    why = cannot_run_here(getattr(llm, 'provider', ''), look_only=look_only)
    if not why:
        return agent, '', ''
    token = backup.worker_rules.set(rules or None) if rules is not None else None
    try:
        candidate, _missing = background_llm(llm)
    finally:
        if token is not None:
            backup.worker_rules.reset(token)
    if candidate is None:
        return None, why, (f'{why}, and there is no API model to use instead. Add a key in Settings, Models and '
                           'keys, or give this part to another agent.')
    return agent.model_copy(update={'llm': candidate}), why, ''


def _stand_in_note(agent: Any, *, look_only: bool = False) -> str:
    """What a plan card says about a part whose agent's CLI can't run here."""
    stand_in, why, failure = _stand_in(agent, look_only=look_only)
    if not why:
        return ''
    if stand_in is None:
        return failure
    return f'{why}, so this part will use {stand_in.llm.model} instead.'


def _note_stand_in(worker: SwarmWorker, stand_in: Any, why: str) -> dict[str, Any] | None:
    """Keep what the card shows about this turn's model: the stand-in and why,
    or nothing once the agent's own model runs again (a follow-up after the
    agent was changed). Returns the new ``worker.model`` to save, or None."""
    old = dict(worker.model or {})
    if stand_in is not None:
        new = {'provider': str(stand_in.llm.provider), 'model': str(stand_in.llm.model), 'instead_of': why}
    elif old.get('instead_of'):
        new = {}
    else:
        return None
    if new == old:
        return None
    worker.model = new
    return new


# ---------------------------------------------------------------------------
# What a worker runs as
# ---------------------------------------------------------------------------

# No worker name in it: workers of one fan-out share it word for word, so it
# is read from the prompt cache after the first of them.
LEAN_PROMPT = (
    'You are a worker that {lead} made for one job in a swarm. You are not a saved agent: '
    'you exist for this job only and act for {lead}, with its access.\n\n'
    '## Your instructions\n{instructions}'
)


def worker_agent(agent: Any, worker: SwarmWorker, lead: Any = None) -> Any:
    """The agent a worker's turn runs as: its tools cut down to what the lead
    gave it (never personal tools unless named), its effort set, and for a
    temporary worker a short prompt of its own in place of the lead's."""
    if agent is None:
        return agent
    # A saved agent works within the lead's own access: never a tool the lead
    # lacks, never a looser setting than the lead's.
    ceiling = tool_sets.under_lead(agent, lead)
    if ceiling:
        agent = agent.model_copy(update=ceiling)
    update: dict[str, Any] = {}
    tools, _missing = tool_sets.select(list(getattr(agent, 'tools', None) or []), worker.tools,
                                       kind=worker.kind, may_edit=worker.may_edit, temporary=worker.temporary)
    if len(tools) != len(getattr(agent, 'tools', None) or []):
        update['tools'] = tools
    if worker.temporary:
        lines = [worker.instructions or '']
        if not worker.instructions:
            lines = [f'Your role: {worker.role}.' if worker.role else 'Do the job you are given.']
        if worker.persona:
            lines.append(worker.persona)
        lead_name = str(getattr(lead, 'name', '') or getattr(agent, 'name', '') or 'the lead')
        update['system_prompt'] = LEAN_PROMPT.format(lead=lead_name, instructions='\n'.join(lines).strip())
        update['sub_agents'] = []
    llm = getattr(agent, 'llm', None)
    if worker.effort and llm is not None and getattr(llm, 'reasoning_effort', '') != worker.effort:
        try:
            update['llm'] = llm.model_copy(update={'reasoning_effort': worker.effort})
        except Exception:
            logger.debug('Could not set the effort of worker %s', worker.name, exc_info=True)
    return agent.model_copy(update=update) if update else agent


def _override(worker: SwarmWorker) -> dict[str, str]:
    """The model a worker's turn switches to; {} for its agent's own (also
    when a stand-in or a fallback already decided the model)."""
    model = dict(worker.model or {})
    if model.get('instead_of') or model.get('fallback') or not model.get('provider') or not model.get('model'):
        return {}
    return {'provider': str(model['provider']), 'model': str(model['model'])}


def _set_override(agent: Any, model: dict[str, str], effort: str = '') -> None:
    from cognitrix.providers.base import build_turn_llm, turn_llm_override

    llm = getattr(agent, 'llm', None)
    if not model or llm is None:
        turn_llm_override.set(None)
        return
    picked = build_turn_llm(llm, model['provider'], model['model'])
    if effort and hasattr(picked, 'model_copy'):
        picked = picked.model_copy(update={'reasoning_effort': effort})
    turn_llm_override.set((llm.id, picked))


async def _ensure_prices() -> None:
    """The model price list, loaded once (a restart starts with none), so picks
    rank by price and costs are counted. Honours the price lookup setting."""
    try:
        from cognitrix.usage import pricing

        if not pricing._cache.get('prices'):
            await asyncio.wait_for(pricing.load(), timeout=10)
    except Exception:
        logger.debug('Could not load model prices', exc_info=True)


async def _refresh_rules(live: _Live, swarm: SwarmRun) -> dict[str, Any]:
    """The person's provider rules now (an admin may have changed them since the plan)."""
    try:
        live.rules = provider_rules(await get_settings(swarm.user_id))
    except Exception:
        logger.debug('Could not read the swarm settings of %s', swarm.user_id, exc_info=True)
    return live.rules


def _on_llm(agent: Any, model: dict[str, str], effort: str) -> Any:
    """``agent`` running on ``model`` itself (not through a turn override):
    for an agent on a coding CLI, whose turns never read the override."""
    from cognitrix.providers.base import build_turn_llm

    picked = build_turn_llm(agent.llm, model['provider'], model['model'])
    if effort and hasattr(picked, 'model_copy'):
        picked = picked.model_copy(update={'reasoning_effort': effort})
    return agent.model_copy(update={'llm': picked})


def _launch(live: _Live, worker: SwarmWorker, agent: Any) -> tuple[Any, dict[str, str], str, dict[str, Any] | None]:
    """What a worker's turn runs as, checked against the person's provider
    rules as they are now: ``(agent, override, failure, new worker.model)``.

    A model picked for the worker comes first: it also replaces a coding CLI
    that can't run here (no stand-in then). Without one, the agent's own
    model runs, or the stand-in for a CLI that can't run here. Whatever would
    run must be on a provider the rules allow: a worker without a model of its
    own then gets the best allowed model for its job, one with a model of its
    own on a kept-off provider fails with the reason."""
    from cognitrix.providers.harness import cannot_run_here, is_harness

    rules = live.rules or {}
    agent = worker_agent(agent, worker, live.lead)
    look_only = False  # every worker may change files
    model = _override(worker)
    noted: dict[str, Any] | None = None
    llm = getattr(agent, 'llm', None)
    if model:
        if not catalog.allowed(model['provider'], rules):
            return None, {}, (f'Your settings keep workers off {model["provider"]}, and the model picked for it '
                              f'({model["provider"]}/{model["model"]}) is there.'), None
        if llm is not None and (cannot_run_here(getattr(llm, 'provider', ''), look_only=look_only)
                                or is_harness(str(getattr(llm, 'provider', '') or ''))):
            try:
                return _on_llm(agent, model, worker.effort), {}, '', None
            except ValueError as exc:
                return None, {}, str(exc), None
        return agent, model, '', None
    stand_in, why, failure = _stand_in(agent, look_only=look_only, rules=rules)
    if stand_in is None:
        return None, {}, failure, None
    noted = _note_stand_in(worker, stand_in if why else None, why)
    provider = str(getattr(getattr(stand_in, 'llm', None), 'provider', '') or '').lower()
    if provider and not catalog.allowed(provider, rules):
        spec = WorkerSpec(brief=worker.brief or 'x', kind=worker.kind, may_edit=worker.may_edit)
        try:
            instead, _how = _allowed_model(spec, stand_in, live.lead,
                                           catalog.menu(getattr(live.lead, 'llm', None), rules=rules), rules)
            if not instead:
                raise ValueError(f'Your settings keep workers off {provider}.')
            _check_reachable(instead, stand_in)
            ran = _on_llm(agent, instead, worker.effort) if is_harness(provider) or why else stand_in
        except ValueError as exc:
            return None, {}, str(exc), noted
        worker.model = {**instead, 'picked': 'rules'}
        return ran, ({} if ran is not stand_in else instead), '', worker.model
    return stand_in, {}, '', noted


def _ratio(entry: dict[str, float] | None, key: str, default: float) -> float:
    if not entry or not entry.get('prompt'):
        return default
    value = entry.get(key)
    return float(value) / float(entry['prompt']) if value is not None else default


def budget_tokens(usage: dict, provider: str, model: str, lead_llm: Any = None) -> tuple[int, int, float]:
    """(raw tokens, budget tokens, dollars) for one model call.

    Raw is what the provider reported. The budget counts cache reads at what
    they cost next to fresh input (a tenth on Claude) and a worker on another
    model at its price next to the lead's model, so a budget means the same
    whichever models the workers use. Dollars are 0 when the price is unknown."""
    try:
        prompt = max(0, int(usage.get('prompt_tokens') or 0))
        out = max(0, int(usage.get('completion_tokens') or 0))
        read = min(prompt, max(0, int(usage.get('cached_tokens') or 0)))
        written = min(prompt - read, max(0, int(usage.get('cache_write_tokens') or 0)))
    except (TypeError, ValueError):
        return 0, 0, 0.0
    raw = prompt + out
    entry = catalog.price_of(provider, model) if provider and model else None
    read_weight = _ratio(entry, 'cache_read', 0.1)
    write_weight = _ratio(entry, 'cache_write', 1.0)
    fresh = prompt - read - written
    lead_entry = None
    if lead_llm is not None:
        lead_entry = catalog.price_of(str(getattr(lead_llm, 'provider', '') or ''),
                                      str(getattr(lead_llm, 'model', '') or ''))
    if entry and lead_entry and lead_entry.get('prompt') and entry.get('prompt') \
            and lead_entry.get('completion') and entry.get('completion'):
        # Input (fresh, cache reads and writes) at the worker's input prices next
        # to the lead's fresh input; output at the output prices next to the lead's output.
        prompt_cost = (fresh * entry['prompt'] + read * entry.get('cache_read', entry['prompt'] * read_weight)
                       + written * entry.get('cache_write', entry['prompt'] * write_weight))
        weighted = prompt_cost / float(lead_entry['prompt']) + out * float(entry['completion']) / float(
            lead_entry['completion'])
    else:
        weighted = fresh + read * read_weight + written * write_weight + out
    dollars = 0.0
    if entry:
        dollars = (fresh * entry['prompt'] + read * entry.get('cache_read', entry['prompt'])
                   + written * entry.get('cache_write', entry['prompt']) + out * entry['completion'])
    return raw, int(round(weighted)), dollars


WRAP_UP_AT = 1.0
STOP_AT = 3.0
WRAP_UP_NOTE = ('You have used the tokens set aside for your job ({used:,} of {cap:,}). Stop looking things '
                'up now: finish with your complete result from what you have (begin with "Summary:") and say what '
                'is left undone.')
TIME_WRAP_UP_AT = 0.8
TIME_NOTE = ('Your time for this job is nearly up (about {left} minute(s) left). Do not start anything long now '
             '(no new test runs or builds): finish with your complete result from what you have (begin with '
             '"Summary:") and say what is left undone.')


def _counter(live: _Live, swarm: SwarmRun, worker: SwarmWorker):
    """The usage sink of a worker's turns: counts its tokens and cost, and
    keeps it near its token cap (told to wrap up at it, stopped at 3x it)."""
    name = worker.name
    swarm_id = str(swarm.id)
    cap = int(worker.max_tokens or 0)
    live.spent.setdefault(name, worker.budget_tokens or worker.tokens)
    live.raw.setdefault(name, worker.tokens)
    live.cost.setdefault(name, worker.cost)
    live.capped.setdefault(name, int(worker.capped or 0))

    def count(usage: dict) -> None:
        from cognitrix import usage as usage_mod

        provider, model = usage_mod.current_model()
        raw, weighted, dollars = budget_tokens(usage or {}, provider, model, getattr(live.lead, 'llm', None))
        live.raw[name] = live.raw.get(name, 0) + raw
        live.spent[name] = live.spent.get(name, 0) + weighted
        live.cost[name] = live.cost.get(name, 0.0) + dollars
        if not cap:
            return
        used = live.spent[name]
        state = live.capped.get(name, 0)
        if state < 1 and cap * WRAP_UP_AT <= used < cap * STOP_AT:
            # Marked only once the worker can read it (a turn may not be listening yet).
            if _tell_worker(swarm_id, name, WRAP_UP_NOTE.format(used=used, cap=cap)):
                live.capped[name] = 1
                _spawn(_save_cap(swarm_id, name, 1))
        elif used >= cap * STOP_AT:
            # Past the stop line (one big step can cross both lines at once),
            # also in a later turn (a revision, a follow-up): stopped every time.
            if state < 2:
                _spawn(_save_cap(swarm_id, name, 2))
            live.capped[name] = 2
            run = _run_of(live, name)
            task = live.tasks.get(name)
            from cognitrix.providers.harness import is_harness

            if is_harness(provider):
                # A coding agent CLI tells its usage only once its answer is
                # written: stopping it now saves nothing and loses that
                # answer, and a note now would only ask it for another one.
                # It gets no further turns.
                return
            if run is not None and getattr(run, 'running', False) and callable(getattr(run, 'stop', None)):
                asyncio.get_running_loop().call_soon(run.stop)
            elif task is not None and not task.done():
                # An inline worker (a task run) has no chat run: its task is
                # cancelled, and what it wrote so far is kept.
                asyncio.get_running_loop().call_soon(task.cancel)

    return count


def out_of_tokens(live: _Live | None, worker: SwarmWorker) -> bool:
    """The worker was stopped at its token cap: no more turns for it."""
    cap = int(worker.max_tokens or 0)
    if not cap:
        return False
    spent = live.spent.get(worker.name, worker.budget_tokens or worker.tokens) if live else (
        worker.budget_tokens or worker.tokens)
    state = live.capped.get(worker.name, int(worker.capped or 0)) if live else int(worker.capped or 0)
    return state >= 2 or spent >= cap * STOP_AT


def _time_note(live: _Live, swarm_id: str, name: str, limit: float) -> None:
    """Tell the worker to wrap up a while before its turn's time limit."""
    old = live.timers.pop(name, None)
    if old is not None:
        old.cancel()
    left = max(1, round(limit * (1 - TIME_WRAP_UP_AT) / 60))
    live.timers[name] = asyncio.get_running_loop().call_later(
        limit * TIME_WRAP_UP_AT, _tell_worker, swarm_id, name, TIME_NOTE.format(left=left))


def _set_worker_limits(scope: Any, rules: dict[str, Any]) -> None:
    """What this turn's worker may reach: its tools and apps, and (for any
    backup model) the providers the person allows."""
    from cognitrix.providers import backup
    from cognitrix.tools import mcp as mcp_tools

    tool_sets.worker_scope.set(scope)
    mcp_tools.allowed_apps.set(scope.apps if scope.names is not None else None)
    backup.worker_rules.set(rules or None)


def _run_chat_turn(live: _Live, swarm: SwarmRun, worker: SwarmWorker, agent: Any, session: Any, text: str,
                   *, device: str = '') -> None:
    from cognitrix.sessions import agent_chats
    from cognitrix.tools.utils import ToolExecutionContext, signed_in_host_process_mode

    swarm_id, name = str(swarm.id), worker.name
    ran, model, failure, noted = _launch(live, worker, agent)
    if noted is not None:
        _spawn(SwarmWorker.update_one({'id': worker.id}, {'model': noted}))
    if ran is None:
        live.runs[name] = _Failure(failure)
        _spawn(_worker_turn_ended(swarm_id, name, 'error', ''))
        return
    agent = ran
    scope = tool_sets.scope(worker.tools, kind=worker.kind, may_edit=worker.may_edit, temporary=worker.temporary,
                            held=list(getattr(agent, 'tools', None) or []))
    rules = dict(live.rules or {})
    count = _counter(live, swarm, worker)
    live.turn_start[name] = len(getattr(session, 'chat', None) or [])

    def setup() -> float:
        from cognitrix import usage
        from cognitrix.providers.base import turn_reasoning_effort

        usage.set_sink(count)
        # An editor without a copy of its own shares the folder: file by file turns.
        file_turns.current.set(_editor(swarm_id, worker, shares=not worker.worktree))
        # Set either way: this turn may have been started from another worker's context.
        _set_override(agent, model, worker.effort)
        turn_reasoning_effort.set(worker.effort or None)
        fetch_cache.current.set(str(swarm.folder or ''))
        _set_worker_limits(scope, rules)
        limit = _turn_limit(live)
        _time_note(live, swarm_id, name, limit)
        return limit

    async def done(status: str, reply: str) -> None:
        # Shielded: a stop that lands while its result is being saved (the
        # chat's turn task is still the one running this) must not cut that off.
        await asyncio.shield(_worker_turn_ended(swarm_id, name, status, reply))

    ctx = ToolExecutionContext(
        session_id=str(session.id), user_id=swarm.user_id, agent_id=str(agent.id),
        # A worker has the lead's access: it may change files and run commands
        # wherever the job runs (this computer, the sandbox or a paired PC).
        host_process_mode=signed_in_host_process_mode(),
        device=device or None,
    )
    run = agent_chats.run_in_background(
        swarm.user_id, agent, session, text, on_done=done, setup=setup, tool_context=ctx, swarm_id=swarm_id)
    live.runs[name] = run
    live.chats[name] = str(session.id)
    live.activity[name] = (0, time.monotonic())


async def _make_tree(swarm: SwarmRun, worker: SwarmWorker, folders: list[dict[str, Any]], bring: list[str],
                     *, access: str) -> dict[str, Any]:
    """A worktree of the primary folder's repository for ``worker``, with the
    branches it waited for merged in; {} when there is no repository."""
    from cognitrix.common.folders import FolderError, validate_folder

    if not folders:
        return {}
    target = next((f for f in folders if f.get('primary')), folders[0])
    repo = await asyncio.to_thread(worktrees.repo_root, str(target.get('path') or ''))
    if not repo:
        return {}
    # Next to the project first; inside it (ignored by git) when this server
    # only allows folders under the project.
    for inside in (False, True):
        made: dict[str, Any] = {}
        try:
            made = await asyncio.to_thread(worktrees.create, repo, str(swarm.id), worker.name, inside=inside,
                                           bring=bring)
            validate_folder(made['path'], access)
            return {**made, 'folder': str(target.get('path') or '')}
        except Exception as exc:
            if made:
                await asyncio.to_thread(worktrees.remove, made)
            if not isinstance(exc, FolderError):
                logger.info('No separate copy for worker %s: %s', worker.name, exc)
                return {}
    return {}


async def _worker_folders(swarm: SwarmRun, worker: SwarmWorker, by_name: dict[str, SwarmWorker] | None = None, *,
                          shares_folder: bool, on_server: bool = True
                          ) -> tuple[list[dict[str, Any]] | None, dict[str, Any], str]:
    """The worker chat's folders, a worktree when it gets one, and the line
    of its brief that says what it may change. Worktrees are only made when
    the worker works on this server's folders (not a paired PC or the
    sandbox, where a copy here would hold none of its changes)."""
    from cognitrix.common.folders import WRITE

    folders = [dict(f) for f in (swarm.folders or []) if isinstance(f, dict)]
    # Branches of the workers this one waited for that changed files.
    # All the work it waited for, also through a part in between that changed
    # nothing itself (a reviewer between a builder and the next builder).
    ancestors: list[str] = []
    todo = list(worker.depends_on)
    while todo:
        dep = todo.pop(0)
        if dep in ancestors or dep == worker.name or dep not in (by_name or {}):
            continue
        ancestors.append(dep)
        todo.extend(by_name[dep].depends_on)
    bring = [str(d.worktree.get('branch')) for d in (by_name[n] for n in ancestors)
             if (d.worktree or {}).get('changed') and not d.worktree.get('merged')
             and not d.worktree.get('dropped') and d.worktree.get('branch')]
    tree: dict[str, Any] = dict(worker.worktree or {})
    folders = [{**f, 'access': WRITE} for f in folders]
    if not worker.may_edit:
        # Not expected to change files (may_edit says who gets a copy of its
        # own, not who may write): it works in the shared folders, or in a
        # copy holding the unmerged work it waited for.
        if on_server and bring and not tree:
            tree = await _make_tree(swarm, worker, folders, bring, access=WRITE)
        if not tree:
            return folders or None, {}, ''
        out = [{**f, 'path': tree['path']} if str(f.get('path')) == tree.get('folder') else f for f in folders]
        return out, tree, (f'- The project at {tree["path"]} is a copy that holds the changes of '
                           f'{", ".join(worker.depends_on)} that are not merged yet. You may change files there.')
    writable = [f for f in folders if str(f.get('access')) == WRITE]
    if not writable:
        return folders or None, {}, ('- You may change files, but this chat has no folder it can write to '
                                     'apart from your scratch folder.')
    if (shares_folder or bring) and on_server and not tree:
        tree = await _make_tree(swarm, worker, writable, bring, access=WRITE)
    if tree:
        out = []
        for f in folders:
            if str(f.get('path')) == tree.get('folder'):
                out.append({**f, 'path': tree['path'], 'access': WRITE})
            else:
                out.append(f)
        note = (f'- You may change files. You work in your own copy of the project at {tree["path"]} '
                f'(git branch {tree["branch"]}), so other workers cannot clash with you. It starts from the '
                'last commit: changes that were not committed are not in it. Your changes are committed '
                'for you when you finish, and the lead merges them.')
        if tree.get('brought'):
            note += f' It already holds the changes of {", ".join(worker.depends_on)}, the work you waited for.'
        if tree.get('not_brought'):
            note += (' The changes of some work you waited for clash with each other and are not in it; '
                     'read them in that work\'s result.')
        return out, tree, note
    if shares_folder:
        return folders, {}, ('- You may change files in the working folders for this job. Other workers change files '
                             'in the same folders at the same time, each for its own part, so change only the files '
                             'your job needs and use the file tools (not the shell) to change them. A file you change is '
                             'yours until you finish; if another worker has one you need, you wait until they hand it '
                             'over. When you have finished with a file, call Done With Files so nobody waits on you.')
    return folders, {}, '- You may change files in the working folders for this job. Change only what the job needs.'


# ---------------------------------------------------------------------------
# A worker's turn ended
# ---------------------------------------------------------------------------

def summary_room(workers: int) -> int:
    """How long one worker's summary may be: shorter as the swarm grows, so
    the whole report stays near REPORT_SUMMARY_CHARS."""
    if workers <= 0:
        return SUMMARY_MAX_CHARS
    return max(SUMMARY_MIN_CHARS, min(SUMMARY_MAX_CHARS, REPORT_SUMMARY_CHARS // workers))


def split_summary(reply: str, limit: int = SUMMARY_MAX_CHARS) -> str:
    """The "Summary:" block a worker's reply starts with, else its opening."""
    text = reply.strip()
    match = re.search(r'(?im)^\s*(?:#+\s*)?\**summary\**\s*:?\**\s*', text)
    if match and match.start() < 400:
        rest = text[match.end():]
        block = re.split(r'\n\s*\n', rest.strip(), maxsplit=1)[0]
        heading_alone = '\n' in match.group(0).lstrip()
        if heading_alone and len(block) < 40 and len(rest.strip()) > len(block):
            block = rest.strip()
        text = block
    if len(text) > limit:
        cut = text[:limit]
        # End on a whole line where one is near.
        line_end = cut.rfind('\n')
        text = (cut[:line_end] if line_end > limit * 0.6 else cut).rstrip() + ' …'
    return text.strip()


def _strip_think(text: str) -> str:
    from cognitrix.teams.group_chat import _strip_think as strip

    return strip(text or '').strip()


async def _worker_turn_ended(swarm_id: str, name: str, status: str, reply: str) -> None:
    live = _LIVE.get(swarm_id)
    if live is None:
        return
    live.finishing.add(name)
    try:
        await _turn_ended(live, swarm_id, name, status, reply)
    except Exception as exc:
        # Whatever went wrong here, the worker never stays "running" with
        # nothing running it: it ends, and the swarm goes on.
        logger.exception('Could not wrap up the turn of swarm worker %s', name)
        try:
            worker = await SwarmWorker.find_one({'swarm_id': swarm_id, 'name': name})
            if worker is not None and (worker.status not in ENDED or worker.branch_state == 'pending'):
                if worker.status in ENDED:
                    await SwarmWorker.update_one({'id': worker.id}, {'branch_state': 'failed'})
                else:
                    await _end_worker(worker, 'failed', error=f'Its turn could not be wrapped up: {exc}'[:1000],
                                      stalled=False)
            live.finishing.discard(name)
            await _advance(swarm_id)
        except Exception:
            logger.exception('Could not end swarm worker %s', name)
    finally:
        live.finishing.discard(name)
        live.stop_requested.discard(name)


async def _may_go_on(live: _Live, swarm: SwarmRun, name: str) -> bool:
    """May this worker get another turn now (a retry, a fallback, a revision)?
    Not once it or its swarm was stopped, also while its result was saved."""
    if name in live.stop_requested:
        return False
    fresh = await SwarmRun.get(str(swarm.id))
    if fresh is not None:
        swarm.status = fresh.status
    return swarm.status == 'running'


async def _turn_ended(live: _Live, swarm_id: str, name: str, status: str, reply: str) -> None:  # noqa: C901
    timer = live.timers.pop(name, None)
    if timer is not None:
        timer.cancel()
    run = live.runs.pop(name, None)
    live.tasks.pop(name, None)
    live.activity.pop(name, None)
    # Its files are free: a teammate waiting for one goes on now.
    await file_turns.finished(f'swarm:{swarm_id}', name)
    swarm = await SwarmRun.get(swarm_id)
    worker = await SwarmWorker.find_one({'swarm_id': swarm_id, 'name': name})
    if swarm is None or worker is None:
        return
    tokens = live.raw.get(name, worker.tokens)
    spent = {'tokens': tokens, 'budget_tokens': live.spent.get(name, worker.budget_tokens),
             'cost': round(live.cost.get(name, worker.cost), 6),
             'capped': max(int(worker.capped or 0), live.capped.get(name, 0))}
    reply = _strip_think(reply)
    error = ''
    cut_short = ''
    capped = live.capped.get(name, 0) >= 2
    start = live.turn_start.pop(name, None)
    worked = live.worked.pop(name, None)
    timed_out = status == 'error' and _run_error(run) == 'timed out'
    if (capped and status == 'stopped') or timed_out:
        # Cut off by its token cap or time limit, not by anyone. An answer it
        # had already written (a coding agent CLI waiting on a background
        # command, a reply cut off at its end) is its result; otherwise its
        # result is written up from the work this turn did (never from an
        # earlier turn's), and marked as partial.
        why = (f'its token cap of {int(worker.max_tokens):,} tokens' if not timed_out
               else f'its time limit of {max(1, round(_turn_limit(live) / 60))} minutes')
        messages = worked if worked is not None else await _turn_messages(worker, start)
        partial = reply or _run_answer(run) or _last_answer(messages)
        if _is_result(partial):
            reply = partial
            if capped and not timed_out:
                reply = f'{reply}\n\n(Stopped at {why} after writing this.)'
        else:
            written = await _salvage(swarm, worker, messages, partial, why)
            reply = written or partial
            if reply:
                cut_short = why
                reply = f'{reply}\n\n(Cut short at {why}: written up from the work it had done.)'
        status = 'complete' if reply else 'error'
        error = '' if reply else f'Cut off at {why} before it had done any work it could report.'
        if cut_short:
            await _note(swarm, f'{name} reached {cut_short}; its result was written up from the work it had '
                               'done and is partial.')
    elif status == 'stopped':
        # Stopped by the lead or the person. A coding agent CLI's turn stays
        # open after its answer while a background command it started runs:
        # an answer this turn already wrote is its result. Anything less is
        # kept as what it had written when stopped, apart from any result an
        # earlier turn gave.
        partial = reply or _run_answer(run) or _last_answer(
            worked if worked is not None else await _turn_messages(worker, start))
        if _is_result(partial):
            status, reply = 'complete', partial
        else:
            changes: dict[str, Any] = {'stopped_partial': ''}
            if partial:
                path = await asyncio.to_thread(_save_result, swarm, worker, partial, 'partial.md')
                changes['stopped_partial'] = split_summary(partial, summary_room(len(await workers_of(swarm_id))))
                if not worker.result_path and path:
                    changes['result_path'] = path
            await SwarmWorker.update_one({'id': worker.id}, changes)
    elif status == 'error':
        error = _run_error(run)
        if not error:
            messages = worked if worked is not None else await _turn_messages(worker, start)
            error = _turn_error_from_messages(messages) or 'The worker failed before it replied.'
    elif status == 'complete' and not reply:
        messages = worked if worked is not None else await _turn_messages(worker, start)
        reason = _run_error(run) or _turn_error_from_messages(messages)
        if not reason:
            tool_name, tool_err = _last_failed_tool(messages)
            if tool_name:
                reason = (f'The worker ended without a reply after {tool_name} failed: {tool_err}'
                          if tool_err else f'The worker ended without a reply after {tool_name} failed.')
        if not reason and (worker.model or {}).get('fallback'):
            reason = f'The worker ended without a reply (after fallback: {worker.model["fallback"]}).'
        status, error = 'error', reason or 'The worker ended without a reply.'

    if status == 'error' and _RATE_LIMIT.search(error) and worker.attempts <= RATE_LIMIT_RETRIES \
            and not live.inline and await _may_go_on(live, swarm, name):
        delay = RATE_LIMIT_DELAYS[min(worker.attempts - 1, len(RATE_LIMIT_DELAYS) - 1)]
        await SwarmWorker.update_one({'id': worker.id}, {**spent, 'error': error[:1000]})
        _spawn(_retry_later(swarm_id, name, delay))
        return

    if status == 'error' and not capped and _override(worker) and not live.raw.get(name) \
            and getattr(run, 'error_kind', '') not in _NON_MODEL_ERROR_KINDS \
            and await _may_go_on(live, swarm, name) and await _own_model_allowed(swarm, worker):
        # The model picked for it failed before it did anything (retired, no
        # credit, a key taken away): once more on its agent's own model.
        picked = _override(worker)
        why = f'{picked["provider"]}/{picked["model"]} failed ({error[:160]})'
        worker.model = {'fallback': why}
        await SwarmWorker.update_one({'id': worker.id}, {**spent, 'model': worker.model, 'error': ''})
        if live.inline and live.texts.get(name):
            # A task run's worker has no chat: its turn runs again from the same brief.
            task = asyncio.get_running_loop().create_task(_run_inline(live, swarm, worker, live.texts[name]))
            live.tasks[name] = task
            _BACKGROUND.add(task)
            task.add_done_callback(_BACKGROUND.discard)
            return
        if not live.inline and await _continue_chat(
                live, swarm, worker, 'Your model failed before you started. Do the job above now '
                                     'and finish with your complete result.'):
            return

    if status == 'complete' and swarm.review and await _may_go_on(live, swarm, name):
        rounds = int((worker.review or {}).get('rounds') or 0)
        await SwarmWorker.update_one({'id': worker.id}, {'status': 'reviewing', 'stalled': False, **spent})
        worker.stalled = False
        verdict, notes = await _review(swarm, worker, reply)
        review = {'verdict': verdict, 'notes': notes[:2000], 'rounds': rounds + 1}
        await SwarmWorker.update_one({'id': worker.id}, {'review': review})
        worker.review = review
        if verdict == 'revise' and rounds == 0 and not live.inline and not out_of_tokens(live, worker) \
                and await _may_go_on(live, swarm, name) and await _send_back(live, swarm, worker, notes):
            return

    if status == 'complete':
        path = await asyncio.to_thread(_save_result, swarm, worker, reply)
        tree = dict(worker.worktree or {})
        needs_branch = bool(tree) and not tree.get('merged') and not tree.get('removed')
        changes = {
            'status': 'done', 'summary': split_summary(reply, summary_room(len(await workers_of(swarm_id)))),
            'result_path': path, 'error': '', 'cut_short': cut_short, 'stopped_partial': '',
            'branch_state': 'pending' if needs_branch else '',
            **spent, 'finished_at': now_iso(), 'stalled': False,
        }
        # Its result is kept first: committing its copy below may be slow.
        # Until that is done it counts as still working (see _held).
        await SwarmWorker.update_one({'id': worker.id}, changes)
        if needs_branch:
            await _finish_branch(live, swarm, worker, tree)
    else:
        await SwarmWorker.update_one({'id': worker.id}, {
            'status': 'stopped' if status == 'stopped' else 'failed',
            'error': '' if status == 'stopped' else error[:1000],
            **spent, 'finished_at': now_iso(), 'stalled': False,
        })
    changes = {'tokens': sum(w.tokens for w in await workers_of(swarm_id))}
    fresh_swarm = await SwarmRun.get(swarm_id) or swarm
    if fresh_swarm.status == 'running':
        changes['reported'] = [n for n in (fresh_swarm.reported or []) if n != name]
    await SwarmRun.update_one({'id': swarm.id}, changes)
    live.finishing.discard(name)
    await _advance(swarm_id)
    # The slot this worker held may be what the person's other swarms wait for.
    for other_id, other in list(_LIVE.items()):
        if other_id != swarm_id and other.user_key == live.user_key:
            _spawn(_advance(other_id))


def _commit_copy(tree: dict[str, Any], message: str) -> dict[str, Any]:
    tree = worktrees.commit(tree, message)
    if not tree.get('changed'):
        # It changed nothing: its copy and branch go now.
        tree = worktrees.tidy(tree)
    return tree


async def _finish_branch(live: _Live, swarm: SwarmRun, worker: SwarmWorker, tree: dict[str, Any]) -> None:
    """Commit what a finished worker changed in its own copy, so its branch is
    ready for the workers that wait for it and for the lead to merge.

    It holds the swarm's copy lock until git has really finished (merging,
    tidying and a new turn on the copy wait for it). Past
    COMMIT_WAIT_SECONDS its branch counts as failed (workers that need it do
    not start on the old code); a commit that still lands later is recorded.
    """
    swarm_id, name = str(swarm.id), worker.name
    message = f'Swarm worker {name}: {swarm.title}'
    async with _tidy_lock(swarm_id):
        live.committing.add(name)
        try:
            job = asyncio.ensure_future(asyncio.to_thread(_commit_copy, tree, message))
            done, _ = await asyncio.wait({job}, timeout=COMMIT_WAIT_SECONDS)
            late = not done
            if late:
                await SwarmWorker.update_one({'id': worker.id}, {'branch_state': 'failed'})
                await _note(swarm, f'Saving what {name} changed in its copy ({tree.get("path")}) is taking too long; '
                                   'workers that need its changes were not started on the old code.')
                _spawn(_advance(swarm_id))
            try:
                result = await asyncio.shield(job)
            except Exception as exc:
                logger.warning('Could not commit worker %s changes: %s', name, exc or type(exc).__name__)
                await SwarmWorker.update_one({'id': worker.id}, {'branch_state': 'failed'})
                await _note(swarm, f'Could not commit what {name} changed in its copy '
                                   f'({tree.get("path")}); its changes are still there.')
                return
            current = await SwarmWorker.get(str(worker.id))
            stored = dict((current.worktree if current is not None else None) or {})
            if stored != tree:
                # Something newer was written meanwhile (merged, discarded,
                # reopened): never written over by this older state.
                await SwarmWorker.update_one({'id': worker.id}, {'branch_state': ''})
                return
            await SwarmWorker.update_one({'id': worker.id}, {'worktree': result, 'branch_state': ''})
            if late:
                await _note(swarm, f'{name}\'s changes were saved to its branch after all; merge them with Swarm '
                                   f'(action "merge", worker "{name}").')
        finally:
            live.committing.discard(name)


async def _reconcile_branch(live: _Live, swarm: SwarmRun, worker: SwarmWorker) -> None:
    live.finishing.add(worker.name)
    try:
        await _finish_branch(live, swarm, worker, dict(worker.worktree or {}))
    except Exception:
        logger.exception('Could not save the changes of swarm worker %s after a restart', worker.name)
        await SwarmWorker.update_one({'id': worker.id}, {'branch_state': 'failed'})
    finally:
        live.finishing.discard(worker.name)
    await _advance(str(swarm.id))


def _is_result(text: str) -> bool:
    """Does this read as a worker's result (it begins with "Summary:" as
    asked, or is long enough to be one), not a line before its next step?"""
    text = (text or '').strip()
    return bool(text) and ('summary:' in text[:300].lower() or len(text) >= 1500)


SALVAGE_CHARS = 40000
NOTHING_DONE = 'NOTHING DONE'


def _flat(content: Any) -> str:
    if isinstance(content, list):
        content = ' '.join(str(p.get('text') or p.get('content') or '') for p in content if isinstance(p, dict))
    return _strip_think(str(content or '')).strip()


def _transcript(messages: list[dict[str, Any]], limit: int = SALVAGE_CHARS) -> str:
    """What the worker itself did this turn (its words, the tools it called and
    what they returned) as plain text, newest kept. The job it was given and
    other messages to it are left out: they are not work. '' when it did none."""
    parts: list[str] = []
    for m in messages:
        role = str(m.get('role') or '').lower()
        if role not in ('assistant', 'tool', 'function'):
            continue
        text = _flat(m.get('content'))
        calls = [str((c.get('function') or {}).get('name') or c.get('name') or '')
                 for c in (m.get('tool_calls') or []) if isinstance(c, dict)]
        if calls:
            text = (text + '\n' if text else '') + 'Called: ' + ', '.join(c for c in calls if c)
        if text:
            parts.append(f'[{"assistant" if role == "assistant" else "tool result"}] {text[:6000]}')
    return '\n\n'.join(parts)[-limit:]


def _last_answer(messages: list[dict[str, Any]] | None) -> str:
    """The worker's newest words in this turn's messages ('' when none)."""
    for m in reversed(messages or []):
        if str(m.get('role') or '').lower() == 'assistant':
            text = _flat(m.get('content'))
            if text:
                return text
    return ''


async def _turn_messages(worker: SwarmWorker, since: int | None) -> list[dict[str, Any]]:
    """This turn's messages from the worker's saved chat (none when it is not
    known where the turn began: an earlier turn's work is never taken for it)."""
    if not worker.chat_id or since is None:
        return []
    try:
        from cognitrix.sessions.base import Session

        session = await Session.get(worker.chat_id)
        chat = list(getattr(session, 'chat', None) or []) if session is not None else []
        return chat[since:]
    except Exception:
        logger.debug('Could not read the chat of worker %s', worker.name, exc_info=True)
        return []


@contextlib.contextmanager
def _outside_worker(rules: dict[str, Any] | None = None):
    """A helper model call made while a worker's turn ends (writing its result
    up, reviewing it): on the helper's own model, never the model or effort
    picked for the worker, and not counted against the worker's token cap.

    Explicitly sets and resets ``backup.worker_rules`` so helper calls obey
    the swarm's own provider rules (or none when omitted) and never inherit
    a stale worker context."""
    from cognitrix import usage
    from cognitrix.providers import backup
    from cognitrix.providers.base import turn_llm_override, turn_reasoning_effort

    tokens = (
        usage.set_sink(None),
        turn_llm_override.set(None),
        turn_reasoning_effort.set(None),
        backup.worker_rules.set(rules or None),
    )
    try:
        yield
    finally:
        backup.worker_rules.reset(tokens[3])
        turn_reasoning_effort.reset(tokens[2])
        turn_llm_override.reset(tokens[1])
        usage.reset_sink(tokens[0])


async def _helper_settings_and_rules(swarm: SwarmRun) -> tuple[SwarmSettings | None, dict[str, Any]]:
    """Current swarm settings and provider rules for helper calls (review, judge,
    salvage, digest), refreshing ``live.rules`` when the swarm is active."""
    live = _LIVE.get(str(swarm.id))
    try:
        settings = await get_settings(swarm.user_id)
        rules = provider_rules(settings)
        if live is not None:
            live.rules = rules
        return settings, rules
    except Exception:
        logger.debug('Could not read the swarm settings of %s', getattr(swarm, 'user_id', ''), exc_info=True)
        return None, dict(live.rules or {}) if live is not None else {}


async def _salvage(swarm: SwarmRun, worker: SwarmWorker, messages: list[dict[str, Any]], partial: str,
                   why: str) -> str:
    """A worker cut off by its token cap or time limit before it wrote its
    result: one plain model call writes that result from the work this turn
    did. '' when it did no work, did nothing worth reporting, or there is no
    model for it (or that call failed)."""
    work = _transcript(messages)
    if partial and partial not in work[-len(partial) - 10:]:
        work = f'{work}\n\n[assistant, cut off] {partial}'.strip()
    if not work.strip():
        return ''
    prompt = (f'A worker was given this job:\n\n{worker.brief[:4000]}\n\n'
              f'It was cut off at {why} before it wrote its result. This is the end of its work '
              f'(its own messages, the tools it called and what they returned):\n\n{work}\n\n'
              'Write its result for the lead from this work only. Begin with "Summary:", give what it found or '
              'changed (with file names, numbers and sources it had), and end with a short "Not done:" list of '
              'what it had not finished or checked. Do not make anything up. If it had not done any of the job '
              f'yet, reply with exactly {NOTHING_DONE}.')
    try:
        _settings, rules = await _helper_settings_and_rules(swarm)
        with _outside_worker(rules):
            llm = await _judge_llm(swarm)
            if llm is None:
                return ''
            text = await _with_owner(swarm, lambda: _ask(
                llm, 'You write up the work of an agent that was cut off, faithfully and briefly.', prompt))
    except Exception:
        logger.exception('Could not write up the result of worker %s', worker.name)
        return ''
    text = (text or '').strip()
    return '' if not text or text.upper().startswith(NOTHING_DONE) else text


async def _own_model_allowed(swarm: SwarmRun, worker: SwarmWorker) -> bool:
    """May this worker fall back to its agent's own model under the person's provider rules?"""
    try:
        rules = provider_rules(await get_settings(swarm.user_id))
        if not rules.get('blocked') and not rules.get('only'):
            return True
        live = _LIVE.get(str(swarm.id))
        agent = live.lead if live is not None and worker.agent_id == str(getattr(live.lead, 'id', '')) else None
        if agent is None:
            from cognitrix.agents.access import find_visible_agent

            agent = await find_visible_agent(swarm.user_id, agent_id=worker.agent_id)
        return agent is not None and catalog.allowed(_own_provider(agent), rules)
    except Exception:
        logger.debug('Could not check the provider rules for worker %s', worker.name, exc_info=True)
        return False


def _run_answer(run: Any) -> str:
    """What a stopped run had written of its answer: the text after its last
    tool call (or all of its text when it called none)."""
    events = list(getattr(run, 'events', None) or [])
    parts: list[str] = []
    for event in events:
        if event.get('type') == 'tool':
            parts = []
        elif event.get('type') == 'generate' and isinstance(event.get('content'), str):
            parts.append(event['content'])
    return _strip_think(''.join(parts)).strip()


def _run_error(run: Any) -> str:
    events = getattr(run, 'events', None) or []
    for event in reversed(events):
        if event.get('type') == 'error' and event.get('content'):
            return str(event['content'])[:1000]
    return ''


def _turn_error_from_messages(messages: list[dict[str, Any]] | None) -> str:
    """Real error text from a saved ``turn_error=True`` assistant message, or ''."""
    prefix = '[No answer: this request failed.'
    for entry in reversed(messages or []):
        if not isinstance(entry, dict):
            continue
        if str(entry.get('role') or '').lower() == 'assistant' and entry.get('turn_error'):
            text = _flat(entry.get('content'))
            if text.startswith(prefix):
                text = text[len(prefix):].strip()
                if text.endswith(']'):
                    text = text[:-1].strip()
            if text:
                return text[:1000]
    return ''


def _last_failed_tool(messages: list[dict[str, Any]] | None) -> tuple[str, str]:
    """(tool name, error detail) for the newest failed tool call in ``messages``, or ('', '')."""
    names: dict[str, str] = {}
    for entry in messages or []:
        if not isinstance(entry, dict):
            continue
        for call in entry.get('tool_calls') or []:
            if not isinstance(call, dict):
                continue
            cid = str(call.get('tool_call_id') or call.get('id') or '')
            tool_name = str((call.get('function') or {}).get('name') or call.get('name') or '')
            if cid and tool_name:
                names[cid] = tool_name
    for entry in reversed(messages or []):
        if not isinstance(entry, dict) or str(entry.get('role') or '').lower() != 'tool':
            continue
        outcome = entry.get('outcome')
        if not isinstance(outcome, dict) or outcome.get('status') != 'error':
            continue
        cid = str(entry.get('tool_call_id') or '')
        tool_name = names.get(cid) or 'a tool'
        detail = str(outcome.get('text') or entry.get('content') or '').strip()
        return tool_name, detail[:400]
    return '', ''


async def _retry_later(swarm_id: str, name: str, delay: float) -> None:
    await asyncio.sleep(delay)
    live = _LIVE.get(swarm_id)
    swarm = await SwarmRun.get(swarm_id)
    worker = await SwarmWorker.find_one({'swarm_id': swarm_id, 'name': name})
    if live is None or swarm is None or worker is None or swarm.status != 'running' or worker.status != 'running':
        if worker is not None and worker.status == 'running':
            await _end_worker(worker, 'failed', error=worker.error or 'The swarm ended before it could retry.')
            await _advance(swarm_id)
        return
    await SwarmWorker.update_one({'id': worker.id}, {'attempts': worker.attempts + 1})
    worker.attempts += 1
    if not await _continue_chat(live, swarm, worker,
                                'The model was busy and your last attempt was cut off. Carry on with the job above '
                                'and finish with your complete result.'):
        await _end_worker(worker, 'failed', error=worker.error or 'Could not retry.')
        await _advance(swarm_id)


async def _continue_chat(live: _Live, swarm: SwarmRun, worker: SwarmWorker, text: str) -> bool:  # noqa: C901
    """Another turn in the worker's own chat. None for a worker stopped at its token cap."""
    from cognitrix.agents.access import find_visible_agent
    from cognitrix.sessions.base import Session

    if out_of_tokens(live, worker) or worker.name in live.stop_requested or worker.name in live.committing:
        return False
    await _refresh_rules(live, swarm)

    agent = await find_visible_agent(swarm.user_id, agent_id=worker.agent_id)
    session = await Session.get(worker.chat_id) if worker.chat_id else None
    if agent is None or session is None:
        return False
    # Workers created before the swarm stored its caller may already have a chat.
    limit = await _caller_limit(swarm)
    if limit and not session.caller_limit:
        await Session.update_one({'id': str(session.id)}, {'caller_limit': limit})
        session.caller_limit = limit
    async with _tidy_lock(str(swarm.id)):
        fresh = await SwarmWorker.get(str(worker.id))
        if fresh is not None and fresh.branch_state == 'pending':
            return False  # its last changes are still being saved
        tree = dict((fresh or worker).worktree or {})
        if tree.get('removed'):
            # Its copy was tidied away (or merged, discarded, expired): bring
            # one back, from its branch or afresh from the project.
            try:
                tree = await asyncio.to_thread(worktrees.reopen, tree)
            except Exception as exc:
                logger.info('Could not reopen the copy of worker %s: %s', worker.name, exc)
                return False
            await SwarmWorker.update_one({'id': worker.id}, {'worktree': tree})
        worker.worktree = tree
    _run_chat_turn(live, swarm, worker, agent, session, text)
    return True


async def _send_back(live: _Live, swarm: SwarmRun, worker: SwarmWorker, notes: str) -> bool:
    await SwarmWorker.update_one({'id': worker.id}, {'status': 'running'})
    worker.status = 'running'
    return await _continue_chat(
        live, swarm, worker,
        'A reviewer checked your result and asks for changes before it goes to the lead:\n\n'
        f'{notes}\n\nFix these and reply with the complete corrected result (begin with "Summary:").')


def _safe_name(name: str) -> str:
    return re.sub(r'[^A-Za-z0-9_.-]', '_', name)[:60] or 'worker'


def worker_folder(swarm: SwarmRun, worker: SwarmWorker) -> Path:
    return Path(swarm.folder or (swarms_root() / str(swarm.id))) / _safe_name(worker.name)


def _save_result(swarm: SwarmRun, worker: SwarmWorker, reply: str, filename: str = 'result.md') -> str:
    """Write the worker's reply to its folder and keep its scratch files with it."""
    folder = worker_folder(swarm, worker)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / filename
        path.write_text(reply, encoding='utf-8')
    except OSError:
        logger.exception('Could not save the result of worker %s', worker.name)
        return ''
    if worker.chat_id and not swarm.sandbox:
        try:
            from cognitrix.common.folders import scratch_path

            scratch = scratch_path(f'chat-{worker.chat_id}')
            if scratch.is_dir():
                total = 0
                files = sorted(p for p in scratch.rglob('*') if p.is_file())[:MAX_COPIED_FILES]
                for item in files:
                    size = item.stat().st_size
                    if total + size > MAX_COPIED_BYTES:
                        break
                    total += size
                    target = folder / 'files' / item.relative_to(scratch)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, target)
        except OSError:
            logger.debug('Could not copy scratch files for worker %s', worker.name, exc_info=True)
    return str(path)


# ---------------------------------------------------------------------------
# Inline workers (inside a task run)
# ---------------------------------------------------------------------------

async def _run_inline(live: _Live, swarm: SwarmRun, worker: SwarmWorker, text: str) -> None:
    from cognitrix import usage
    from cognitrix.sessions.base import Session
    from cognitrix.tools.swarm import SWARM_TOOL_CATEGORIES
    from cognitrix.tools.utils import current_execution_context

    name = worker.name
    status, chunks = 'complete', []
    session = None
    count = _counter(live, swarm, worker)
    live.texts[name] = text  # for a second try on its agent's own model (see _worker_turn_ended)

    from cognitrix.sessions.runs import NON_ANSWER_STREAM_TYPES

    async def capture(payload=None, *args, **kwargs) -> None:
        if (
            isinstance(payload, dict)
            and payload.get('type') not in NON_ANSWER_STREAM_TYPES
            and payload.get('content')
        ):
            chunks.append(str(payload['content']))

    try:
        lead = live.lead
        if swarm.caller_limit:
            from cognitrix.safety.approval_gate import web_turn_ctx

            # Inline workers have their own task context and no saved chat to restore.
            web_turn_ctx.set({**(web_turn_ctx.get() or {}), 'caller_limit': swarm.caller_limit})
        tools = [t for t in (getattr(lead, 'tools', None) or [])
                 if str(getattr(t, 'category', '')).lower() not in SWARM_TOOL_CATEGORIES]
        update: dict[str, Any] = {'tools': tools}
        if (worker.role or worker.persona) and not worker.temporary:
            extra = '\n\n## Your role in this job\n' + ' '.join(x for x in (worker.role, worker.persona) if x)
            update['system_prompt'] = (getattr(lead, 'system_prompt', '') or '') + extra
        await _refresh_rules(live, swarm)
        ran, model, failure, noted = _launch(live, worker, lead.model_copy(update=update))
        if noted is not None:
            await SwarmWorker.update_one({'id': worker.id}, {'model': noted})
        if ran is None:
            raise SwarmError('cannot_run', failure)
        agent = ran
        scope = tool_sets.scope(worker.tools, kind=worker.kind, may_edit=worker.may_edit,
                                temporary=worker.temporary, held=list(getattr(agent, 'tools', None) or []))
        ctx = live.ctx or current_execution_context()
        usage.set_sink(count)  # this task has its own copy of the context
        file_turns.current.set(_editor(str(swarm.id), worker, shares=True))
        from cognitrix.providers.base import turn_reasoning_effort
        from cognitrix.sessions import runs as chat_runs

        # Set either way: this task may have been started from another worker's context.
        _set_override(agent, model, worker.effort)
        turn_reasoning_effort.set(worker.effort or None)
        fetch_cache.current.set(str(swarm.folder or ''))
        _set_worker_limits(scope, live.rules)
        # Marked as a worker like a chat worker is: no saved memories, cards or
        # awareness in its prompt, and the swarm's own tool rules.
        session = Session(agent_id=str(getattr(lead, 'id', '') or ''), user_id=swarm.user_id or None,
                          task_id=getattr(ctx, 'task_id', None) or None,
                          started_by={'via': 'swarm', 'swarm_id': str(swarm.id), 'worker': name,
                                      'role': worker.role, 'keep_tools': tool_sets.named_personal(worker.tools)})
        # Its own inbox, so the wrap-up note near its token cap reaches it between steps.
        inbox = chat_runs.ChatRun(user_key=str(swarm.user_id or ''), agent_id=str(getattr(lead, 'id', '') or ''),
                                  session_id=str(session.id), swarm_id=str(swarm.id), steerable=True)
        live.inboxes[name] = inbox
        chat_runs.current_run.set(inbox)
        limit = _turn_limit(live)
        _time_note(live, str(swarm.id), name, limit)
        await asyncio.wait_for(
            session(text, agent, 'task', True, capture, {}, save_history=False, tool_context=ctx,
                    record_history=True, persist_history=False, compact_history=False),
            timeout=limit,
        )
        failed = getattr(session, 'last_turn_error', None)
        if failed:
            status = 'error'
            live.worked[name], chunks = _inline_turn(session, chunks), []
            live.runs[name] = _Failure(str(failed))
        elif not ''.join(chunks).strip():
            live.worked[name] = _inline_turn(session, chunks)
    except asyncio.CancelledError:
        status = 'stopped'
        live.worked[name], chunks = _inline_turn(session, chunks), []
    except TimeoutError:
        # What it did is kept for writing its result up (see _turn_ended).
        status = 'error'
        live.worked[name], chunks = _inline_turn(session, chunks), []
        live.runs[name] = _Failure('timed out', error_kind='timeout')
    except Exception as exc:
        logger.exception('Inline swarm worker %s failed', name)
        from cognitrix.devices.calls import CallError

        status = 'error'
        if session is not None:
            live.worked[name] = _inline_turn(session, chunks)
        chunks = []
        live.runs[name] = _Failure(str(exc), error_kind='device_call' if isinstance(exc, CallError) else '')
    inbox = live.inboxes.pop(name, None)
    if inbox is not None:
        inbox.finish({'type': 'turn_stopped' if status == 'stopped' else 'turn_complete', 'content': ''})
    await asyncio.shield(_worker_turn_ended(str(swarm.id), name, status, ''.join(chunks)))


def _inline_turn(session: Any, chunks: list[str]) -> list[dict[str, Any]]:
    """An inline worker's turn as messages (it has no saved chat): its
    in-memory history with tool results, or what it streamed when that has
    none of its words."""
    messages = [dict(m) for m in (getattr(session, 'chat', None) or []) if isinstance(m, dict)]
    if not any(str(m.get('role') or '').lower() == 'assistant' and _flat(m.get('content')) for m in messages):
        streamed = ''.join(chunks).strip()
        if streamed:
            messages.append({'role': 'assistant', 'content': streamed[-8000:]})
    return messages


INLINE_RESERVE_SECONDS = 240.0
"""Kept back from a task step's wait: for writing a cut-off worker's result up and reporting it."""


def _turn_limit(live: _Live) -> float:
    """How long a worker turn may take: the worker time limit, and inside a
    task run no longer than the step still waits (less time to hand back)."""
    limit = worker_timeout()
    if live.deadline:
        limit = min(limit, max(60.0, live.deadline - time.monotonic() - INLINE_RESERVE_SECONDS))
    return limit


@dataclass
class _Failure:
    """Stands in for a chat run so an inline failure keeps its message."""
    message: str
    error_kind: str = ''

    @property
    def events(self) -> list[dict[str, Any]]:
        return [{'type': 'error', 'content': self.message}]


# ---------------------------------------------------------------------------
# Quality gate and best-of-N
# ---------------------------------------------------------------------------

async def _ask(llm: Any, system: str, prompt: str, failed: list[str] | None = None) -> str:
    """One plain model call, no tools, no chat. '' when it failed (why goes in ``failed``)."""
    from cognitrix.providers import harness, side

    target = llm
    provider = str(getattr(llm, 'provider', '') or '').strip().lower()
    if (
        not getattr(llm, 'is_headless_harness', False)
        and harness.is_harness(provider)
        and harness.turn.get() is None
    ):
        key = harness.harness_key(provider)
        if key in harness.HEADLESS_HARNESSES:
            model = side.harness_model_for_tier(
                key, tier='flagship', source_model=str(getattr(llm, 'model', '') or ''),
            )
            target = side.HeadlessHarnessLLM(
                provider=key,
                model=model,
                tier='flagship',
                strict_tool_free=(key in harness.STRICT_TOOL_FREE_HARNESSES),
                timeout=180.0,
            )
    messages = [
        {'role': 'system', 'type': 'text', 'content': system},
        {'role': 'User', 'type': 'text', 'content': prompt},
    ]
    try:
        response = await asyncio.wait_for(target(messages, stream=False), timeout=180)
    except Exception as exc:
        logger.exception('Swarm helper model call failed')
        if failed is not None:
            failed.append(str(exc)[:300] or type(exc).__name__)
        return ''
    if response is None or getattr(response, 'error', None):
        if failed is not None:
            failed.append(str(getattr(response, 'error', None) or 'no answer')[:300])
        return ''
    return _strip_think(getattr(response, 'llm_response', '') or '')


async def _reviewer_source_llms(swarm: SwarmRun) -> tuple[Any, Any]:
    """``(primary_llm, lead_fallback_llm)`` for review: the configured
    Reviewer agent's LLM (with the lead's LLM as a fallback), else the lead's."""
    live = _LIVE.get(str(swarm.id))
    lead = (live.lead if live is not None else None) or await _lead_agent(swarm)
    lead_llm = getattr(lead, 'llm', None)
    if live is not None and live.inline:
        return lead_llm, None
    from cognitrix.agents.access import find_visible_agent

    reviewer = await find_visible_agent(swarm.user_id, name='Reviewer')
    if reviewer is not None and getattr(reviewer, 'llm', None) is not None:
        return reviewer.llm, lead_llm
    return lead_llm, None


async def _reviewer_source_llm(swarm: SwarmRun) -> Any:
    """The configured Reviewer agent's LLM, else the lead's own."""
    primary, _fallback = await _reviewer_source_llms(swarm)
    return primary


def _parse_review_preference(named: str, raw_llm: Any, rules: dict[str, Any]) -> tuple[str, str] | None:
    """Parse ``swarm_settings.worker_models['review']`` into ``(provider, model)`` or None."""
    text = str(named or '').strip()
    if not text or text.lower() in ('auto', 'same', 'default', 'inherit'):
        return None
    from cognitrix.providers import backup
    from cognitrix.providers.base import CHAT_MODEL_PROVIDERS
    from cognitrix.providers.harness import harness_key

    lower = text.lower()
    if lower in CHAT_MODEL_PROVIDERS:
        return lower, ''
    bare_cli = harness_key(lower)
    if bare_cli:
        return bare_cli, ''
    head, sep, _tail = text.partition(':')
    if sep and '/' not in head:
        prov, mod = backup.parse_choice(text)
        if prov and (prov in CHAT_MODEL_PROVIDERS or harness_key(prov)):
            return harness_key(prov) or prov, mod
    try:
        choices = catalog.menu(raw_llm, rules=rules)
        parsed = parse_model(text, raw_llm, choices)
    except ValueError:
        p, s, m = text.partition('/')
        if s and (p.strip().lower() in CHAT_MODEL_PROVIDERS or harness_key(p)):
            return (harness_key(p) or p.strip().lower()), m.strip()
        return None
    prov = str(parsed.get('provider') or '').strip().lower()
    mod = str(parsed.get('model') or '').strip()
    return (prov, mod) if prov else None


def _resolve_review_models(
    raw_llm: Any,
    rules: dict[str, Any],
    preferred: tuple[str, str] | None,
    *,
    fallback_llm: Any = None,
) -> tuple[list[Any], str, Any, str]:
    """Return ``(api_candidates, api_why, cli_target, cli_why)`` for review.

    Supports all 5 headless CLIs at flagship tier via ``side.background_cli_target``,
    preferring strict tool-free harnesses (``claude-code`` / ``opencode``) before
    falling back to isolated headless mode on ``codex`` / ``copilot-cli`` /
    ``antigravity-cli``.
    """
    from cognitrix.providers import side

    if side.background_llm is not side._default_background_llm:
        with _outside_worker(rules):
            usable, missing = side.background_llm(raw_llm)
        api_candidates = [usable] if usable is not None else []
        api_why = '' if usable is not None else missing
    else:
        api_candidates, api_why = side.background_candidates(raw_llm, rules=rules, preferred=preferred)

    cli_target, cli_why = side.background_cli_target(
        raw_llm, rules=rules, preferred=preferred, fallback_llm=fallback_llm,
        tier='flagship', strict_tool_free=True,
    )
    if cli_target is None:
        relaxed_target, relaxed_why = side.background_cli_target(
            raw_llm, rules=rules, preferred=preferred, fallback_llm=fallback_llm,
            tier='flagship', strict_tool_free=False,
        )
        if relaxed_target is not None:
            cli_target, cli_why = relaxed_target, ''
        elif relaxed_why and not cli_why:
            cli_why = relaxed_why
    return api_candidates, api_why, cli_target, cli_why


async def _judge_llm(swarm: SwarmRun, why: list[str] | None = None) -> Any:
    """The model that reviews and judges: the person's Reviewer agent when
    they have one, else the lead's own. Resolves API or flagship headless CLI
    models via ``side.background_llm`` (preferring strict tool-free harnesses
    first, then falling back to isolated headless CLIs); None (and why in
    ``why``) when there is nothing to use."""
    from cognitrix.providers import side

    settings, rules = await _helper_settings_and_rules(swarm)
    llm = await _reviewer_source_llm(swarm)
    named = str((settings.worker_models or {}).get('review') or '') if settings is not None else ''
    preferred = _parse_review_preference(named, llm, rules)
    with _outside_worker(rules):
        if side.background_llm is not side._default_background_llm:
            usable, missing = side.background_llm(llm)
        else:
            usable, missing = side.background_llm(
                llm, rules=rules, preferred=preferred, tier='flagship', strict_tool_free=True,
            )
            if usable is None:
                usable, relaxed_missing = side.background_llm(
                    llm, rules=rules, preferred=preferred, tier='flagship', strict_tool_free=False,
                )
                if usable is None and relaxed_missing:
                    missing = relaxed_missing
    if usable is None and why is not None:
        why.append(missing)
    return usable


_DEFAULT_JUDGE_LLM = _judge_llm


async def _with_owner(swarm: SwarmRun, coro_fn):
    """Run a helper model call so its tokens count for the person."""
    from cognitrix import usage

    token = usage.set_owner(swarm.user_id, swarm.agent_id)
    try:
        return await coro_fn()
    finally:
        usage.reset_owner(token)


_REVIEW_ACTION_HINT = (
    'Configure or unblock an API provider, or set worker_models["review"] in Settings > Swarms '
    'to enable automatic review.'
)


def _format_review_failure(
    api_why: str,
    cli_why: str,
    tried: list[str],
    raw_llm: Any,
) -> str:
    """Build a clear, actionable failure note when automatic review could not run."""
    from cognitrix.providers.harness import NO_COMMAND_HARNESSES, is_harness

    provider = str(getattr(raw_llm, 'provider', '') or '').strip().lower() if raw_llm is not None else ''
    needs_hint = is_harness(provider) and provider not in NO_COMMAND_HARNESSES
    parts: list[str] = []
    if tried:
        parts.append(f'all allowed reviewers failed ({"; ".join(tried)})')
    elif api_why:
        parts.append(api_why.rstrip('.'))
    if cli_why and cli_why not in ' '.join(parts):
        parts.append(cli_why.rstrip('.'))
    detail = '; '.join(parts) if parts else 'there is no model for it'
    note = f'The review could not run: {detail}.'
    if needs_hint or (cli_why and not tried):
        note = f'{note} {_REVIEW_ACTION_HINT}'
    return note


async def review_preflight_warning(user_key: str, lead: Any, *, inline: bool = False) -> str:
    """Short non-blocking warning for ``spawn_workers(..., review=True)`` when
    no usable reviewer (allowed healthy API model or isolated headless CLI) is
    available right now, or '' when review can run."""
    try:
        settings = await get_settings(user_key)
        rules = provider_rules(settings)
    except Exception:
        settings, rules = None, {}
    lead_llm = getattr(lead, 'llm', None)
    raw_llm = lead_llm
    fallback_llm: Any = None
    if not inline:
        try:
            from cognitrix.agents.access import find_visible_agent

            reviewer = await find_visible_agent(user_key, name='Reviewer')
            if reviewer is not None and getattr(reviewer, 'llm', None) is not None:
                raw_llm = reviewer.llm
                fallback_llm = lead_llm
        except Exception:
            logger.debug('Could not check Reviewer agent during preflight', exc_info=True)
    named = str((settings.worker_models or {}).get('review') or '') if settings is not None else ''
    preferred = _parse_review_preference(named, raw_llm, rules)
    api_candidates, api_why, cli_target, cli_why = _resolve_review_models(
        raw_llm, rules, preferred, fallback_llm=fallback_llm,
    )
    if api_candidates or cli_target is not None:
        return ''
    reason = _format_review_failure(api_why, cli_why, [], raw_llm)
    return (
        f'Warning: automatic review is enabled, but no usable reviewer is available right now. '
        f'{reason} Workers will still run, and reviews will be marked failed unless a reviewer becomes available.'
    )


_CLI_REVIEW_GUARD = (
    'Do not call any tools, read or modify any files, or run any commands. '
    'Rely only on the text provided below and reply strictly in the requested PASS / REVISE format.'
)
_REVIEW_VERDICT_RE = re.compile(r'^(?:PASS|REVISE)(?:\b|$)')


async def _ask_cli_review(
    swarm: SwarmRun,
    cli_target: Any,
    system: str,
    prompt: str,
    rules: dict[str, Any],
    tried: list[str],
) -> str:
    """Run a strictly tool-free headless CLI review via ``harness.background_summarize``."""
    from cognitrix.providers import harness

    key = str(getattr(cli_target, 'provider', '') or '').strip().lower()
    info = harness.get_harness(key)
    label = info.label if info is not None else (key or 'CLI')
    messages = [
        {'role': 'system', 'content': system},
        {'role': 'user', 'content': prompt},
    ]
    try:
        with _outside_worker(rules):
            raw = await _with_owner(
                swarm,
                lambda: harness.background_summarize(
                    cli_target,
                    messages,
                    timeout=180.0,
                    guard=_CLI_REVIEW_GUARD,
                    reject_on_error=True,
                ),
            )
    except TimeoutError:
        tried.append(f'{label} (timed out)')
        return ''
    except Exception as exc:
        logger.exception('Headless CLI review (%s) failed', label)
        tried.append(f'{label} ({str(exc)[:120] or type(exc).__name__})')
        return ''
    cleaned = _strip_think(raw).strip() if raw else ''
    if not cleaned:
        tried.append(f'{label} (gave no answer)')
        return ''
    first = cleaned.splitlines()[0].strip().strip('*`').strip().upper()
    if not _REVIEW_VERDICT_RE.match(first):
        tried.append(f'{label} (incomplete or invalid review output)')
        return ''
    return cleaned


async def _review(swarm: SwarmRun, worker: SwarmWorker, reply: str) -> tuple[str, str]:
    """('pass' | 'revise' | 'failed', notes). A review that could not run is
    'failed' with the reason: the work goes on, and the lead is told.

    Iterates through all healthy allowed API candidates inside
    ``backup.using_backup()`` (marking failed providers down immediately so a
    single review call fails over cleanly without burning one worker per
    depleted provider) and falls back to a strictly tool-free headless CLI
    when available and allowed."""
    from cognitrix.providers import backup, harness

    settings, rules = await _helper_settings_and_rules(swarm)
    raw_llm: Any = None
    api_candidates: list[Any] = []
    api_why = ''
    cli_target: Any = None
    cli_why = ''
    prefer_cli_first = False

    try:
        if _judge_llm is not _DEFAULT_JUDGE_LLM:
            why: list[str] = []
            with _outside_worker(rules):
                picked = await _judge_llm(swarm, why)
            if picked is not None:
                api_candidates = [picked]
            else:
                api_why = why[0] if why else ''
        else:
            raw_llm, fallback_llm = await _reviewer_source_llms(swarm)
            named = str((settings.worker_models or {}).get('review') or '') if settings is not None else ''
            preferred = _parse_review_preference(named, raw_llm, rules)
            api_candidates, api_why, cli_target, cli_why = _resolve_review_models(
                raw_llm, rules, preferred, fallback_llm=fallback_llm,
            )
            if (
                preferred
                and harness.is_harness(preferred[0])
                and cli_target is not None
                and str(getattr(cli_target, 'provider', '') or '').strip().lower() == preferred[0]
            ):
                prefer_cli_first = True
    except Exception as exc:
        logger.exception('Could not find the reviewer for swarm %s', swarm.id)
        return 'failed', f'The review could not run: {exc}.'

    if not api_candidates and cli_target is None:
        return 'failed', _format_review_failure(api_why, cli_why, [], raw_llm)

    system = 'You are a strict but fair reviewer of work done by another agent. Reply exactly as instructed.'
    prompt = (
        f'A worker was given this job:\n\n{worker.brief[:4000]}\n\n'
        f'This is its result:\n\n{reply[:16000]}\n\n'
        'Check it against the job: is anything asked for missing, clearly wrong, unsupported or off the brief? '
        'Reply with the single word PASS on the first line if it can go to the lead as it is. Otherwise reply '
        'REVISE on the first line, then a short list of exactly what must be fixed. Do not ask for polish.'
    )

    tried: list[str] = []
    text = ''

    async def _run_cli_review() -> str:
        from cognitrix.providers import side

        key = harness.harness_key(getattr(cli_target, 'provider', ''))
        if key in harness.STRICT_TOOL_FREE_HARNESSES:
            return await _ask_cli_review(swarm, cli_target, system, prompt, rules, tried)
        info = harness.get_harness(key)
        label = info.label if info is not None else (key or 'CLI')
        model = str(getattr(cli_target, 'model', '') or '') or side.harness_model_for_tier(key, tier='flagship')
        headless_reviewer = side.HeadlessHarnessLLM(
            provider=key,
            model=model,
            tier='flagship',
            strict_tool_free=False,
            timeout=180.0,
            guard=_CLI_REVIEW_GUARD,
            reject_on_error=True,
        )
        messages = [
            {'role': 'system', 'content': system},
            {'role': 'user', 'content': prompt},
        ]
        try:
            with _outside_worker(rules):
                resp = await _with_owner(
                    swarm,
                    lambda: asyncio.wait_for(headless_reviewer(messages, stream=False), timeout=180.0),
                )
        except TimeoutError:
            tried.append(f'{label} (timed out)')
            return ''
        except Exception as exc:
            logger.exception('Headless CLI review (%s) failed', label)
            tried.append(f'{label} ({str(exc)[:120] or type(exc).__name__})')
            return ''
        if resp is None or getattr(resp, 'error', None):
            detail = str(getattr(resp, 'error', '') or 'gave no answer')[:120]
            tried.append(f'{label} ({detail})')
            return ''
        cleaned = _strip_think(getattr(resp, 'llm_response', '') or '').strip()
        if not cleaned:
            tried.append(f'{label} (gave no answer)')
            return ''
        first_line = cleaned.splitlines()[0].strip().strip('*`').strip().upper()
        if not _REVIEW_VERDICT_RE.match(first_line):
            tried.append(f'{label} (incomplete or invalid review output)')
            return ''
        return cleaned

    if prefer_cli_first and cli_target is not None:
        text = await _run_cli_review()

    if not text.strip() and api_candidates:
        with _outside_worker(rules):
            with backup.using_backup():
                for candidate in api_candidates:
                    if backup.known_down(candidate):
                        continue
                    failed: list[str] = []
                    text = await _with_owner(
                        swarm,
                        lambda cand=candidate, err_box=failed: _ask(cand, system, prompt, err_box),
                    )
                    if text.strip():
                        break
                    err_msg = failed[0] if failed else 'no answer'
                    prov = str(getattr(candidate, 'provider', '') or '')
                    prov_label = backup.provider_label(prov) if prov else 'Reviewer'
                    reason = backup.failure_reason(err_msg)
                    if reason:
                        backup.mark_down(candidate, reason)
                        tried.append(f'{prov_label} {backup.REASON_TEXT.get(reason, reason)}')
                    else:
                        tried.append(f'{prov_label} ({err_msg[:120]})')

    if not text.strip() and cli_target is not None and not prefer_cli_first:
        text = await _run_cli_review()

    if not text.strip():
        return 'failed', _format_review_failure(api_why, cli_why, tried, raw_llm)

    first = text.strip().splitlines()[0].strip().strip('*`').strip().upper()
    if first.startswith('REVISE'):
        return 'revise', text.strip().split('\n', 1)[1].strip() if '\n' in text.strip() else 'Check the result against the brief.'
    return 'pass', ''


async def _judge(swarm: SwarmRun, workers: list[SwarmWorker]) -> None:
    """best_of: pick the best of the finished attempts."""
    done = [w for w in workers if w.status == 'done' and w.result_path]
    judge: dict[str, Any] = {'winner': '', 'verdict': ''}
    if len(done) == 1:
        judge = {'winner': done[0].name, 'verdict': 'Only one attempt finished.'}
    elif len(done) > 1:
        _settings, rules = await _helper_settings_and_rules(swarm)
        parts = []
        for w in done:
            body = await asyncio.to_thread(_read_text, w.result_path, 8000)
            parts.append(f'## Attempt "{w.name}"\n{body}')
        prompt = (
            f'Several workers were given the same job:\n\n{done[0].brief[:4000]}\n\n'
            + '\n\n'.join(parts)
            + '\n\nPick the attempt that does the job best. Reply with "WINNER: <attempt name>" on the first line, '
              'then two to five lines on why, and anything the other attempts got right that the winner missed.'
        )
        with _outside_worker(rules):
            llm = await _judge_llm(swarm)
            text = await _with_owner(swarm, lambda: _ask(
                llm, 'You judge competing attempts at one job. Reply exactly as instructed.', prompt)) if llm else ''
        match = re.search(r'WINNER:\s*"?([A-Za-z0-9_.-]+)', text or '')
        names = {w.name for w in done}
        winner = match.group(1) if match and match.group(1) in names else done[0].name
        judge = {'winner': winner, 'verdict': (text or 'The judge could not be reached; the first attempt was taken.')[:3000]}
    await SwarmRun.update_one({'id': swarm.id}, {'judge': judge})
    swarm.judge = judge


def _read_text(path: str, limit: int, offset: int = 0) -> str:
    try:
        with open(path, encoding='utf-8', errors='replace') as handle:
            left = offset
            while left > 0:  # skip by characters, never the whole file at once
                got = handle.read(min(left, 1_000_000))
                if not got:
                    return ''
                left -= len(got)
            return handle.read(limit)
    except OSError:
        return ''


# ---------------------------------------------------------------------------
# Telling the lead
# ---------------------------------------------------------------------------

def _due(swarm: SwarmRun, workers: list[SwarmWorker]) -> bool:
    unreported = [w for w in workers if w.status in ENDED and w.name not in (swarm.reported or [])]
    if not unreported and not swarm.notes:
        return False
    if all(w.status in ENDED for w in workers):
        return bool(unreported)
    if swarm.notes:
        return True
    wake = swarm.wake or {}
    if wake.get('until') == 'count':
        return len(unreported) >= int(wake.get('count') or 1)
    if wake.get('until') == 'failure':
        return any(w.status == 'failed' for w in unreported)
    return False


def ledger(swarm: SwarmRun, workers: list[SwarmWorker]) -> dict[str, Any]:
    """Where the swarm stands, in numbers."""
    counts = {status: 0 for status in ('queued', 'running', 'reviewing', 'done', 'failed', 'stopped')}
    for w in workers:
        counts[w.status] = counts.get(w.status, 0) + 1
    live = _LIVE.get(str(swarm.id))
    tokens = sum((live.raw.get(w.name, w.tokens) if live else w.tokens) for w in workers)
    budget = sum((live.spent.get(w.name, w.budget_tokens or w.tokens) if live else (w.budget_tokens or w.tokens))
                 for w in workers)
    cost = sum((live.cost.get(w.name, w.cost) if live else w.cost) for w in workers)
    capped = sum(1 for w in workers if _cap_state(w, live) >= 1)
    cut_short = sum(1 for w in workers if _cap_state(w, live) >= 2 or bool(w.cut_short))
    return {
        'total': len(workers), **counts,
        'capped': capped, 'cut_short': cut_short,
        'stalled': [w.name for w in workers if w.stalled and w.status == 'running'],
        'tokens': tokens, 'budget_tokens': budget, 'cost': round(cost, 4),
        'token_budget': int((swarm.limits or {}).get('token_budget') or 0),
        'finished': all(w.status in ENDED for w in workers),
    }


def _ledger_line(state: dict[str, Any]) -> str:
    parts = [f'{state["done"]} of {state["total"]} done']
    for key, label in (('failed', 'failed'), ('stopped', 'stopped'), ('running', 'still working'),
                       ('reviewing', 'being reviewed'), ('queued', 'waiting to start')):
        if state.get(key):
            parts.append(f'{state[key]} {label}')
    if state.get('capped'):
        parts.append(f'{state["capped"]} hit token cap')
    if state['stalled']:
        parts.append(f'stalled: {", ".join(state["stalled"])}')
    parts.append(f'{state["tokens"]:,} tokens used')
    if state.get('cost'):
        parts.append(f'about ${state["cost"]:.2f}')
    return ', '.join(parts)


def _ran_on(worker: SwarmWorker) -> str:
    """' [model, effort]' when a worker ran on a model or effort of its own."""
    model = dict(worker.model or {})
    bits = []
    if model.get('model') and not model.get('fallback'):
        bits.append(str(model['model']))
    elif model.get('fallback'):
        bits.append('its own model (the picked one failed)')
    if worker.effort:
        bits.append(f'{worker.effort} effort')
    return f' [{", ".join(bits)}]' if bits else ''


def _report_notes(w: SwarmWorker) -> list[str]:
    """What the lead still has to act on for a finished worker."""
    extra = []
    if (w.review or {}).get('verdict') == 'revise':
        extra.append('the reviewer still had doubts: ' + str(w.review.get('notes') or '')[:300])
    elif (w.review or {}).get('verdict') == 'failed':
        extra.append('it was not reviewed (' + str(w.review.get('notes') or '')[:300] + '); check it yourself')
    tree = w.worktree or {}
    if tree.get('changed') and not tree.get('merged'):
        extra.append(f'changed {len(tree["changed"])} file(s) in its own copy (branch {tree["branch"]}); '
                     f'merge with Swarm (action "merge", worker "{w.name}")')
    if w.cut_short:
        extra.append(f'its result is partial: it was cut off at {w.cut_short} and its result was written up '
                     'from the work it had done; workers that needed it were not started')
    elif int(w.capped or 0) >= 2:
        extra.append('it reached its token cap')
    elif int(w.capped or 0) == 1:
        extra.append('it reached its soft token cap and was asked to wrap up; check whether anything was left undone')
    if w.branch_state == 'failed':
        extra.append('its changes could not be committed to its branch; they are still in its copy'
                     + (f' ({(w.worktree or {}).get("path")})' if (w.worktree or {}).get('path') else ''))
    return extra


def _stopped_lines(w: SwarmWorker, *, short: bool = False, name: str = '') -> list[str]:
    """For a stopped worker: what its stopped turn had written, and whether an
    earlier turn of it gave a result (kept apart, never passed off as this one)."""
    lines = []
    who = f'{name}: ' if name else ''
    if w.stopped_partial:
        text = w.stopped_partial[:600] if short else w.stopped_partial
        lines.append(f'{who}What it had written when it stopped:\n{text}')
    if w.summary:
        lines.append(f'{who}(An earlier turn of it gave a result: read it with Swarm, action "result".)')
    return lines


def report_text(swarm: SwarmRun, workers: list[SwarmWorker], fresh: list[SwarmWorker], *, prefix: str = '',
                digest: str = '') -> str:
    state = ledger(swarm, workers)
    lines = [f'{prefix}Swarm "{swarm.title}" (swarm id {swarm.id}) report: {_ledger_line(state)}.']
    for note in swarm.notes or []:
        lines.append(f'Note: {note}')
    if digest:
        # Many results at once: one merged digest, then who did what, with
        # what still needs the lead (reviews, branches to merge) from the records.
        lines.append('### What the workers found (merged)\n' + digest)
        roster = []
        for w in fresh:
            row = f'- {w.name}: {w.status}' + (f' ({w.error[:120]})' if w.status != 'done' and w.error else '')
            roster.append(row + ''.join(f'; {e}' for e in _report_notes(w)))
        lines.append('### Workers\n' + '\n'.join(roster))
        stopped = [line for w in fresh if w.status == 'stopped' for line in _stopped_lines(w, short=True, name=w.name)]
        if stopped:
            lines.append('### What stopped workers had written\n' + '\n\n'.join(stopped))
        fresh = []
    for w in fresh:
        role = f' ({w.role})' if w.role else ''
        if w.status == 'done':
            lines.append(f'### {w.name}{role}: done{_ran_on(w)}')
            lines.append(w.summary or '(no summary)')
            lines += [f'({e})' for e in _report_notes(w)]
        elif w.status == 'failed':
            lines.append(f'### {w.name}{role}: failed\n{w.error or "No reason given."}')
        else:
            lines.append(f'### {w.name}{role}: stopped\n{w.error or "Stopped before it finished."}')
            lines += _stopped_lines(w)
    if swarm.mode == 'best_of' and swarm.judge:
        lines.append(f'### Judge\nBest attempt: {swarm.judge.get("winner") or "(none)"}\n'
                     f'{swarm.judge.get("verdict") or ""}')
    if state['finished']:
        lines.append(
            'Every worker has ended. Each summary is short on purpose: read only the part of a result you need '
            'with Swarm (action "result", worker name, find="a phrase" or section="a heading"), or all of it where '
            'it matters, check the claims you will rely on, send weak '
            'parts back with Swarm (action "message"), then give the person one combined answer. '
            'Do not reply only to acknowledge this report.')
    else:
        lines.append(
            'The rest are still working; you will get another report. Decide now whether the plan still '
            'holds: stop or redirect workers that are stalled or no longer needed (Swarm, action "stop" or '
            '"message"), and do not repeat work that is under way.')
    return '\n\n'.join(lines)


async def _take_report(swarm: SwarmRun, workers: list[SwarmWorker], *, prefix: str | None = None) -> str | None:
    """Build the report for workers the lead has not heard about, and mark them told."""
    from cognitrix.sessions.agent_chats import REPORT_PREFIX

    fresh = [w for w in workers if w.status in ENDED and w.name not in (swarm.reported or [])]
    if not fresh and not swarm.notes:
        return None
    digest = await _digest(swarm, fresh) if len([w for w in fresh if w.status == 'done']) > DIGEST_OVER else ''
    text = report_text(swarm, workers, fresh, prefix=REPORT_PREFIX if prefix is None else prefix, digest=digest)
    try:
        from cognitrix.board.service import post_line, swarm_open_items

        open_items = await swarm_open_items(swarm.user_id, str(swarm.id))
    except Exception:
        logger.debug('Could not read the board of swarm %s', swarm.id, exc_info=True)
        open_items = []
    if open_items:
        text += ('\n\nStill open on the swarm board (answer with Board, action "answer", or mark done with '
                 'action "close"):\n' + '\n'.join(f'- {post_line(p)}' for p in open_items))
    if fresh and ledger(swarm, workers)['finished']:
        # Every worker has ended: keep their full results as one artifact in
        # the lead's chat, so the work isn't lost in the chat's scrollback.
        try:
            from cognitrix.artifact_pages.guidance import save_swarm_report

            page = await save_swarm_report(swarm, workers)
        except Exception:
            logger.debug('Could not save swarm %s results as an artifact', swarm.id, exc_info=True)
            page = None
        if page is not None:
            text += (f'\n\nThe workers\' full results are saved as the artifact "{page.title}" (artifact_id {page.id}). '
                     'Put your combined answer in an artifact too (a new one, or update that one), and keep the chat '
                     'reply short.')
    reported = [*(swarm.reported or []), *(w.name for w in fresh)]
    await SwarmRun.update_one({'id': swarm.id}, {'reported': reported, 'notes': []})
    swarm.reported, swarm.notes = reported, []
    return text


DIGEST_PROMPT = (
    'You merge the results of many workers of one job into one digest for the agent that leads them. '
    'Keep every distinct finding with the worker name(s) in brackets and its source, drop repeats, '
    'put conflicts side by side, and list what was not done. Plain lines, no preamble, at most {room} characters.'
)


async def _digest(swarm: SwarmRun, fresh: list[SwarmWorker]) -> str:
    """Many summaries merged into one by a small/fast model; '' when that failed
    (the report then lists each summary as usual)."""
    done = [w for w in fresh if w.status == 'done']
    if not done:
        return ''
    try:
        from cognitrix.providers import side

        _settings, rules = await _helper_settings_and_rules(swarm)
        live = _LIVE.get(str(swarm.id))
        lead = (live.lead if live is not None else None) or await _lead_agent(swarm)
        with _outside_worker(rules):
            if side.background_llm is not side._default_background_llm:
                llm, _why = side.background_llm(getattr(lead, 'llm', None))
            else:
                llm, _why = side.background_llm(getattr(lead, 'llm', None), rules=rules, tier='fast')
            llm = side.side_llm(llm) if llm is not None else None
            if llm is None:
                return ''
            body = '\n\n'.join(f'## {w.name}\n{w.summary or "(no summary)"}' for w in done)
            room = REPORT_SUMMARY_CHARS // 2
            text = await _with_owner(swarm, lambda: _ask(llm, DIGEST_PROMPT.format(room=room), body))
        return str(text or '')[:room].strip()
    except Exception:
        logger.debug('Could not merge the summaries of swarm %s', swarm.id, exc_info=True)
        return ''


async def _deliver(swarm: SwarmRun, text: str) -> None:
    from cognitrix.sessions import agent_chats

    try:
        outcome = await agent_chats.deliver_report(
            swarm.user_id, swarm.agent_id, swarm.session_id, text, sender=f'The swarm "{swarm.title}"',
            caller_limit=await _caller_limit(swarm))
    except Exception:
        logger.exception('Could not deliver the report of swarm %s', swarm.id)
        outcome = 'dropped'
    if outcome == 'dropped':
        try:
            await agent_chats._alert_once(
                swarm.user_id, swarm.session_id, f'The swarm "{swarm.title}" has results',
                'Its lead chat was busy. Open the chat and ask for the swarm results.')
        except Exception:
            logger.debug('Could not alert about swarm %s', swarm.id, exc_info=True)


async def wait_for_report(user_key: str, swarm_id: str, timeout: float) -> str | None:
    """Wait up to ``timeout`` seconds for news the lead has not had, and
    return it as a report (marked told). None when nothing came in time."""
    deadline = time.monotonic() + max(0.0, timeout)
    held = _LIVE.get(str(swarm_id))
    if held is not None:
        held.waiters += 1
    try:
        while True:
            swarm = await get_swarm(user_key, swarm_id)
            if swarm is None:
                return None
            live = _LIVE.get(str(swarm_id))
            workers = await view_workers(str(swarm_id))
            if _due(swarm, workers):
                lock = (live or held).lock if (live or held) is not None else asyncio.Lock()
                async with lock:
                    swarm = await SwarmRun.get(str(swarm_id))
                    workers = await view_workers(str(swarm_id))
                    text = await _take_report(swarm, workers, prefix='') if _due(swarm, workers) else None
                if text:
                    return text
            remaining = deadline - time.monotonic()
            if live is None or remaining <= 0:
                return None
            changed = live.changed
            try:
                await asyncio.wait_for(changed.wait(), timeout=min(remaining, 5.0))
            except TimeoutError:
                pass
    finally:
        if held is not None:
            held.waiters -= 1
            if str(swarm_id) in _LIVE:
                # A report that came due as the wait gave up still reaches the lead.
                _spawn(_advance(str(swarm_id)))


async def set_wake(user_key: str, swarm_id: str, wake: dict[str, Any]) -> None:
    swarm = await get_swarm(user_key, swarm_id)
    if swarm is None:
        raise SwarmError('swarm_not_found', 'No such swarm.')
    await SwarmRun.update_one({'id': swarm.id}, {'wake': _clean_wake(wake)})
    await _advance(str(swarm_id))


# ---------------------------------------------------------------------------
# Watching for stalls
# ---------------------------------------------------------------------------

async def _watch(swarm_id: str) -> None:
    try:
        while swarm_id in _LIVE:
            await asyncio.sleep(WATCH_SECONDS)
            await check_stalls(swarm_id)
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception('Swarm watchdog failed')


async def check_stalls(swarm_id: str) -> list[str]:
    """Flag running workers that have produced nothing for a while and tell
    the lead once. Returns the names newly flagged."""
    live = _LIVE.get(swarm_id)
    if live is None or live.inline:
        return []
    now = time.monotonic()
    flagged: list[str] = []
    for name, run in list(live.runs.items()):
        events = getattr(run, 'events', None) or []
        size = len(events) + (len(str(events[-1].get('content') or '')) if events else 0)
        seen, since = live.activity.get(name, (0, now))
        if size != seen:
            live.activity[name] = (size, now)
            continue
        if now - since >= stall_seconds():
            flagged.append(name)
            live.activity[name] = (size, now + 10 ** 9)  # told once
    if not flagged:
        return []
    swarm = await SwarmRun.get(swarm_id)
    if swarm is None:
        return []
    for name in flagged:
        worker = await SwarmWorker.find_one({'swarm_id': swarm_id, 'name': name})
        if worker is not None:
            await SwarmWorker.update_one({'id': worker.id}, {'stalled': True})
    minutes = max(1, round(stall_seconds() / 60))
    await _note(swarm, f'{", ".join(flagged)} produced nothing for {minutes} minute(s) and may be stuck.')
    await _advance(swarm_id)
    return flagged


# ---------------------------------------------------------------------------
# Steering: stop, message, merge
# ---------------------------------------------------------------------------

async def find_worker(swarm_id: str, name: str) -> SwarmWorker | None:
    name = str(name or '').strip()
    if not name:
        return None
    row = await SwarmWorker.find_one({'swarm_id': str(swarm_id), 'name': name})
    if row is None:
        row = await SwarmWorker.find_one({'swarm_id': str(swarm_id), 'name': slug(name, '')})
    return row


async def stop_worker(user_key: str, swarm_id: str, name: str) -> SwarmWorker:
    swarm = await get_swarm(user_key, swarm_id)
    worker = await find_worker(swarm_id, name) if swarm is not None else None
    if worker is None:
        raise SwarmError('worker_not_found', f'No worker called "{name}" in that swarm.')
    live = _LIVE.get(str(swarm_id))
    if live is not None and worker.name in live.finishing:
        # Its turn has already ended and its result is being saved: that is
        # kept, and it gets no new turn (no retry, fallback or revision).
        live.stop_requested.add(worker.name)
        return worker
    if worker.status == 'queued':
        await _end_worker(worker, 'stopped', error='Stopped before it started.')
        await _advance(str(swarm_id))
    elif worker.status in ('running', 'reviewing'):
        handle = _run_of(live, worker.name)
        task = live.tasks.get(worker.name) if live else None
        stopped = False
        if handle is not None and getattr(handle, 'stop', None):
            stopped = bool(handle.stop())
        elif task is not None:
            stopped = bool(task.cancel())
        if not stopped:
            # Nothing is running it in this process (after a restart).
            if live is not None:
                live.runs.pop(worker.name, None)
            await file_turns.finished(f'swarm:{swarm_id}', worker.name)
            await _end_worker(worker, 'stopped', error='Stopped.')
            await _advance(str(swarm_id))
    return worker


async def stop_swarm(user_key: str, swarm_id: str, *, reason: str = 'Stopped.') -> SwarmRun:
    swarm = await get_swarm(user_key, swarm_id)
    if swarm is None:
        raise SwarmError('swarm_not_found', 'No such swarm.')
    if swarm.status == 'planned':
        return await drop_plan(user_key, swarm_id)
    if swarm.status == 'starting':
        # Start is saving the plan's edits now; it runs (or is a plan again) in a moment.
        raise SwarmError('swarm_starting', 'This swarm is still starting; try again in a moment.')
    if swarm.status == 'running':
        workers = await workers_of(str(swarm_id))
        # Told now, so the lead is not woken by a report of its own stop.
        await SwarmRun.update_one({'id': swarm.id}, {
            'status': 'stopped', 'stop_reason': reason[:300], 'finished_at': now_iso(),
            'reported': [w.name for w in workers],
        })
        for worker in workers:
            if worker.status not in ENDED:
                try:
                    await stop_worker(user_key, swarm_id, worker.name)
                except SwarmError:
                    pass
        await _advance(str(swarm_id))
    return await SwarmRun.get(str(swarm_id)) or swarm


async def stop_all(user_key: str, agent_id: str = '') -> int:
    """Stop every running swarm of a person (Stop all), or only those one agent leads."""
    count = 0
    for swarm in await SwarmRun.find({'user_id': str(user_key), 'status': 'running'}) or []:
        if agent_id and str(swarm.agent_id) != str(agent_id):
            continue
        await stop_swarm(user_key, str(swarm.id), reason='Stopped with Stop all.')
        count += 1
    return count


async def send_message(user_key: str, swarm_id: str, to: str, text: str, *, sender: str = '') -> str:
    """A message to a worker from the lead (``sender`` '') or a teammate, or
    from a worker to the lead (``to`` 'lead'). Returns what happened."""
    try:
        return await _send_message(user_key, swarm_id, to, text, sender=sender)
    except SwarmError:
        if str(swarm_id) in _LIVE:
            # A finished swarm that was woken for this message settles again.
            _spawn(_advance(str(swarm_id)))
        raise


async def _send_message(user_key: str, swarm_id: str, to: str, text: str, *, sender: str = '') -> str:
    swarm = await get_swarm(user_key, swarm_id)
    if swarm is None:
        raise SwarmError('swarm_not_found', 'No such swarm.')
    text = str(text or '').strip()
    if not text:
        raise SwarmError('message_required', 'Write the message to send.')
    text = text[:BRIEF_MAX_CHARS]
    live = _LIVE.get(str(swarm_id))
    if str(to or '').strip().lower() in ('lead', 'leader', swarm.agent_name.lower()) and sender:
        if live is None or swarm.status != 'running' or not swarm.session_id:
            raise SwarmError('not_running', 'The swarm has ended; put it in your result instead.')
        await check_work_sender(swarm)
        key = (sender, 'lead')
        if live.pairs.get(key, 0) >= MAX_MESSAGES_PER_PAIR:
            raise SwarmError('too_many_messages', 'You have messaged the lead enough. Put the rest in your result.')
        live.pairs[key] = live.pairs.get(key, 0) + 1
        from cognitrix.sessions.agent_chats import REPORT_PREFIX

        body = (f'{REPORT_PREFIX}{sender} (a worker in your swarm "{swarm.title}") says:\n\n{text}\n\n'
                'Answer it with Swarm (action "message") only if it needs an answer.')
        _spawn(_deliver(swarm, body))
        return 'Sent to the lead.'
    worker = await find_worker(swarm_id, to)
    if worker is None or worker.name == sender:
        raise SwarmError('worker_not_found', f'No teammate called "{to}". Swarm board lists who is in the swarm.')
    if worker.received >= MAX_MESSAGES_PER_WORKER:
        raise SwarmError('too_many_messages', f'"{worker.name}" has been sent {MAX_MESSAGES_PER_WORKER} messages already.')
    if live is None and not sender and swarm.status in FINISHED_SWARM_STATUSES and swarm.session_id and not swarm.run_id:
        live = await _revive(swarm)
    if live is None or swarm.status != 'running':
        raise SwarmError('not_running', 'That swarm is not running any more. Start a new one for more work.')
    await check_work_sender(swarm)
    if sender:
        key = (sender, worker.name)
        if live.pairs.get(key, 0) >= MAX_MESSAGES_PER_PAIR:
            raise SwarmError('too_many_messages', f'You have messaged "{worker.name}" enough. Carry on with your own job.')
        live.pairs[key] = live.pairs.get(key, 0) + 1
    who = f'{sender} (a teammate in the swarm)' if sender else f'{swarm.agent_name} (the lead)'
    body = (f'{who} says:\n\n{text}\n\nTake it into account. Do not reply only to thank or confirm; '
            'your result goes to the lead when you finish.')
    await SwarmWorker.update_one({'id': worker.id}, {'received': worker.received + 1})
    if live.inline:
        raise SwarmError('not_supported', 'Workers inside a task run cannot be messaged.')
    run = live.runs.get(worker.name)
    if worker.status in ('running', 'reviewing') and run is not None and run.running:
        try:
            if run.steer(body, source='agent') is not None:
                return f'"{worker.name}" is working and will read it between steps.'
        except Exception:
            logger.debug('Could not steer worker %s', worker.name, exc_info=True)
    if worker.status == 'queued':
        await SwarmWorker.update_one({'id': worker.id}, {'brief': f'{worker.brief}\n\nAdded later by {who}:\n{text}'[:BRIEF_MAX_CHARS + 2000]})
        return f'"{worker.name}" has not started yet; the message was added to its brief.'
    if worker.name in live.finishing or worker.name in live.committing or worker.branch_state == 'pending':
        raise SwarmError('worker_busy', f'"{worker.name}" has just finished and its result is still being saved. '
                                        'Try again shortly.')
    if worker.status in ('done', 'failed', 'stopped') and worker.chat_id:
        if out_of_tokens(live, worker):
            raise SwarmError('out_of_tokens', f'"{worker.name}" was stopped at its token cap '
                                              f'({int(worker.max_tokens):,}), so it takes no more turns. Start a new '
                                              'worker for what is left, with a larger max_tokens if it needs one.')
        async with live.lock:
            live.stop_requested.discard(worker.name)  # asked for more by name: it may work again
            await SwarmWorker.update_one({'id': worker.id}, {
                'status': 'running', 'finished_at': '', 'error': '', 'stalled': False, 'stopped_partial': ''})
            worker.status = 'running'
            reported = [n for n in (swarm.reported or []) if n != worker.name]
            await SwarmRun.update_one({'id': swarm.id}, {'reported': reported})
            if not await _continue_chat(live, swarm, worker, body + '\n\nReply with your complete updated result '
                                                                      '(begin with "Summary:").'):
                await _end_worker(worker, 'failed', error='Its chat could not be reopened.')
                raise SwarmError('worker_gone', f'"{worker.name}" could not be reopened.')
        return f'"{worker.name}" had finished; it is working again and its new result will be reported.'
    raise SwarmError('worker_busy', f'"{worker.name}" cannot take a message right now. Try again shortly.')


async def board_note(user_key: str, swarm_id: str, to: str, text: str, *, skip: str = '') -> int:
    """Pass a message-board post to the swarm: ``to`` is a worker's name,
    "lead", or "*" for every running worker (except ``skip``). Running
    workers read it between steps, a waiting worker gets it in its brief;
    finished workers are left alone (the board keeps it). Returns how many
    were told."""
    from cognitrix.sessions.agent_chats import REPORT_PREFIX

    swarm = await get_swarm(user_key, swarm_id)
    if swarm is None or (of_turn() and not await _caller_limit(swarm)):
        return 0
    live = _LIVE.get(str(swarm_id))
    if to == 'lead':
        if swarm.status != 'running' or not swarm.session_id or swarm.run_id:
            return 0
        _spawn(_deliver(swarm, f'{REPORT_PREFIX}{text}'))
        return 1
    told = 0
    for worker in await workers_of(str(swarm_id)):
        if (to != '*' and worker.name != to) or worker.name == skip:
            continue
        run = live.runs.get(worker.name) if live is not None and not live.inline else None
        if worker.status in ('running', 'reviewing') and run is not None and getattr(run, 'running', False):
            try:
                if run.steer(text, source='agent') is not None:
                    told += 1
            except Exception:
                logger.debug('Could not pass a board post to %s', worker.name, exc_info=True)
        elif worker.status == 'queued' and to != '*':
            await SwarmWorker.update_one({'id': worker.id}, {
                'brief': f'{worker.brief}\n\nFrom the swarm board:\n{text}'[:BRIEF_MAX_CHARS + 2000]})
            told += 1
    return told


async def _revive(swarm: SwarmRun) -> _Live | None:
    """A finished swarm goes back to work when its lead sends a worker a message."""
    lead = await _lead_agent(swarm)
    if lead is None:
        return None
    swarm_id = str(swarm.id)
    # All workers have finished. A follow-up may restart them with the sender's
    # restriction. Claim the run and its caller together before waking any worker.
    if swarm.status not in FINISHED_SWARM_STATUSES:
        return None
    limit = await _caller_limit(swarm) or of_turn()
    if not await SwarmRun.update_one({'id': swarm.id, 'status': swarm.status}, {
            'status': 'running', 'finished_at': '', 'caller_limit': limit}):
        raise SwarmError('swarm_busy', 'Another message restarted this swarm. Try again.')
    live = _LIVE[swarm_id] = _Live(swarm_id=swarm_id, user_key=swarm.user_id, lead=lead)
    swarm.status = 'running'
    swarm.caller_limit = limit
    live.watchdog = _spawn(_watch(swarm_id))
    live.watchdog._swarm_watchdog = True  # type: ignore[attr-defined]
    return live


def _find_spans(text: str, phrase: str, *, around: int = 600, most: int = 6,
                limit: int | None = None, begin: int = 0) -> tuple[list[tuple[int, int]], int | None]:
    """Passage spans around ``phrase`` (case ignored) for matches starting
    before ``limit``, and where the next unread match starts (None: no more)."""
    spans: list[tuple[int, int]] = []
    for match in re.finditer(re.escape(phrase), text, flags=re.IGNORECASE):
        if match.start() < begin:
            continue
        if limit is not None and match.start() >= limit:
            break
        if len(spans) >= most and match.start() - around > spans[-1][1]:
            return spans, match.start()
        start, end = max(0, match.start() - around), min(len(text), match.end() + around)
        if spans and start <= spans[-1][1]:
            spans[-1] = (spans[-1][0], end)
        else:
            spans.append((start, end))
    return spans, None


def find_in(text: str, phrase: str, *, around: int = 600, most: int = 6) -> str:
    """The passages of ``text`` around each place ``phrase`` is (case ignored)."""
    phrase = phrase.strip()
    if not phrase:
        return ''
    spans, _next = _find_spans(text, phrase, around=around, most=most)
    return '\n\n[…]\n\n'.join(text[a:b].strip() for a, b in spans)


FIND_CHUNK = 1_000_000


def _find_in_file(path: str, phrase: str, start: int, *, around: int = 600,
                  most: int = 6) -> tuple[str, int | None]:
    """Search the whole file from ``start`` a chunk at a time (with overlap so
    a match across a chunk edge is still found). Returns the passages and the
    offset to carry on from when more matches follow."""
    phrase = phrase.strip()
    if not phrase:
        return '', None
    pad = around + len(phrase)
    pos = start
    found: list[str] = []
    while True:
        lead = min(pad, pos)
        text = _read_text(path, FIND_CHUNK + lead + pad, pos - lead)
        if not text:
            return '\n\n[…]\n\n'.join(found), None
        last = len(text) <= FIND_CHUNK + lead  # nothing after this chunk
        spans, next_at = _find_spans(text, phrase, around=around, most=most - len(found),
                                     limit=None if last else lead + FIND_CHUNK,
                                     begin=lead)  # the overlap before was searched already
        found += [text[a:b].strip() for a, b in spans]
        if next_at is not None:
            return '\n\n[…]\n\n'.join(found), pos - lead + next_at
        if last or len(found) >= most:
            more = None if last else pos + FIND_CHUNK
            return '\n\n[…]\n\n'.join(found), more
        pos += FIND_CHUNK


def section_of(text: str, heading: str) -> str:
    """The text under the markdown heading that best matches ``heading``."""
    wanted = heading.strip().lower().lstrip('#').strip()
    rows = list(re.finditer(r'(?m)^(#{1,6})\s+(.+?)\s*$', text))
    for i, row in enumerate(rows):
        if wanted and wanted in row.group(2).strip().lower():
            level = len(row.group(1))
            end = len(text)
            for later in rows[i + 1:]:
                if len(later.group(1)) <= level:
                    end = later.start()
                    break
            return text[row.start():end].strip()
    return ''


def _heading_at(path: str, heading: str) -> int | None:
    """Where the first heading matching ``heading`` starts in the file (chars)."""
    wanted = heading.strip().lower().lstrip('#').strip()
    if not wanted:
        return None
    pos = 0
    try:
        with open(path, encoding='utf-8', errors='replace') as handle:
            for line in handle:
                m = re.match(r'^(#{1,6})\s+(.+?)\s*$', line)
                if m and wanted in m.group(2).strip().lower():
                    return pos
                pos += len(line)
    except OSError:
        return None
    return None


def _all_headings(path: str) -> list[str]:
    heads: list[str] = []
    try:
        with open(path, encoding='utf-8', errors='replace') as handle:
            for line in handle:
                m = re.match(r'^(#{1,6})\s+(.+?)\s*$', line)
                if m:
                    heads.append(m.group(2).strip())
                    if len(heads) >= 30:
                        break
    except OSError:
        return heads
    return heads


def _headings(text: str) -> list[str]:
    return [m.group(2).strip() for m in re.finditer(r'(?m)^(#{1,6})\s+(.+?)\s*$', text)][:30]


async def read_result(user_key: str, swarm_id: str, name: str, *, file: str = '', offset: int = 0,
                      find: str = '', section: str = '') -> str:
    """A worker's full result (or another file it left), a page at a time;
    with ``find`` only the passages around a phrase, with ``section`` one
    heading's text, so the lead reads only what it needs."""
    swarm = await get_swarm(user_key, swarm_id)
    worker = await find_worker(swarm_id, name) if swarm is not None else None
    if swarm is None or worker is None:
        raise SwarmError('worker_not_found', f'No worker called "{name}" in that swarm.')
    folder = worker_folder(swarm, worker).resolve()
    if file:
        target = (folder / file).resolve()
        if folder not in target.parents or not target.is_file():
            raise SwarmError('file_not_found', f'"{file}" is not one of the files of "{worker.name}".')
    else:
        if worker.status != 'done' or not worker.result_path:
            state = worker.error or worker.status
            raise SwarmError('no_result', f'"{worker.name}" has no result yet ({state}).')
        target = Path(worker.result_path)
    offset = max(0, int(offset or 0))
    if find:
        part, more_at = await asyncio.to_thread(_find_in_file, str(target), find, offset)
        if part:
            part = part[:RESULT_READ_CHARS]
            if more_at is not None:
                part += f'\n\n(more matches follow: ask again with the same find and offset {more_at})'
            return part
        heads = _headings(await asyncio.to_thread(_read_text, str(target), RESULT_READ_CHARS * 4, 0))
        where = f' after offset {offset}' if offset else ''
        return (f'The result of "{worker.name}" has no "{find}"{where}.'
                + (f' Its headings: {"; ".join(heads)}.' if heads else ''))
    if section:
        at = await asyncio.to_thread(_heading_at, str(target), section)
        if at is None:
            heads = await asyncio.to_thread(_all_headings, str(target))
            return (f'The result of "{worker.name}" has no heading like "{section}".'
                    + (f' Its headings: {"; ".join(heads)}.' if heads else ''))
        window = await asyncio.to_thread(_read_text, str(target), offset + RESULT_READ_CHARS + 1, at)
        whole = section_of(window, section)
        # The section reaches the end of what was read: it may go on.
        open_end = len(whole) >= len(window.rstrip()) and len(window) > offset + RESULT_READ_CHARS
        part = whole[offset:offset + RESULT_READ_CHARS]
        if len(whole) > offset + RESULT_READ_CHARS or open_end:
            part += (f'\n\n(more of this section follows: ask again with the same section '
                     f'and offset {offset + RESULT_READ_CHARS})')
        return part
    text = await asyncio.to_thread(_read_text, str(target), RESULT_READ_CHARS + 1, offset)
    if not text and offset == 0:
        raise SwarmError('no_result', f'The result of "{worker.name}" could not be read.')
    more = len(text) > RESULT_READ_CHARS
    text = text[:RESULT_READ_CHARS]
    files = await asyncio.to_thread(_list_files, folder)
    tail = []
    if more:
        tail.append(f'(more follows: ask again with offset {offset + RESULT_READ_CHARS})')
    if files and not file:
        tail.append('Other files it left: ' + ', '.join(files[:20]))
    return text + ('\n\n' + '\n'.join(tail) if tail else '')


def _list_files(folder: Path) -> list[str]:
    try:
        return sorted(str(p.relative_to(folder)).replace('\\', '/') for p in folder.rglob('*')
                      if p.is_file() and p.name != 'result.md')
    except OSError:
        return []


async def merge_worker(user_key: str, swarm_id: str, name: str) -> tuple[bool, str]:
    """Bring a worker's changes from its own copy into the project."""
    swarm = await get_swarm(user_key, swarm_id)
    worker = await find_worker(swarm_id, name) if swarm is not None else None
    if swarm is None or worker is None:
        raise SwarmError('worker_not_found', f'No worker called "{name}" in that swarm.')
    live = _LIVE.get(str(swarm_id))
    if worker.branch_state == 'pending' or (live is not None and worker.name in live.committing):
        raise SwarmError('worker_busy', f'"{worker.name}"\'s changes are still being saved to its branch. '
                                        'Merge in a moment.')
    # Same lock as cleanup and a worker asked for more: its copy is never
    # merged away under a turn that is using it.
    async with _tidy_lock(str(swarm_id)):
        worker = await SwarmWorker.get(str(worker.id)) or worker
        tree = dict(worker.worktree or {})
        if not tree:
            raise SwarmError('nothing_to_merge', f'"{worker.name}" worked in the shared folders; there is nothing to merge.')
        if tree.get('merged'):
            return True, 'Already merged.'
        if worker.status not in ENDED:
            raise SwarmError('worker_busy', f'"{worker.name}" is still working. Merge when it has finished.')
        ok, message = await asyncio.to_thread(worktrees.merge, tree)
        if ok:
            await asyncio.to_thread(worktrees.remove, tree)
            # The branch is gone with the copy: a later turn starts afresh.
            tree.update({'merged': True, 'removed': True, 'kept_branch': False, 'tip': ''})
            await SwarmWorker.update_one({'id': worker.id}, {'worktree': tree})
    return ok, message


async def discard_copies(user_key: str, swarm_id: str) -> int:
    """Remove the unmerged copies a swarm's workers left."""
    swarm = await get_swarm(user_key, swarm_id)
    if swarm is None:
        raise SwarmError('swarm_not_found', 'No such swarm.')
    count = 0
    async with _tidy_lock(str(swarm_id)):
        for listed in await workers_of(str(swarm_id)):
            worker = await SwarmWorker.get(str(listed.id))
            tree = dict((worker.worktree if worker else None) or {})
            if worker is None or not tree or tree.get('merged') or tree.get('dropped') or worker.status not in ENDED:
                continue
            await asyncio.to_thread(worktrees.remove, tree)
            await SwarmWorker.update_one({'id': worker.id}, {'worktree': {
                **tree, 'removed': True, 'kept_branch': False, 'dropped': True, 'changed': [], 'tip': ''}})
            count += 1
    return count


# ---------------------------------------------------------------------------
# For pages and tools
# ---------------------------------------------------------------------------

def public_worker(worker: SwarmWorker, live: _Live | None = None, *, full_brief: bool = False) -> dict[str, Any]:
    tree = worker.worktree or {}
    run = live.runs.get(worker.name) if live else None
    return {
        'id': str(worker.id), 'name': worker.name, 'role': worker.role,
        'agent_id': worker.agent_id, 'agent_name': worker.agent_name,
        'model': (worker.model or {}).get('model') or '',
        'provider': (worker.model or {}).get('provider') or '',
        # How its model was chosen: lead, person, settings, agent_page, auto, or rules (its agent's provider is kept off).
        'model_picked': (worker.model or {}).get('picked') or '',
        # Its agent's coding CLI could not run here: it worked on this model instead.
        'instead_of': (worker.model or {}).get('instead_of') or '',
        # The model picked for it failed at once: it ran on its agent's own model.
        'fallback': (worker.model or {}).get('fallback') or '',
        'effort': worker.effort, 'kind': worker.kind, 'temporary': worker.temporary,
        'instructions': worker.instructions if full_brief else worker.instructions[:300],
        'tools': list(worker.tools or []), 'max_tokens': worker.max_tokens,
        'cost': round(live.cost.get(worker.name, worker.cost) if live else worker.cost, 4),
        # 1: warned near its cap (asked to wrap up); 2: stopped at it (result cut short).
        'capped': _cap_state(worker, live),
        'cap_warned': _cap_state(worker, live) == 1,
        'cut_short': _cap_state(worker, live) >= 2 or bool(worker.cut_short),
        # Why its result is only partial (written up after its time limit or cap).
        'partial_because': worker.cut_short,
        # 'pending': its changes are still being committed; 'failed': they could not be.
        'branch_state': worker.branch_state,
        'stopped_partial': worker.stopped_partial,
        # A plan's card edits the job, so it gets all of it, not a preview.
        'brief': worker.brief if full_brief else worker.brief[:600], 'depends_on': list(worker.depends_on or []),
        'may_edit': worker.may_edit, 'status': worker.status,
        'stalled': bool(worker.stalled) and worker.status == 'running',
        'chat_id': worker.chat_id, 'summary': worker.summary, 'error': worker.error,
        'tokens': live.raw.get(worker.name, worker.tokens) if live else worker.tokens,
        'review': (worker.review or {}).get('verdict') or '',
        'review_notes': (worker.review or {}).get('notes') or '',
        'changed': len(tree.get('changed') or []), 'branch': tree.get('branch') or '',
        'merged': bool(tree.get('merged')), 'added_by': worker.added_by,
        'last_step': _last_step(run),
        'started_at': worker.started_at, 'finished_at': worker.finished_at,
    }


async def _save_cap(swarm_id: str, name: str, state: int) -> None:
    """Keep the cap state at once, so a restart still knows it was warned or stopped."""
    try:
        await SwarmWorker.update_one({'swarm_id': swarm_id, 'name': name}, {'capped': state})
    except Exception:
        logger.debug('Could not save the cap state of %s', name, exc_info=True)


def _cap_state(worker: SwarmWorker, live: _Live | None) -> int:
    saved = int(worker.capped or 0)
    return max(saved, live.capped.get(worker.name, 0)) if live is not None else saved


def _last_step(run: Any) -> str:
    """What a running worker is doing, from its newest tool call."""
    for event in reversed(getattr(run, 'events', None) or []):
        if event.get('type') == 'tool' and event.get('tool_name'):
            return str(event['tool_name'])[:60]
    return ''


# A worker has a sandbox desktop only once it is working: a planned or queued
# part hasn't started, so no screen belongs to its job yet.
_ON_SCREEN = ('running', 'reviewing')


async def _worker_desktops(swarm: SwarmRun, workers: list[SwarmWorker]) -> dict[str, str]:
    """The sandbox desktop each working worker's turns use, by worker name.

    The same rule the engine follows (projects/context.py sandbox_identity):
    a project on one shared sandbox works on the project's desktop, any other
    worker on its own agent's. A worker on the lead's paired PC has
    no sandbox desktop."""
    if swarm.status != 'running' or not any(w.status in _ON_SCREEN for w in workers):
        return {}
    from cognitrix.computer.sandbox import desktop_name

    target = dict(swarm.target or {})
    project_id = swarm.project_id or str(target.get('project_id') or '')
    shared = ''
    if project_id:
        try:
            from cognitrix.projects.store import project_of

            project = await project_of(swarm.user_id, project_id)
            if project is not None and str(project.computer or '') == 'sandbox':
                shared = desktop_name(f'project-{project_id}')
        except Exception:
            logger.debug('Could not read the project of swarm %s', swarm.id, exc_info=True)
    out: dict[str, str] = {}
    for worker in workers:
        if worker.status not in _ON_SCREEN:
            continue
        if target.get('computer'):
            continue
        out[worker.name] = shared or desktop_name(worker.agent_id or swarm.agent_id)
    return out


async def public_swarm(swarm: SwarmRun) -> dict[str, Any]:
    workers = await workers_of(str(swarm.id))
    live = _LIVE.get(str(swarm.id))
    desktops = await _worker_desktops(swarm, workers)
    return {
        'id': str(swarm.id), 'session_id': swarm.session_id, 'agent_id': swarm.agent_id,
        'agent_name': swarm.agent_name, 'title': swarm.title, 'mode': swarm.mode, 'status': swarm.status,
        'stop_reason': swarm.stop_reason, 'review': swarm.review,
        'limits': dict(swarm.limits or {}), 'judge': dict(swarm.judge or {}),
        'ledger': ledger(swarm, workers), 'task_id': swarm.task_id, 'run_id': swarm.run_id,
        'started_at': swarm.started_at, 'finished_at': swarm.finished_at,
        'workers': [{**public_worker(w, live, full_brief=swarm.status == 'planned'),
                     'desktop': desktops.get(w.name, ''),
                     **({'cli_note': await _plan_note(swarm, w)} if swarm.status == 'planned' else {})}
                    for w in workers],
        'project_id': swarm.project_id,
        'team': await _team_choices(swarm) if swarm.status == 'planned' else [],
    }


OVERVIEW_ROWS = 200
"""Most swarms the Helpers page lists at once (newest first)."""


def _swarm_row(swarm: SwarmRun, workers: list[SwarmWorker]) -> dict[str, Any]:
    """One swarm as the Helpers page lists it: where it stands, without each
    worker's job and result (the page reads those when it is opened)."""
    live = _LIVE.get(str(swarm.id))
    return {
        'id': str(swarm.id), 'title': swarm.title, 'status': swarm.status, 'mode': swarm.mode,
        'agent_id': swarm.agent_id, 'agent_name': swarm.agent_name, 'stop_reason': swarm.stop_reason,
        'session_id': swarm.session_id, 'task_id': swarm.task_id, 'run_id': swarm.run_id,
        'project_id': swarm.project_id, 'review': swarm.review,
        'limits': dict(swarm.limits or {}), 'ledger': ledger(swarm, workers),
        'started_at': swarm.started_at, 'finished_at': swarm.finished_at,
        # A dot per worker, in order, for the row's strip.
        'workers': [{'name': w.name, 'status': w.status,
                     'stalled': bool(w.stalled) and w.status == 'running',
                     'last_step': _last_step(live.runs.get(w.name)) if live and w.status == 'running' else ''}
                    for w in workers],
    }


_ACTIVE = ('running', 'planned', 'starting')
_IN_BATCH = 200
"""Swarm ids per ``$in`` read of their workers (well under SQLite's bound-variable limit)."""


def _when(swarm: SwarmRun) -> str:
    """When a swarm is ordered by: its start, else when it was written (a plan not started yet)."""
    if swarm.started_at:
        return str(swarm.started_at)
    created = getattr(swarm, 'created_at', None)
    return created.isoformat() if isinstance(created, datetime) else str(created or '')


async def overview(user_key: str) -> dict[str, Any]:
    """Every swarm of one person, for the Helpers page: the newest
    ``OVERVIEW_ROWS`` (all running, planned and starting ones always), with
    what is working right now against the person's limits.

    Reads: the active swarms, the newest others up to the row limit, a count
    of all (drafts left out), and the workers of the shown swarms only (one
    ``$in`` read per ``_IN_BATCH`` swarms). Nothing reads all of a person's
    swarms or workers."""
    me = str(user_key)
    active = await SwarmRun.find({'user_id': me, 'status': {'$in': list(_ACTIVE)}}) or []
    room = max(0, OVERVIEW_ROWS - len(active))
    rest: list[SwarmRun] = []
    if room:
        rest = await SwarmRun.find({'user_id': me, 'status': {'$nin': [*_ACTIVE, 'drafting']}},
                                   sort=[('started_at', -1), ('created_at', -1)], limit=room) or []
    total = await SwarmRun.count({'user_id': me, 'status': {'$ne': 'drafting'}})
    shown = sorted([*active, *rest], key=_when, reverse=True)
    ids = [str(s.id) for s in shown]
    by_swarm: dict[str, list[SwarmWorker]] = {}
    for i in range(0, len(ids), _IN_BATCH):
        for w in await SwarmWorker.find({'user_id': me, 'swarm_id': {'$in': ids[i:i + _IN_BATCH]}}) or []:
            by_swarm.setdefault(str(w.swarm_id), []).append(w)
    rows, working, waiting = [], running_workers(me), 0
    for swarm in shown:
        workers = sorted(by_swarm.get(str(swarm.id), []), key=lambda w: w.position)
        row = _swarm_row(swarm, workers)
        rows.append(row)
        if swarm.status != 'running':
            continue
        live = _LIVE.get(str(swarm.id))
        if live is None:
            # Run by another process (or not picked up again yet): the saved states.
            working += row['ledger']['running']
            waiting += row['ledger']['queued']
        else:
            # As per_person counts them (running_workers): a worker whose turn is
            # being started still reads 'queued' in the database.
            waiting += sum(1 for w in workers if w.status == 'queued'
                           and w.name not in live.tasks and w.name not in live.runs)
    limits = effective_limits(await get_settings(me))
    return {
        'swarms': rows,
        'total': total,
        'now': {
            'running_swarms': sum(1 for r in rows if r['status'] == 'running'),
            'planned_swarms': sum(1 for r in rows if r['status'] == 'planned'),
            'working': working, 'waiting': waiting,
            'tokens': sum(r['ledger']['tokens'] for r in rows if r['status'] == 'running'),
            'cost': round(sum(r['ledger']['cost'] for r in rows if r['status'] == 'running'), 4),
        },
        'limits': {'per_person': limits['per_person'], 'concurrency': limits['concurrency'],
                   'max_workers': limits['max_workers'], 'token_budget': limits['token_budget']},
    }


async def _plan_note(swarm: SwarmRun, worker: SwarmWorker) -> str:
    """A planned part whose agent's coding CLI can't run here says so on the card."""
    try:
        from cognitrix.agents.access import find_visible_agent

        agent = await find_visible_agent(swarm.user_id, agent_id=worker.agent_id or swarm.agent_id)
        return _stand_in_note(agent) if agent is not None else ''
    except Exception:
        logger.debug('Could not check the agent of %s', worker.name, exc_info=True)
        return ''


async def _team_choices(swarm: SwarmRun) -> list[dict[str, str]]:
    """Who a planned part can be given to, for the card's picker. Only a
    Project team's plan has a roster; other plans keep their agents."""
    if not swarm.project_id:
        return []
    try:
        team = await _plan_team(swarm)
    except Exception:
        logger.debug('Could not read the team of swarm %s', swarm.id, exc_info=True)
        team = []
    def choice(agent: Any, lead: bool) -> dict[str, str]:
        # What the card warns about when a part goes to this agent (it changes
        # files, or it only looks), so a reassigned part shows it too.
        return {'id': str(agent.id), 'name': str(agent.name or ''), 'lead': lead,
                'cli_note': _stand_in_note(agent), 'cli_note_look': _stand_in_note(agent, look_only=True)}

    out = [choice(a, str(a.id) == swarm.agent_id) for a in team]
    if swarm.agent_id and not any(c['lead'] for c in out):
        lead = await _lead_agent(swarm)
        out.insert(0, choice(lead, True) if lead is not None
                   else {'id': swarm.agent_id, 'name': swarm.agent_name, 'lead': True})
    return out


def board_text(swarm: SwarmRun, workers: list[SwarmWorker], *, me: str = '') -> str:
    """The board as the agents read it."""
    state = ledger(swarm, workers)
    live = _LIVE.get(str(swarm.id))
    lines = [f'Swarm "{swarm.title}" (swarm id {swarm.id}), {swarm.status}: {_ledger_line(state)}.']
    for w in workers:
        bits = [w.status + (' (stalled?)' if w.stalled and w.status == 'running' else '')]
        if w.role:
            bits.append(f'role {w.role}')
        if w.depends_on:
            bits.append('after ' + ', '.join(w.depends_on))
        step = _last_step(live.runs.get(w.name)) if live else ''
        if step and w.status == 'running':
            bits.append(f'last step: {step}')
        if w.status == 'failed' and w.error:
            bits.append(w.error[:160])
        cap_state = _cap_state(w, live)
        if w.cut_short or cap_state >= 2:
            bits.append(f'cut short at {w.cut_short}' if w.cut_short else 'cut short at token cap')
        elif cap_state == 1:
            bits.append('hit soft token cap')
        review = w.review or {}
        verdict = str(review.get('verdict') or '').strip().lower()
        review_notes = ' '.join(str(review.get('notes') or '').split())
        if verdict == 'failed':
            bits.append(f'review failed: {review_notes[:120]}' if review_notes else 'review failed')
        elif verdict == 'revise':
            bits.append(f'review: revise ({review_notes[:120]})' if review_notes else 'review: revise')
        elif verdict == 'pass':
            bits.append('reviewed: pass')
        mark = ' (you)' if me and w.name == me else ''
        lines.append(f'- {w.name}{mark}: {"; ".join(bits)}. Job: {w.brief[:160].strip()}')
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# After a restart
# ---------------------------------------------------------------------------

async def recover() -> int:
    """Pick up swarms that were running when the engine stopped: workers that
    were mid-turn carry on in their own chats, waiting ones start as usual.
    Returns how many swarms were picked up."""
    count = 0
    running = await SwarmRun.find({'status': 'running'}) or []
    if running:
        await _ensure_prices()  # what the picked up workers spend is counted in dollars too
    for swarm in running:
        swarm_id = str(swarm.id)
        if swarm_id in _LIVE:
            continue
        workers = await workers_of(swarm_id)
        if not swarm.session_id or swarm.run_id:
            # Inside a task run: the step is run again and starts a new swarm
            # that reuses what finished (see _reuse_finished).
            for worker in workers:
                if worker.status not in ENDED:
                    await _end_worker(worker, 'stopped', error='The engine restarted.')
            await SwarmRun.update_one({'id': swarm.id}, {
                'status': 'stopped', 'stop_reason': 'The engine restarted.', 'finished_at': now_iso()})
            continue
        lead = await _lead_agent(swarm)
        if lead is None:
            await SwarmRun.update_one({'id': swarm.id}, {
                'status': 'stopped', 'stop_reason': 'Its lead agent no longer exists.', 'finished_at': now_iso()})
            continue
        live = _LIVE[swarm_id] = _Live(swarm_id=swarm_id, user_key=swarm.user_id, lead=lead)
        for worker in workers:
            if worker.status == 'done' and worker.branch_state == 'pending':
                # Its result was saved but the app stopped before its changes
                # were committed: that is done now, before anything that
                # needs its branch starts.
                _spawn(_reconcile_branch(live, swarm, worker))
                continue
            if worker.status not in ('running', 'reviewing'):
                continue
            if out_of_tokens(None, worker):
                await _end_worker(worker, 'stopped', error='Stopped at its token cap.')
                continue
            resumed = bool(worker.chat_id) and await _continue_chat(
                live, swarm, worker,
                'The app restarted while you were working. Carry on with the job above from where you were '
                'and finish with your complete result (begin with "Summary:").')
            if not resumed:
                # It never got a chat: start it afresh.
                await SwarmWorker.update_one({'id': worker.id}, {'status': 'queued'})
        live.watchdog = _spawn(_watch(swarm_id))
        live.watchdog._swarm_watchdog = True  # type: ignore[attr-defined]
        await _advance(swarm_id)
        count += 1
    # Copies left by swarms that ended while the app was down go too.
    _spawn(sweep())
    return count
