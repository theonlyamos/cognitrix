"""Switch Model: an agent moves its own chat to a stronger or cheaper model.

Every agent has it (added per turn in sessions/base.py). The switch is the
same as the person picking a model in the chat box: it holds for the rest of
the chat, the chat box shows it, the person can change it back, and the
agent's saved model never changes (providers/chat_model.py).
"""
from __future__ import annotations

import logging
from typing import Any

from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome

logger = logging.getLogger('cognitrix.log')

SWITCH_MODEL_TOOL_CATEGORY = 'model'


async def _tell_chat_window(session: Any, agent: Any) -> None:
    """Move the chat box model picker to the chat's model."""
    from cognitrix.providers import chat_model
    from cognitrix.safety.approval_gate import web_turn_ctx

    ctx = web_turn_ctx.get(None) or {}
    emit = ctx.get('emit')
    # Only into this chat's own stream: a helper agent (Call Agent) has its own
    # chat but inherits its caller's stream, which would tag the event with the
    # caller's chat. Its picker reads the chat's model when it opens instead.
    if emit is None or str(ctx.get('session_id') or '') != str(getattr(session, 'id', '') or ''):
        return
    picked = chat_model.stored(session, agent)
    try:
        await emit({'type': 'chat_model', 'session_id': str(getattr(session, 'id', '') or ''),
                    'chat_model': picked})
    except Exception:  # noqa: BLE001 - the switch holds; the picker catches up on reopen
        logger.debug('Could not tell the chat window about the model switch', exc_info=True)


@tool(category=SWITCH_MODEL_TOOL_CATEGORY, retryable=False, max_attempts=1)
async def switch_model(model: str = '', reason: str = '', *, parent: Any | None = None):
    """Move this chat to another model: up to a stronger one for hard work, down to a cheaper, faster
    one for easy work, or back to your own model. Call it with no model to see what you can switch to.

    Use it by yourself, without asking, when the difficulty changes: a hard plan, tricky bug, deep
    analysis or careful review deserves a stronger model; simple look-ups, formatting, summaries and
    routine tool work go faster and cost less on a smaller one. Switch back down once the hard part
    is done. Don't switch for every small step.

    The switch holds for the rest of this chat (the person sees it in the chat box and can change
    it), and your saved model stays the same. Between API models it takes effect from your next
    step; to or from a coding agent CLI it takes effect from the next message.

    model: "provider/model" from the list (e.g. "anthropic/claude-opus-5-5"), or one word:
           "stronger", "cheaper" or "medium" to pick by size, "default" to go back to your own
           model. Empty: list the models you can switch to.
    reason: a few words on why, shown in the chat.

    Returns:
        str: The model the chat is on now, or the list of models you can switch to.
    """
    from cognitrix.providers import chat_model
    from cognitrix.providers.harness import is_harness
    from cognitrix.sessions.base import live_session

    agent = parent
    if agent is None or getattr(agent, 'llm', None) is None:
        return ToolOutcome.failure('no_agent', 'Switch Model only works inside an agent chat.')
    if chat_model.fixed.get():
        return ToolOutcome.failure('fixed_model', 'This turn has to stay on the model it started on '
                                                  '(an Arena match compares that model). Carry on with it.')
    session = live_session.get()
    now = chat_model.current(session, agent)
    if not str(model or '').strip():
        return ToolOutcome.success(chat_model.menu_text(agent, now))
    if session is None:
        return ToolOutcome.failure('no_chat', 'There is no chat to switch here.')
    target = chat_model.resolve(model, agent, now)
    if isinstance(target, str):
        return ToolOutcome.failure('cannot_use', target)
    own = (str(agent.llm.provider or '').lower(), str(agent.llm.model or ''))
    key = target or own
    if key == now:
        return ToolOutcome.success(f'Already on {key[0]}/{key[1]}.')
    if target is not None:
        from cognitrix.providers.base import build_turn_llm

        try:
            build_turn_llm(agent.llm, *target)
        except ValueError as exc:
            return ToolOutcome.failure('cannot_use', str(exc))
    else:
        why = chat_model.allowed_here(own[0]) or chat_model._budget_refusal(*own)
        if why:
            return ToolOutcome.failure('cannot_use', why)
    before = getattr(session, 'chat_model', None)
    chat_model.remember(session, agent, {'provider': key[0], 'model': key[1]} if target else None)
    # The first call on it shows the model works; if it fails, the chat goes back.
    chat_model.start_trial(session, before, key)
    await _tell_chat_window(session, agent)
    later = is_harness(now[0]) or is_harness(key[0])
    when = 'from the next message' if later else 'from your next step'
    back = '' if target is None else f' Switch back with model="default" (your own model is {own[0]}/{own[1]}).'
    why = f' ({reason.strip()})' if str(reason or '').strip() else ''
    logger.info('Agent %s switched chat %s from %s to %s%s', getattr(agent, 'name', ''),
                getattr(session, 'id', ''), now, key, why)
    trial = '' if later else ' If the first call on it fails, the chat goes back on its own and you are told.'
    return ToolOutcome.success(f'Switched this chat to {key[0]}/{key[1]}{why}, {when}.{trial}{back}')
