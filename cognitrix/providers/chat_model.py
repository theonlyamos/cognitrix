"""The model a chat runs on, picked by the person or by the agent itself.

The chat box model picker and the agent's Switch Model tool set the same
thing: ``Session.chat_model``, ``{'provider', 'model', 'agent_id'}`` for a
model other than the agent's own, ``{}`` once it was set back to the agent's
own, ``None`` when it was never set (older chats keep what the browser
remembered). Every turn follows it (``follow``: at the start of a turn and
after each tool round, before the history is compacted and the next prompt
is built), so a switch holds in the chat app, a task step, a paired PC and
the next browser tab alike, and the agent's saved model never changes.

When it takes effect:
- between two API models: from the next model call, in the same turn;
- to, from or between coding agent CLIs: from the next turn (a CLI runs a
  whole turn by itself, and a CLI turn can't take over half a tool loop).

What a turn may follow is checked again when it runs, for the caller doing
the turn: a swarm worker stays on the providers the person allows workers,
a guest's or look-only turn never moves to a coding agent CLI, and a turn
pinned to a model (a held message sent again at a plan reset) keeps it.
"""
from __future__ import annotations

import contextvars
import logging
from typing import Any

logger = logging.getLogger('cognitrix.log')

# Words an agent may use instead of a model name.
STRONGER = ('stronger', 'smarter', 'better', 'best', 'large', 'big', 'up', 'upgrade', 'higher')
CHEAPER = ('cheaper', 'cheap', 'faster', 'fast', 'small', 'smaller', 'lighter', 'down', 'downgrade', 'lower')
MIDDLE = ('medium', 'balanced', 'middle', 'all-round')
OWN = ('default', 'own', 'mine', 'agent', 'back', 'reset', 'original', 'usual')
_SIZE_RANK = {'small': 0, 'medium': 1, 'large': 2}

# Set by a caller that runs a turn on one model on purpose (the held-message
# retry in usage/harness_limits.py): the chat's model doesn't replace it.
pinned: contextvars.ContextVar[bool] = contextvars.ContextVar('chat_model_pinned', default=False)

# Set by a caller whose turn must stay on the model it started on (an Arena
# contender, arena/service.py): the chat's model is not followed, and Switch
# Model is neither offered nor carried out, so the answer is that model's own.
fixed: contextvars.ContextVar[bool] = contextvars.ContextVar('chat_model_fixed', default=False)

_TRIAL = '_chat_model_trial'


def stored(session: Any, agent: Any) -> dict[str, str] | None:
    """The chat's model for ``agent``: {'provider', 'model'}, or None for the
    agent's own. A pick saved for another agent doesn't count, unless the
    chat itself now belongs to this agent (paired devices merge starter
    agents and rename the chat's agent, not the pick's)."""
    value = getattr(session, 'chat_model', None)
    if not isinstance(value, dict) or not value.get('provider') or not value.get('model'):
        return None
    me = str(getattr(agent, 'id', '') or '')
    owner = str(value.get('agent_id') or '')
    if owner and owner != me and str(getattr(session, 'agent_id', '') or '') != me:
        return None
    return {'provider': str(value['provider']).strip().lower(), 'model': str(value['model']).strip()}


def _own(agent: Any) -> tuple[str, str]:
    llm = getattr(agent, 'llm', None)
    return (str(getattr(llm, 'provider', '') or '').lower(), str(getattr(llm, 'model', '') or ''))


def remember(session: Any, agent: Any, picked: dict[str, Any] | None) -> bool:
    """Save ``picked`` ({'provider', 'model'} or None/{} for the agent's own)
    as the chat's model. True when the chat's model changed."""
    before = stored(session, agent)
    if picked and picked.get('provider') and picked.get('model'):
        after = {'provider': str(picked['provider']).strip().lower(), 'model': str(picked['model']).strip()}
        if (after['provider'], after['model']) == _own(agent):
            after = None
    else:
        after = None
    session.chat_model = {**after, 'agent_id': str(getattr(agent, 'id', '') or '')} if after else {}
    return before != after


def _is_cli(provider: str) -> bool:
    from cognitrix.providers.harness import is_harness

    return bool(provider) and is_harness(provider)


