"""The model a chat runs on, picked by the person or by the agent itself.

The chat box model picker and the agent's Switch Model tool set the same
thing: ``Session.chat_model``, ``{'provider', 'model', 'agent_id'}`` for a
model other than the agent's own, ``{}`` once it was set back to the agent's
own, ``None`` when it was never set (older chats keep what the browser
remembered). Every turn follows it (``follow``, called before each model
call), so a switch holds in the chat app, a task step, a paired PC and the
next browser tab alike, and the agent's saved model never changes.

When it takes effect:
- between two API models: from the next model call, in the same turn;
- to, from or between coding agent CLIs: from the next turn (a CLI runs a
  whole turn by itself, and a CLI turn can't take over half a tool loop).
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger('cognitrix.log')

# Words an agent may use instead of a model name.
STRONGER = ('stronger', 'smarter', 'better', 'best', 'large', 'big', 'up', 'upgrade', 'higher')
CHEAPER = ('cheaper', 'cheap', 'faster', 'fast', 'small', 'smaller', 'lighter', 'down', 'downgrade', 'lower')
MIDDLE = ('medium', 'balanced', 'middle', 'all-round')
OWN = ('default', 'own', 'mine', 'agent', 'back', 'reset', 'original', 'usual')

def stored(session: Any, agent: Any) -> dict[str, str] | None:
    """The chat's model for ``agent``: {'provider', 'model'}, or None for the
    agent's own. A pick made for another agent (a teammate in a group chat)
    is not this agent's."""
    value = getattr(session, 'chat_model', None)
    if not isinstance(value, dict) or not value.get('provider') or not value.get('model'):
        return None
    owner = value.get('agent_id')
    if owner and str(owner) != str(getattr(agent, 'id', '') or ''):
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


def follow(session: Any, agent: Any, *, mid_turn: bool) -> None:
    """Point this turn's calls on the agent's own LLM at the chat's model.

    ``mid_turn``: a tool round already ran in this turn. A move to, from or
    between coding agent CLIs then waits for the next turn."""
    from cognitrix.providers.base import build_turn_llm, turn_llm_override

    llm = getattr(agent, 'llm', None)
    if llm is None or getattr(session, 'chat_model', None) is None:
        # Never set on this chat: whatever the message brought stays.
        return
    want = stored(session, agent)
    want_key = (want['provider'], want['model']) if want else None
    if want_key == _own(agent):
        want_key = None
    override = turn_llm_override.get()
    current = override[1] if override is not None and override[0] == llm.id else None
    cur_key = (str(current.provider or '').lower(), str(current.model or '')) if current is not None else None
    if cur_key == _own(agent):
        cur_key = None
    if want_key == cur_key:
        return
    if mid_turn:
        running = cur_key[0] if cur_key else _own(agent)[0]
        if _is_cli(running) or (want_key and _is_cli(want_key[0])):
            return
    try:
        picked = build_turn_llm(llm, *want_key) if want_key else None
    except ValueError:
        logger.info('The chat model %s can not be used now; staying on %s', want_key, cur_key or _own(agent))
        return
    turn_llm_override.set((llm.id, picked) if picked is not None else None)


# ── The menu the Switch Model tool offers ──


def _cli_ready(key: str) -> bool:
    try:
        from cognitrix.providers import harness

        return key in harness.installed()
    except Exception:  # noqa: BLE001 - no CLI here
        return False


def usable(provider: str, model: str = '') -> bool:
    """Whether a turn on this provider can run now (a key, a plan sign-in, an installed CLI)."""
    provider = str(provider or '').strip().lower()
    if _is_cli(provider):
        return _cli_ready(provider)
    if provider == 'ollama':
        from cognitrix.app_settings import get as app_setting

        return bool(app_setting('OLLAMA_BASE_URL'))
    from cognitrix.providers import catalog

    return catalog._usable(provider, model)


def current(session: Any, agent: Any) -> tuple[str, str]:
    """(provider, model) the chat is on now."""
    want = stored(session, agent) if session is not None else None
    if want:
        return want['provider'], want['model']
    from cognitrix.providers.base import effective_turn_llm

    llm = effective_turn_llm(getattr(agent, 'llm', None))
    if llm is None:
        return _own(agent)
    return str(llm.provider or '').lower(), str(llm.model or '')


def resolve(choice: str, agent: Any, now: tuple[str, str]) -> tuple[str, str] | None | str:
    """What ``choice`` names: (provider, model), None for the agent's own
    model, or a message saying why it can't be used."""
    from cognitrix.providers import catalog
    from cognitrix.providers.base import CHAT_MODEL_PROVIDERS
    from cognitrix.providers.harness import HARNESSES

    text = str(choice or '').strip()
    word = text.lower()
    if word in OWN:
        return None
    menu = catalog.menu(getattr(agent, 'llm', None))
    size = 'large' if word in STRONGER else 'small' if word in CHEAPER else 'medium' if word in MIDDLE else ''
    if size:
        others = [c for c in menu if (c.provider, c.model) != now]
        found = catalog.pick(others, size=size, prefer=now[0])
        if found is None:
            return f'No {size} model can be used now: no provider with a working key has one.'
        return found.provider, found.model
    head, _, tail = text.partition('/')
    provider = head.strip().lower()
    if tail and (provider in CHAT_MODEL_PROVIDERS or provider in HARNESSES):
        model = tail.strip()
    else:
        named = [c for c in menu if c.model == text or c.name == text]
        if not named:
            hint = catalog.close_matches(text, menu)
            return (f'"{text}" is not a model you can switch to.'
                    + (f' Did you mean {", ".join(hint)}?' if hint else '')
                    + ' Give it as provider/model, or call with no model to see the list.')
        provider, model = named[0].provider, named[0].model
    if not model:
        return 'Name the model too, as provider/model.'
    if not usable(provider, model):
        what = 'is not installed on this computer' if _is_cli(provider) else 'has no working key or sign-in here'
        return f'{provider} {what}, so its models can not be used. Pick one from the list.'
    return provider, model


def menu_text(agent: Any, now: tuple[str, str]) -> str:
    from cognitrix.providers import catalog
    from cognitrix.providers.harness import HARNESSES

    llm = getattr(agent, 'llm', None)
    lines = [f'Now on: {now[0]}/{now[1]}' + (' (your own model)' if now == _own(agent) else '')]
    if now != _own(agent):
        lines.append(f'Your own model: {_own(agent)[0]}/{_own(agent)[1]}')
    lines += ['', catalog.menu_text(catalog.menu(llm))]
    clis = [f'{key}/<model> ({spec.label}; models: {", ".join(spec.models[:4]) or "its default"})'
            for key, spec in HARNESSES.items() if _cli_ready(key)]
    if clis:
        lines += ['', 'Coding agent CLIs on this computer (they take over from the next message):', *clis]
    return '\n'.join(lines)
