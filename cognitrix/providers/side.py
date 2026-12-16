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


class NoModel(RuntimeError):
    """No model can do the background work; the message says why."""


def model_error(response: Any) -> str:
    """Why a model call gave nothing usable, short enough for the Settings page."""
    if response is None:
        return 'The model sent no reply.'
    text = str(getattr(response, 'error', '') or '').strip()
    text = text.removeprefix('Response error:').strip()
    return text[:300] or 'The model sent no reply.'


# A coding agent CLI's natural API provider, for agents whose model names don't say.
_HARNESS_API = {'claude-code': 'anthropic', 'codex': 'openai', 'antigravity-cli': 'google'}
_FAMILIES = (('claude-', 'anthropic'), ('gpt-', 'openai'), ('gemini-', 'google'))


def _api_guess(provider: str, model: str) -> tuple[str, str]:
    """(API provider, model) that stands closest to a CLI agent's own model."""
    import re

    name = str(model or '').strip()
    if '/' in name:  # OpenCode: "anthropic/claude-sonnet-5-5"
        head, _, tail = name.partition('/')
        if head in ('anthropic', 'openai', 'google'):
            return head, tail
        name = tail
    from cognitrix.providers.harness import CODEX_ONLY_MODELS

    if name in CODEX_ONLY_MODELS:
        return 'openai', ''  # no API twin: let the caller pick a real OpenAI model
    for prefix, api in _FAMILIES:
        if name.startswith(prefix):
            # Antigravity adds an effort to its slugs ("gemini-4-carbon-high"); the API has no such model.
            exact = provider != 'antigravity-cli' and re.fullmatch(r'[a-z0-9][a-z0-9.-]*', name)
            return api, name if exact else ''
    return _HARNESS_API.get(provider, ''), ''


def background_llm(llm: Any) -> tuple[Any, str]:
    """``llm`` for a job with nobody in the chat (chat review, memory tidy).

    A coding agent CLI (Claude Code, Codex...) only runs inside a chat turn on
    this computer, so a background call to it fails straight away. Such an
    agent gets an API model instead: the same model on its own provider when
    there is a key, else the backup model, else the first provider with a key.
    Returns ``(llm, '')``, or ``(None, why)`` when there is nothing to use.
    """
    if llm is None:
        return None, 'There is no assistant model.'
    from cognitrix.providers.harness import HARNESSES, is_harness

    provider = str(getattr(llm, 'provider', '') or '').lower()
    if not is_harness(provider):
        return llm, ''
    from cognitrix import app_settings
    from cognitrix.config import settings
    from cognitrix.providers import backup
    from cognitrix.providers.base import LLM

    choices: list[tuple[str, str]] = [_api_guess(provider, getattr(llm, 'model', ''))]
    named = backup.parse_choice(app_settings.get('COGNITRIX_BACKUP_MODEL', ''))
    if named[0]:
        choices.append(named)
    choices.extend((p, '') for p in backup.AUTO_ORDER)
    seen: set[tuple[str, str]] = set()
    down = ''
    for api, picked in choices:
        model = picked or (settings.get_default_model(api) if api else '')
        if not model or (api, model) in seen or not backup._usable(api):
            continue
        seen.add((api, model))
        try:
            candidate = LLM(provider=api, model=model, temperature=llm.temperature, max_tokens=llm.max_tokens)
        except Exception:
            logger.debug('Could not build %s:%s for background work', api, model, exc_info=True)
            continue
        reason = backup.known_down(candidate)
        if reason:
            down = down or f'{backup.provider_label(api)} {backup.REASON_TEXT.get(reason, "failed")}'
            continue
        return candidate, ''
    label = HARNESSES[provider].label
    if down:
        return None, f'Your main assistant runs on {label}, which only works inside a chat, and {down}.'
    return None, (f'Your main assistant runs on {label}, which only works inside a chat. '
                  'Add a key for a model provider in Settings > Models and keys so this can run in the background.')


def background_compaction_target(llm: Any) -> tuple[Any, str, str]:
    """Resolve how background compaction should summarize for ``llm``.

    Keeps the API fallback first whenever a configured provider key is healthy
    (``background_llm``), and falls back to an isolated, strictly tool-free
    headless CLI summarizer for ``claude-code`` and ``opencode`` when no API
    model is available. Codex CLI is intentionally excluded because it has no
    verified tool-free mode, so Codex sessions use the API summarizer.

    Returns ``(target_llm, mode, why)`` where ``mode`` is ``'api'``, ``'cli'``,
    or ``'none'``.
    """
    use, why = background_llm(llm)
    if use is not None:
        return use, 'api', ''
    if llm is None:
        return None, 'none', why
    from cognitrix.providers import harness

    provider = str(getattr(llm, 'provider', '') or '').strip().lower()
    ok, cli_reason = harness.can_background_summarize(provider)
    if ok:
        return llm, 'cli', ''
    if cli_reason and (provider in harness.BACKGROUND_SUMMARY_HARNESSES or provider == 'codex'):
        return None, 'none', f'{why} ({cli_reason})' if why else cli_reason
    return None, 'none', why
