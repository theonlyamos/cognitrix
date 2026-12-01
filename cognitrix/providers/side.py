"""Side work on a small model.

Naming a chat, pulling facts out of pasted text, grading "done when", tidying
memory and routine check-ins don't need the model an agent thinks with. Each
provider has a small model that does them for a fraction of the price;
``side_llm`` gives a copy of an agent's model switched to it.

Settings, Models and keys: "Use a small model for side work" (on by default)
and "Small model" (``provider:model``) to name one model for all of it. A copy
remembers which model it stands in for (``side_for``), so the Usage page can
say what the switch saved.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger('cognitrix.log')

SMALL_MODELS = {
    'anthropic': 'claude-haiku-5-5',
    'openai': 'gpt-5.4-mini',
    'google': 'gemini-3.5-flash-lite',
    'openrouter': 'google/gemini-3.5-flash-lite',
    'groq': 'openai/gpt-oss-20b',
}


def enabled() -> bool:
    from cognitrix import app_settings

    return app_settings.get_bool('COGNITRIX_SIDE_MODELS', True)


def small_model(provider: str) -> str:
    """The small model of ``provider`` ('' when it has none or side models are off)."""
    return SMALL_MODELS.get(str(provider or '').lower(), '') if enabled() else ''


def side_llm(llm: Any) -> Any:
    """``llm`` for side work: the named small model, else its provider's own.
    The same object comes back when there is nothing smaller to use."""
    if llm is None or not enabled():
        return llm
    from cognitrix import app_settings
    from cognitrix.providers.backup import _usable, parse_choice
    from cognitrix.providers.harness import is_harness

    provider = str(getattr(llm, 'provider', '') or '').lower()
    if is_harness(provider) or getattr(llm, 'side_for', ''):
        return llm
    original = f'{provider}/{llm.model}'
    named_provider, named_model = parse_choice(app_settings.get('COGNITRIX_SIDE_MODEL', ''))
    try:
        if named_provider and named_model and _usable(named_provider):
            if named_provider == provider:
                if named_model == llm.model:
                    return llm
                copy = llm.model_copy(deep=True)
                copy.model = named_model
            else:
                from cognitrix.providers.base import LLM

                copy = LLM(provider=named_provider, model=named_model, temperature=llm.temperature,
                           max_tokens=llm.max_tokens)
            copy.side_for = original
            return copy
        small = SMALL_MODELS.get(provider)
        if not small or small == llm.model:
            return llm
        copy = llm.model_copy(deep=True)
        copy.model = small
        copy.context_window = 0
        copy.side_for = original
        return copy
    except Exception:
        logger.debug('Could not switch to a small model', exc_info=True)
        return llm