def _restricted_turn() -> bool:
    """A guest's turn in a shared chat, or a look-only run: a coding agent CLI
    can't be held to those limits, so these turns never move to one."""
    try:
        from cognitrix.safety.permissions import guest_run, read_only_run

        return bool(guest_run.get() or read_only_run.get())
    except Exception:  # noqa: BLE001 - no permission layer: nothing to hold
        return False


def _worker_rules() -> dict[str, Any] | None:
    from cognitrix.providers import backup

    return backup.worker_rules.get()


def allowed_here(provider: str) -> str:
    """'' when this turn's caller may run on ``provider``, else why not."""
    from cognitrix.providers import catalog

    rules = _worker_rules()
    if rules and not catalog.allowed(provider, rules):
        return f'The settings keep swarm workers off {provider}.'
    if _is_cli(provider) and _restricted_turn():
        return 'This turn only has limited access, and a coding agent CLI can not be held to it.'
    return ''


def follow(session: Any, agent: Any, *, mid_turn: bool) -> bool:
    """Point this turn's calls on the agent's own LLM at the chat's model.
    True when the model changed.

    ``mid_turn``: a tool round already ran in this turn. A move to, from or
    between coding agent CLIs then waits for the next turn."""
    from cognitrix.providers.base import build_turn_llm, turn_llm_override

    llm = getattr(agent, 'llm', None)
    if fixed.get():
        return False
    if llm is None or getattr(session, 'chat_model', None) is None:
        # Never set on this chat: whatever the message brought stays.
        return False
    if pinned.get():
        # This turn runs on the model it was pinned to, until the chat's model
        # changes during it (the agent's own Switch Model).
        seen = session.__dict__.setdefault('_chat_model_pinned_at', dict(session.chat_model))
        if session.chat_model == seen:
            return False
    own = _own(agent)
    want = stored(session, agent)
    want_key = (want['provider'], want['model']) if want else None
    if want_key == own:
        want_key = None
    override = turn_llm_override.get()
    current = override[1] if override is not None and override[0] == llm.id else None
    cur_key = (str(current.provider or '').lower(), str(current.model or '')) if current is not None else None
    if cur_key == own:
        cur_key = None
    if want_key == cur_key:
        return False
    running = cur_key or own
    going = want_key or own
    if mid_turn and (_is_cli(running[0]) or _is_cli(going[0])):
        return False
    if want_key and allowed_here(want_key[0]):
        logger.info('Not following the chat model %s in this turn: %s', want_key, allowed_here(want_key[0]))
        return False
    try:
        picked = build_turn_llm(llm, *want_key) if want_key else None
    except ValueError:
        logger.info('The chat model %s can not be used now; staying on %s', want_key, running)
        return False
    turn_llm_override.set((llm.id, picked) if picked is not None else None)
    return True


# ── A switch on trial: the first call on a new model shows it works ──


def start_trial(session: Any, before: Any, to: tuple[str, str]) -> None:
    session.__dict__[_TRIAL] = {'before': before, 'to': to}


def _overridden_llm(agent: Any) -> Any:
    from cognitrix.providers.base import turn_llm_override

    llm = getattr(agent, 'llm', None)
    if llm is None:
        return None
    override = turn_llm_override.get()
    if override is not None and override[0] == getattr(llm, 'id', None):
        return override[1]
    return llm


def running(agent: Any) -> tuple[str, str]:
    """(provider, model) a call on the agent's own LLM reaches right now."""
    llm = _overridden_llm(agent)
    return (str(getattr(llm, 'provider', '') or '').lower(), str(getattr(llm, 'model', '') or ''))


def end_trial(session: Any, agent: Any, called: tuple[str, str], failed: bool) -> str:
    """After a model call on ``called``: a switch whose first call failed goes
    back to the model before it. Returns a note for the agent when it did."""
    trial = session.__dict__.pop(_TRIAL, None)
    if not trial:
        return ''
    if tuple(called) != tuple(trial['to']):
        if not failed:
            session.__dict__[_TRIAL] = trial  # not reached yet (a CLI waits for the next message)
        return ''
    if not failed:
        return ''
    # Never set before: the agent's own model ({}), not "never set", which
    # would leave this turn on the failed model.
    session.chat_model = trial['before'] if trial['before'] is not None else {}
    follow(session, agent, mid_turn=False)
    back = current(session, agent)
    return (f'[System: the call on {trial["to"][0]}/{trial["to"][1]} failed, so this chat went back to '
            f'{back[0]}/{back[1]}. Pick another model from Switch Model\'s list, or carry on.]')


# ── The menu the Switch Model tool offers ──


def _cli_ready(key: str, model: str = '') -> bool:
    """Installed here, and this server lets CLIs run (the desktop app, the
    command line, a person's own computer)."""
    try:
        from cognitrix.providers import harness
        from cognitrix.tools.utils import host_clis_allowed
        from cognitrix.usage import harness_limits

        if not host_clis_allowed():
            return False
        if key not in harness.installed():
            return False
        if model and harness_limits.blocking(key, model).get('blocked'):
            return False
        return True
    except Exception:  # noqa: BLE001 - no CLI here
        return False


def _caller() -> str:
    from cognitrix.tools.utils import current_execution_context

    return str(getattr(current_execution_context(), 'user_id', '') or '')


def usable(provider: str, model: str = '', agent: Any = None) -> bool:
    """Whether this caller's turn on this provider can run now: the agent's
    own provider (its own key and endpoint), a key or plan sign-in this
    caller may use, an installed CLI on a computer that runs them."""
    provider = str(provider or '').strip().lower()
    if _is_cli(provider):
        return _cli_ready(provider, model)
    if agent is not None and provider == _own(agent)[0]:
        return True
    if provider == 'ollama':
        from cognitrix.app_settings import get as app_setting

        return bool(app_setting('OLLAMA_BASE_URL'))
    if provider == 'chatgpt':
        try:
            from cognitrix.providers import chatgpt_plan

            if not chatgpt_plan.status().get('signed_in'):
                return False
            chatgpt_plan.check_owner(_caller() or None)
            return True
        except Exception:  # noqa: BLE001 - not signed in, or someone else's plan
            return False
    from cognitrix.providers import catalog

    return catalog._usable(provider, model)


def _budget_refusal(provider: str, model: str) -> str:
    """Why a task's cost cap can't run this model ('' when it can)."""
    if _is_cli(provider):
        # Plan-included CLI harnesses resolve via estimated pricing or $0 plan
        # fallback in BudgetLedger.price_for; never spuriously block switching.
        return ''
    try:
        from cognitrix.tasks.accounting import current_task_accounting
        from cognitrix.tasks.budget import UnknownModelPricing
    except Exception:  # noqa: BLE001 - no task runtime
        return ''
    accounting = current_task_accounting()
    if accounting is None:
        return ''
    try:
        accounting.ledger.price_for(provider, model)
    except UnknownModelPricing:
        return (f'This task has a cost limit and {provider}/{model} has no known price, '
                'so the task could not count what it spends. Pick a priced model.')
    except Exception:  # noqa: BLE001 - checked again at the call
        return ''
    return ''


def refusal(provider: str, model: str, agent: Any) -> str:
    """'' when this caller's turn can switch to provider/model, else why not."""
    why = allowed_here(provider)
    if why:
        return why
    if not usable(provider, model, agent):
        if _is_cli(provider):
            return f'{provider} is not installed here, or this server does not run coding agent CLIs.'
        return f'{provider} has no working key or sign-in you can use here, so its models can not be used.'
    return _budget_refusal(provider, model)


def current(session: Any, agent: Any) -> tuple[str, str]:
    """(provider, model) the chat is on now."""
    want = stored(session, agent) if session is not None else None
    if want:
        return want['provider'], want['model']
    llm = _overridden_llm(agent)
    if llm is None:
        return _own(agent)
    return str(llm.provider or '').lower(), str(llm.model or '')


def menu(agent: Any) -> list[Any]:
    """The models this caller's turn can switch to (catalog rows, the
    agent's own provider included even when only the agent has its key)."""
    from cognitrix.providers import catalog

    rules = _worker_rules()
    llm = getattr(agent, 'llm', None)
    rows = catalog.menu(llm, rules=rules)
    seen = {(c.provider, c.model) for c in rows}
    prices = catalog._prices()
    own = _own(agent)[0]
    if not rules or catalog.allowed(own, rules):
        rows += [catalog._choice(n, prices) for n in catalog.NOTES
                 if n.provider == own and (n.provider, n.model) not in seen]
    return [c for c in rows if not refusal(c.provider, c.model, agent)]


def _cost(choice: Any) -> float:
    from cognitrix.providers import catalog

    return catalog._cost_rank(choice)


def _by_size(word: str, agent: Any, now: tuple[str, str]) -> tuple[str, str] | str:
    """A model up or down from ``now``, never the other way."""
    from cognitrix.providers import catalog

    all_rows = menu(agent)
    rows = [c for c in all_rows if (c.provider, c.model) != now and c.notes]
    note = catalog.note_for(*now)
    if word in MIDDLE:
        found = catalog.pick([c for c in rows if c.size == 'medium'], size='medium', prefer=now[0])
        return (found.provider, found.model) if found else 'No medium model can be used now.'
    here = next((c for c in all_rows if (c.provider, c.model) == now), None)
    if here is None:
        here = next((c for c in catalog.menu(None) if (c.provider, c.model) == now), None)
    rank = _SIZE_RANK.get(note.size, 1) if note else None
    if word in STRONGER:
        pool = [c for c in rows if rank is None or _SIZE_RANK.get(c.size, 1) > rank]
        found = catalog.pick(pool, size='large', prefer=now[0])
        if found is None:
            return f'{now[0]}/{now[1]} is already the strongest model you can switch to.'
    else:
        pool = [c for c in rows if rank is None or _SIZE_RANK.get(c.size, 1) < rank]
        if here is not None and here.price_in is not None and _cost(here) > 0:
            pool = [c for c in pool if c.price_in is None or _cost(c) < _cost(here)]
        found = catalog.pick(pool, size='small', prefer=now[0])
        if found is None:
            return f'{now[0]}/{now[1]} is already the cheapest model you can switch to.'
    return found.provider, found.model


def resolve(choice: str, agent: Any, now: tuple[str, str]) -> tuple[str, str] | None | str:
    """What ``choice`` names: (provider, model), None for the agent's own
    model, or a message saying why it can't be used."""
    from cognitrix.providers import catalog
    from cognitrix.providers.base import CHAT_MODEL_PROVIDERS
    from cognitrix.providers.harness import is_harness

    text = str(choice or '').strip()
    word = text.lower()
    if word in OWN:
        return None
    if word in STRONGER or word in CHEAPER or word in MIDDLE:
        return _by_size(word, agent, now)
    head, _, tail = text.partition('/')
    provider = head.strip().lower()
    if tail and (provider in CHAT_MODEL_PROVIDERS or is_harness(provider)):
        model = tail.strip()
    else:
        rows = menu(agent)
        named = [c for c in rows if c.model == text or c.name == text]
        if not named:
            hint = catalog.close_matches(text, rows)
            return (f'"{text}" is not a model you can switch to.'
                    + (f' Did you mean {", ".join(hint)}?' if hint else '')
                    + ' Give it as provider/model, or call with no model to see the list.')
        provider, model = named[0].provider, named[0].model
    if not model:
        return 'Name the model too, as provider/model.'
    why = refusal(provider, model, agent)
    return why or (provider, model)


def menu_text(agent: Any, now: tuple[str, str]) -> str:
    from cognitrix.providers import catalog
    from cognitrix.providers.harness import all_harnesses

    own = _own(agent)
    lines = [f'Now on: {now[0]}/{now[1]}' + (' (your own model)' if now == own else '')]
    if now != own:
        lines.append(f'Your own model: {own[0]}/{own[1]}')
    lines += ['', catalog.menu_text(menu(agent))]
    extra = []
    if not refusal('chatgpt', '', agent):
        extra.append('chatgpt/<model> (the person\'s ChatGPT plan, e.g. chatgpt/gpt-6.2-sol)')
    if not refusal('ollama', '', agent):
        extra.append('ollama/<model> (a model on this Ollama server)')
    if extra:
        lines += ['', 'Also:', *extra]
    clis = [f'{key}/<model> ({spec.label}; models: {", ".join(spec.models[:4]) or "its default"})'
            for key, spec in all_harnesses().items() if not refusal(key, '', agent)]
    if clis:
        lines += ['', 'Coding agent CLIs (they take over from the next message):', *clis]
    return '\n'.join(lines)
