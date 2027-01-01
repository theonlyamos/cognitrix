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

import copy
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator
from typing import Any

logger = logging.getLogger('cognitrix.log')

SMALL_MODELS = {
    'anthropic': 'claude-haiku-5-5',
    'openai': 'gpt-5.4-mini',
    'google': 'gemini-3.5-flash-lite',
    'openrouter': 'google/gemini-3.5-flash-lite',
    'groq': 'openai/gpt-oss-20b',
}

HARNESS_FAST_MODELS: dict[str, tuple[str, ...]] = {
    'claude-code': ('claude-haiku-5-5', 'claude-haiku-4-5', 'haiku'),
    'codex': ('gpt-5.4-mini', 'gpt-6.1-terra', 'gpt-5.5'),
    'copilot-cli': ('gpt-5.4-mini', 'claude-haiku-5.5', 'auto'),
    'opencode': ('anthropic/claude-haiku-5-5', 'openai/gpt-5.4-mini', 'google/gemini-3.5-flash-lite'),
    'antigravity-cli': ('gemini-3.8-flash-medium', 'gemini-3.8-flash-low', 'gemini-3.5-flash-lite'),
}
"""Per-harness fast-tier models for lightweight background jobs (titles, cards,
compaction, side questions)."""

HARNESS_FLAGSHIP_MODELS: dict[str, tuple[str, ...]] = {
    'claude-code': ('claude-sonnet-5-6', 'claude-opus-5-6', 'sonnet'),
    'codex': ('gpt-6.3-astra', 'gpt-6.2-sol', 'gpt-6.2-astra'),
    'copilot-cli': ('claude-sonnet-5.6', 'gpt-6.2-sol', 'claude-opus-5.6', 'auto'),
    'opencode': ('anthropic/claude-sonnet-5-6', 'openai/gpt-6.2-sol', 'anthropic/claude-opus-5-6'),
    'antigravity-cli': ('gemini-4-carbon-high', 'gemini-4-hydrogen-high', 'gemini-3.1-pro-high'),
}
"""Per-harness flagship-tier models for heavy reasoning background jobs (judges,
Nightly Dream, evaluator, planner, safety reviewer)."""

_HEADLESS_ORDER: tuple[str, ...] = ('claude-code', 'opencode', 'codex', 'copilot-cli', 'antigravity-cli')
_FAST_MODEL_HINT_RE = re.compile(r'(?:^|[-/._])(haiku|mini|flash|lite|nano)(?:$|[-/._])', re.I)
_JSON_FENCE_RE = re.compile(r'^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$', re.S | re.I)


def enabled() -> bool:
    from cognitrix import app_settings

    return app_settings.get_bool('COGNITRIX_SIDE_MODELS', True)


def small_model(provider: str) -> str:
    """The small model of ``provider`` ('' when it has none or side models are off)."""
    return SMALL_MODELS.get(str(provider or '').lower(), '') if enabled() else ''


def low_effort_for(provider: str, model: str, current: str = '') -> str:
    """Clamp reasoning effort to a low level supported by ``provider``/``model``.

    Never propagates ``medium``, ``high``, ``xhigh``, or ``max`` onto side or
    background jobs. Preserves an already-low setting when the target model
    supports it, otherwise picks the model's safe low level (``'low'``,
    ``'minimal'``, or ``''`` for non-reasoning models).
    """
    from cognitrix.providers import anthropic_native, base

    prov = str(provider or '').strip().lower()
    mod = str(model or '').strip().lower()
    bare = mod.rsplit('/', 1)[-1]
    cur = base.normalize_reasoning_effort(current)

    if base.is_ergo_model(mod):
        return 'low'
    if bare.startswith('grok-') or mod.startswith('xai/grok-'):
        return ''
    if prov == 'anthropic' or bare.startswith('claude-'):
        ver = anthropic_native._version(mod)
        return 'low' if (ver is not None and ver >= (4, 6)) else ''
    if prov in ('openai', 'chatgpt') or bare.startswith(('gpt-', 'o1', 'o3', 'o4')):
        if bare.startswith('gpt-oss-'):
            return 'low'
        if base._is_openai_reasoning_model(mod):
            if cur in ('none', 'minimal', 'low'):
                if bare.startswith(('o1', 'o3', 'o4', 'gpt-6')):
                    return 'low'
                return cur
            return 'low'
        return ''
    if prov in ('google', 'gemini', 'vertex') or bare.startswith('gemini-'):
        if bare.startswith(('gemini-4', 'gemini-3.8-flash')):
            return 'low'
        if bare.startswith(('gemini-2.5', 'gemini-3')):
            return 'low' if cur == 'low' else 'minimal'
        return ''
    if cur in ('none', 'minimal', 'low'):
        return cur
    return ''


def _apply_side_tuning(copy_llm: Any, source_effort: Any) -> Any:
    """Apply low reasoning effort and low text verbosity to a side/background LLM."""
    copy_llm.reasoning_effort = low_effort_for(
        getattr(copy_llm, 'provider', ''),
        getattr(copy_llm, 'model', ''),
        str(source_effort or ''),
    )
    copy_llm.text_verbosity = 'low'
    return copy_llm


def side_llm(llm: Any, *, strict_tool_free: bool = False) -> Any:
    """``llm`` for side work: the named small model, else its provider's own.
    Clamps reasoning effort low and sets ``text_verbosity='low'``.
    When ``COGNITRIX_SIDE_MODEL`` names a coding-agent CLI harness, adapts it
    to ``HeadlessHarnessLLM`` (respecting ``caller_host_process_mode()`` and
    ``strict_tool_free``) rather than constructing a raw CLI ``LLM``.
    The same object comes back when there is nothing smaller or lighter to use."""
    if llm is None or not enabled():
        return llm
    from cognitrix import app_settings
    from cognitrix.providers import backup, base, catalog, harness
    from cognitrix.providers.backup import _usable, parse_choice
    from cognitrix.providers.harness import is_harness

    provider = str(getattr(llm, 'provider', '') or '').lower()
    if is_harness(provider) or getattr(llm, 'is_headless_harness', False) or getattr(llm, 'side_for', ''):
        return llm
    source_effort = getattr(llm, 'reasoning_effort', '')
    original = f'{provider}/{llm.model}'
    named_provider, named_model = parse_choice(app_settings.get('COGNITRIX_SIDE_MODEL', ''))
    try:
        if named_provider and is_harness(named_provider):
            pref_cli_key = harness.harness_key(named_provider)
            if (
                pref_cli_key
                and _usable(pref_cli_key, named_model)
                and catalog.allowed(pref_cli_key, backup.worker_rules.get())
            ):
                wrapped, _cli_why = _resolve_headless_cli_llm(
                    llm,
                    rules=backup.worker_rules.get(),
                    preferred=(pref_cli_key, named_model),
                    tier='fast',
                    strict_tool_free=strict_tool_free,
                )
                if wrapped is not None and wrapped.provider == pref_cli_key:
                    temp = getattr(llm, 'temperature', None)
                    if temp is not None:
                        wrapped.temperature = float(temp)
                    max_tok = getattr(llm, 'max_tokens', None)
                    if max_tok is not None:
                        wrapped.max_tokens = int(max_tok)
                    _apply_side_tuning(wrapped, source_effort)
                    wrapped.side_for = original
                    return wrapped
        elif (named_provider and named_model and _usable(named_provider)
                and catalog.allowed(named_provider, backup.worker_rules.get())):
            if named_provider == provider:
                if named_model == llm.model:
                    target_effort = low_effort_for(provider, llm.model, source_effort)
                    if (
                        getattr(llm, 'reasoning_effort', '') == target_effort
                        and getattr(llm, 'text_verbosity', '') == 'low'
                    ):
                        return llm
                    cloned = llm.model_copy(deep=True)
                    return _apply_side_tuning(cloned, source_effort)
                cloned = llm.model_copy(deep=True)
                cloned.model = named_model
                cloned.context_window = 0
                _apply_side_tuning(cloned, source_effort)
            else:
                from cognitrix.providers.base import LLM

                cloned = LLM(
                    provider=named_provider,
                    model=named_model,
                    temperature=llm.temperature,
                    max_tokens=llm.max_tokens,
                    reasoning_effort=low_effort_for(named_provider, named_model, source_effort),
                    text_verbosity='low',
                )
            cloned.side_for = original
            return cloned
        small = SMALL_MODELS.get(provider)
        if not small:
            if base.normalize_reasoning_effort(source_effort) in ('medium', 'high', 'xhigh', 'max'):
                cloned = llm.model_copy(deep=True)
                return _apply_side_tuning(cloned, source_effort)
            return llm
        if small == llm.model:
            target_effort = low_effort_for(provider, small, source_effort)
            if (
                getattr(llm, 'reasoning_effort', '') == target_effort
                and getattr(llm, 'text_verbosity', '') == 'low'
            ):
                return llm
            cloned = llm.model_copy(deep=True)
            return _apply_side_tuning(cloned, source_effort)
        cloned = llm.model_copy(deep=True)
        cloned.model = small
        cloned.context_window = 0
        _apply_side_tuning(cloned, source_effort)
        cloned.side_for = original
        return cloned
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


def _parse_preferred(preferred: tuple[str, str] | str | None) -> tuple[str, str]:
    """Normalize an optional preferred ``(provider, model)`` or ``provider/model`` choice."""
    if not preferred:
        return '', ''
    if isinstance(preferred, (tuple, list)) and len(preferred) == 2:
        return str(preferred[0] or '').strip().lower(), str(preferred[1] or '').strip()
    text = str(preferred).strip()
    if not text:
        return '', ''
    from cognitrix.providers import backup

    if text.lower().startswith('acp:'):
        return backup.parse_choice(text)
    head, sep, tail = text.partition(':')
    if sep and '/' not in head:
        return backup.parse_choice(text)
    if '/' in text:
        prov, _, model = text.partition('/')
        return prov.strip().lower(), model.strip()
    return text.lower(), ''


def _normalize_model(provider: str, model: str) -> str:
    from cognitrix.providers.base import _current_model

    name = str(model or '').strip()
    return _current_model(provider, name) if name else ''


def _build_background_candidate(
    llm: Any,
    provider: str,
    model: str,
    *,
    preserve_source: bool = False,
) -> Any | None:
    from cognitrix.providers.base import LLM
    from cognitrix.providers.harness import is_harness

    provider = str(provider or '').strip().lower()
    resolved_model = _normalize_model(provider, model)
    if not provider or not resolved_model:
        return None

    source_provider = str(getattr(llm, 'provider', '') or '').strip().lower() if llm is not None else ''
    source_effort = getattr(llm, 'reasoning_effort', '') if llm is not None else ''
    clamped_effort = low_effort_for(provider, resolved_model, source_effort)
    same_api_source = (
        preserve_source
        and llm is not None
        and not is_harness(provider)
        and source_provider == provider
    )

    if same_api_source:
        model_copy = getattr(llm, 'model_copy', None)
        if callable(model_copy) and str(getattr(llm, 'api_key', '') or '').strip():
            update: dict[str, Any] = {
                'id': str(uuid.uuid4()),
                'model': resolved_model,
                'context_window': 0,
                'reasoning_effort': clamped_effort,
                'text_verbosity': 'low',
            }
            extra_headers = getattr(llm, 'extra_headers', None)
            if isinstance(extra_headers, dict):
                update['extra_headers'] = dict(extra_headers)
            extra_body = getattr(llm, 'extra_body', None)
            if isinstance(extra_body, dict):
                update['extra_body'] = copy.deepcopy(extra_body)
            resp_fmt = getattr(llm, 'response_format', None)
            if isinstance(resp_fmt, dict):
                update['response_format'] = copy.deepcopy(resp_fmt)
            try:
                return model_copy(update=update)
            except Exception:
                logger.debug('Could not copy %s:%s for background work', provider, resolved_model, exc_info=True)
                return None

    kwargs: dict[str, Any] = {
        'provider': provider,
        'model': resolved_model,
        'reasoning_effort': clamped_effort,
        'text_verbosity': 'low',
    }
    if llm is not None:
        temp = getattr(llm, 'temperature', None)
        if temp is not None:
            kwargs['temperature'] = temp
        max_tok = getattr(llm, 'max_tokens', None)
        if max_tok is not None:
            kwargs['max_tokens'] = max_tok
        if same_api_source:
            for attr in ('api_key', 'base_url', 'backup_provider', 'backup_model'):
                val = getattr(llm, attr, None)
                if val is not None and val != '':
                    kwargs[attr] = val
            extra_headers = getattr(llm, 'extra_headers', None)
            if isinstance(extra_headers, dict) and extra_headers:
                kwargs['extra_headers'] = dict(extra_headers)
            extra_body = getattr(llm, 'extra_body', None)
            if isinstance(extra_body, dict) and extra_body:
                kwargs['extra_body'] = copy.deepcopy(extra_body)
            resp_fmt = getattr(llm, 'response_format', None)
            if resp_fmt is not None:
                kwargs['response_format'] = copy.deepcopy(resp_fmt) if isinstance(resp_fmt, dict) else resp_fmt
    try:
        return LLM(**kwargs)
    except Exception:
        logger.debug('Could not build %s:%s for background work', provider, resolved_model, exc_info=True)
        return None


def background_candidates(
    llm: Any,
    *,
    rules: dict[str, Any] | None = None,
    preferred: tuple[str, str] | str | None = None,
) -> tuple[list[Any], str]:
    """Healthy, allowed API models for background work (reviews, chat review,
    memory tidy), in priority order, plus why when none is available.

    When ``rules`` is ``None``, defaults to ``backup.worker_rules.get()`` so
    provider rules (``blocked`` / ``only``) are enforced consistently. When
    ``preferred`` is set (e.g. ``worker_models['review']``), it is checked
    first if allowed and usable. For API sources, step-3 automatic backup
    fallbacks (source LLM's ``backup_provider`` / ``backup_model``,
    ``COGNITRIX_BACKUP_MODEL``, and ``backup.AUTO_ORDER``) are gated on
    ``backup.enabled()`` (``COGNITRIX_BACKUP_ON``) and skipped when
    ``backup_provider='none'``. CLI sources still resolve an API background
    model regardless of ``COGNITRIX_BACKUP_ON``.
    """
    from cognitrix import app_settings
    from cognitrix.config import settings
    from cognitrix.providers import backup, catalog
    from cognitrix.providers.harness import harness_label, is_harness

    active_rules = backup.worker_rules.get() if rules is None else rules
    pref_api, pref_model = _parse_preferred(preferred)
    if llm is None and not pref_api:
        return [], 'There is no assistant model.'

    provider = str(getattr(llm, 'provider', '') or '').strip().lower() if llm is not None else ''
    cli = is_harness(provider)
    own_model = _normalize_model(provider, getattr(llm, 'model', '')) if (llm is not None and not cli) else ''
    own_backup = (
        (
            str(getattr(llm, 'backup_provider', '') or '').strip().lower(),
            str(getattr(llm, 'backup_model', '') or '').strip(),
        )
        if llm is not None
        else ('', '')
    )

    candidates: list[Any] = []
    seen: set[tuple[str, str]] = set()
    down_notes: list[str] = []
    blocked_notes: list[str] = []

    def note_down(api: str, reason: str) -> None:
        msg = f'{backup.provider_label(api)} {backup.REASON_TEXT.get(reason, "failed")}'
        if msg not in down_notes:
            down_notes.append(msg)

    def note_blocked(api: str) -> None:
        label = backup.provider_label(api)
        if label not in blocked_notes:
            blocked_notes.append(label)

    def source_carries_credentials(api: str) -> bool:
        if llm is None or cli or not api or api != provider or api in ('chatgpt', 'vertex'):
            return False
        return bool(str(getattr(llm, 'api_key', '') or '').strip())

    def api_usable(api: str) -> bool:
        return backup._usable(api) or catalog._signed_in(api) or source_carries_credentials(api)

    # 1. Explicit preference (e.g. swarm_settings.worker_models['review']) first if API + allowed.
    if pref_api and not is_harness(pref_api):
        if not catalog.allowed(pref_api, active_rules):
            note_blocked(pref_api)
        else:
            same_source = llm is not None and not cli and pref_api == provider
            raw_model = pref_model or (own_model if same_source and own_model else settings.get_default_model(pref_api))
            model = _normalize_model(pref_api, raw_model)
            if model:
                if same_source and own_model and model == own_model:
                    seen.add((pref_api, model))
                    reason = backup.known_down(llm)
                    if reason:
                        note_down(pref_api, reason)
                    else:
                        candidates.append(llm)
                elif api_usable(pref_api):
                    candidate = _build_background_candidate(
                        llm, pref_api, model, preserve_source=same_source,
                    )
                    if candidate is not None:
                        seen.add((pref_api, model))
                        reason = backup.known_down(candidate)
                        if reason:
                            note_down(pref_api, reason)
                        else:
                            candidates.append(candidate)

    # 2. If the source llm is already an API model, include it as-is when allowed and healthy.
    if llm is not None and not cli:
        if provider and not catalog.allowed(provider, active_rules):
            note_blocked(provider)
        elif (provider, own_model) not in seen:
            seen.add((provider, own_model))
            reason = backup.known_down(llm)
            if reason:
                note_down(provider, reason)
            else:
                candidates.append(llm)

    # 3. Remaining API candidates: CLI's API twin, source LLM's configured backup,
    # global COGNITRIX_BACKUP_MODEL, then AUTO_ORDER (gated on backup.enabled()
    # / COGNITRIX_BACKUP_ON and backup_provider != 'none' for API sources).
    choices: list[tuple[str, str]] = []
    if cli or (backup.enabled() and own_backup[0] != 'none'):
        if cli:
            guess = _api_guess(provider, getattr(llm, 'model', ''))
            if guess[0]:
                choices.append(guess)
        if own_backup[0] and own_backup[0] != 'none':
            choices.append(own_backup)
        named = backup.parse_choice(app_settings.get('COGNITRIX_BACKUP_MODEL', ''))
        if named[0]:
            choices.append(named)
        choices.extend((p, '') for p in backup.AUTO_ORDER)

    for api, picked in choices:
        api = str(api or '').strip().lower()
        if not api or is_harness(api):
            continue
        # Match backup.backup_for(): only try the source's own provider when a
        # specific model was picked on purpose.
        if not cli and api == provider and not picked:
            continue
        if not catalog.allowed(api, active_rules):
            if api_usable(api):
                note_blocked(api)
            continue
        model = _normalize_model(api, picked or settings.get_default_model(api))
        if not model or (api, model) in seen or not api_usable(api):
            continue
        seen.add((api, model))
        candidate = _build_background_candidate(
            llm,
            api,
            model,
            preserve_source=(llm is not None and not cli and api == provider),
        )
        if candidate is None:
            continue
        reason = backup.known_down(candidate)
        if reason:
            note_down(api, reason)
            continue
        candidates.append(candidate)

    if candidates:
        return candidates, ''

    if cli:
        label = harness_label(provider)
        if down_notes and blocked_notes:
            return [], (
                f'Your main assistant runs on {label}, which only works inside a chat; '
                f'{", ".join(down_notes)}; blocked by provider rules: {", ".join(blocked_notes)}.'
            )
        if down_notes:
            return [], f'Your main assistant runs on {label}, which only works inside a chat, and {", ".join(down_notes)}.'
        if blocked_notes:
            return [], (
                f'Your main assistant runs on {label}, which only works inside a chat, and configured API '
                f'providers ({", ".join(blocked_notes)}) are blocked by provider rules.'
            )
        return [], (f'Your main assistant runs on {label}, which only works inside a chat. '
                    'Add a key for a model provider in Settings > Models and keys so this can run in the background.')

    if down_notes and blocked_notes:
        return [], f'{", ".join(down_notes)}; blocked by provider rules: {", ".join(blocked_notes)}.'
    if down_notes:
        return [], f'{", ".join(down_notes)}.'
    if blocked_notes:
        return [], f'Configured API providers ({", ".join(blocked_notes)}) are blocked by provider rules.'
    return [], 'No allowed API model is available. Add a key for a model provider in Settings > Models and keys.'


def _cached_live_models(provider: str) -> list[str]:
    """Best-effort, non-blocking read of cached live models for a harness."""
    try:
        from cognitrix.providers import live_models

        tgt = live_models.target(provider)
        found = live_models._cached(tgt)
        if found is not None and not found.provisional and found.models:
            return list(found.models)
    except Exception:
        pass
    return []


def harness_model_for_tier(
    provider: str,
    tier: str = 'fast',
    *,
    source_model: str = '',
) -> str:
    """Resolve the best model id for ``provider`` at ``tier`` (``'fast'`` or
    ``'flagship'``), respecting cached live models and configured ``source_model``."""
    from cognitrix.providers import harness

    key = harness.harness_key(provider)
    if not key:
        return str(source_model or '').strip()
    norm_tier = 'flagship' if str(tier or '').strip().lower() == 'flagship' else 'fast'
    live = _cached_live_models(key)
    live_set = set(live)
    src = str(source_model or '').strip()
    if src in ('default', 'auto') and key != 'copilot-cli':
        src = ''

    fast_models = {m.strip().lower() for m in HARNESS_FAST_MODELS.get(key, ())}

    def _is_fast_model(model_id: str) -> bool:
        cleaned = str(model_id or '').strip()
        return cleaned.lower() in fast_models or bool(_FAST_MODEL_HINT_RE.search(cleaned))

    if norm_tier == 'flagship':
        if src and not _is_fast_model(src):
            if not live_set or src in live_set:
                return src
        preferred = HARNESS_FLAGSHIP_MODELS.get(key, ())
        if live_set:
            for candidate in preferred:
                if candidate in live_set:
                    return candidate
            for model_id in live:
                if not _is_fast_model(model_id):
                    return model_id
            return live[0]
        if preferred:
            return preferred[0]
        if src:
            return src
        spec = harness.get_harness(key)
        return spec.models[0] if (spec and spec.models) else ''

    preferred = HARNESS_FAST_MODELS.get(key, ())
    if live_set:
        for candidate in preferred:
            if candidate in live_set:
                return candidate
        for model_id in live:
            if _is_fast_model(model_id):
                return model_id
        return live[0]
    if preferred:
        return preferred[0]
    if src:
        return src
    spec = harness.get_harness(key)
    return spec.models[0] if (spec and spec.models) else ''


def _strip_json_fences(text: str) -> str:
    """Strip surrounding markdown code fences (```json ... ```) from model output."""
    cleaned = str(text or '').strip()
    match = _JSON_FENCE_RE.match(cleaned)
    if match:
        return match.group(1).strip()
    if '```' in cleaned:
        fenced = re.search(r'```(?:json)?\s*\n?(.*?)\n?\s*```', cleaned, re.S | re.I)
        if fenced:
            return fenced.group(1).strip()
    return cleaned


def _json_format_details(response_format: Any) -> tuple[bool, str]:
    """Return ``(is_json_mode, schema_instruction)`` from an OpenAI-style
    ``response_format`` dict."""
    if not isinstance(response_format, dict):
        return False, ''
    fmt_type = str(response_format.get('type') or '').strip().lower()
    if fmt_type == 'json_object':
        return True, ''
    if fmt_type == 'json_schema':
        schema_block = response_format.get('json_schema')
        schema_obj = schema_block.get('schema') if isinstance(schema_block, dict) else schema_block
        if isinstance(schema_obj, dict):
            try:
                encoded = json.dumps(schema_obj, ensure_ascii=False)
                return True, f'Your JSON response must strictly conform to this JSON Schema:\n{encoded}'
            except (TypeError, ValueError):
                return True, ''
        return True, ''
    return False, ''


def _harness_signed_in_state(key: str, model: str = '') -> tuple[bool, bool]:
    """Return ``(eligible, confirmed_signed_in)`` for a locally installed CLI.

    - ``eligible`` is False when the latest limits probe reported an auth/sign-in
      failure (not a timeout) or when ``harness_limits.blocking(key, model)``
      says the harness/model is currently quota-blocked.
    - ``confirmed_signed_in`` is True when the latest probe returned a plan or
      usage windows.
    """
    try:
        from cognitrix.agents import engines as eng
        from cognitrix.providers import harness
        from cognitrix.usage import harness_limits

        spec = harness.get_harness(key)
        if spec is None:
            return False, False
        snap = harness_limits.snapshot(local=True)
        readings = {c['key']: c for c in (snap.get('clis') or []) if isinstance(c, dict) and c.get('key')}
        reading = readings.get(key)
        info = eng.cli_engine(
            key,
            spec.label,
            spec.models,
            installed=True,
            reading=reading,
            reports_limits=key in harness_limits.PROBED,
        )
        if info.get('signed_in') is False:
            return False, False
        check_model = model or (spec.models[0] if spec.models else '')
        state = harness_limits.blocking(key, check_model)
        if state.get('blocked'):
            return False, False
        return True, info.get('signed_in') is True
    except Exception:
        return True, False


def _accounting_prompt(
    prompt: list[dict[str, Any]] | str,
    system: str = '',
) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    if system:
        messages.append({'role': 'system', 'content': system})
    if isinstance(prompt, list):
        messages.extend(prompt)
    elif prompt is not None:
        messages.append({'role': 'user', 'content': str(prompt)})
    return messages


class HeadlessHarnessLLM:
    """LLM-compatible wrapper that runs detached/background completions via
    ``harness.complete_headless()`` with zero tools and an empty temp workdir.

    Implements the callable & attribute contract callers expect from
    ``side.background_llm()`` / ``LLMManager`` (``__call__``,
    ``generate_response``, ``provider``, ``model``, ``is_headless_harness=True``,
    ``model_copy``, ``format_query``, ``get_context_window``).
    """

    is_headless_harness: bool = True

    def __init__(
        self,
        provider: str,
        model: str = '',
        *,
        tier: str = 'fast',
        strict_tool_free: bool = False,
        timeout: float = 120.0,
        max_chars: int = 200_000,
        temperature: float = 0.4,
        max_tokens: int = 8192,
        context_window: int = 0,
        response_format: dict[str, Any] | None = None,
        reasoning_effort: str = '',
        text_verbosity: str = 'low',
        side_for: str = '',
        guard: str | None = None,
        reject_on_error: bool = True,
    ) -> None:
        from cognitrix.providers import harness

        self.id = str(uuid.uuid4())
        self.provider = harness.harness_key(provider) or str(provider or '').strip().lower()
        self.tier = 'flagship' if str(tier or '').strip().lower() == 'flagship' else 'fast'
        self.model = str(model or '').strip() or harness_model_for_tier(self.provider, self.tier)
        self.strict_tool_free = bool(strict_tool_free)
        self.timeout = float(timeout)
        self.max_chars = int(max_chars)
        self.temperature = float(temperature)
        self.max_tokens = int(max_tokens)
        self.context_window = int(context_window or 0)
        self.supports_tool_use = False
        self.is_multimodal = True
        self.response_format = copy.deepcopy(response_format) if isinstance(response_format, dict) else None
        self.reasoning_effort = str(reasoning_effort or '')
        self.text_verbosity = str(text_verbosity or 'low')
        self.side_for = str(side_for or '')
        self.guard = guard
        self.reject_on_error = bool(reject_on_error)
        self.api_key = harness.PLACEHOLDER_KEY
        self.base_url = ''
        self.extra_headers: dict[str, str] = {}
        self.extra_body: dict[str, Any] = {}
        self.backup_provider = ''
        self.backup_model = ''
        self.harness_mode = 'read_only'
        self.fast_mode = False
        self.service_tier = ''

    def get_context_window(self) -> int:
        if self.context_window > 0:
            return self.context_window
        from cognitrix.providers.base import _PROVIDER_CONTEXT_WINDOWS

        return _PROVIDER_CONTEXT_WINDOWS.get(self.provider, 128_000)

    def format_query(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return list(messages)

    def model_copy(
        self,
        *,
        update: dict[str, Any] | None = None,
        deep: bool = False,
    ) -> HeadlessHarnessLLM:
        cloned = copy.deepcopy(self) if deep else copy.copy(self)
        cloned.id = str(uuid.uuid4())
        if update:
            for k, v in update.items():
                setattr(cloned, k, v)
        return cloned

    async def generate_response(
        self,
        prompt: list[dict[str, Any]] | str,
        stream: bool = False,
        tools: Any = None,
        **kwds: Any,
    ) -> Any:
        return await self.__call__(prompt, stream=stream, tools=tools, **kwds)

    async def __call__(
        self,
        prompt: list[dict[str, Any]] | str,
        stream: bool = False,
        tools: Any = None,
        **kwds: Any,
    ) -> Any:
        from cognitrix.providers import harness
        from cognitrix.tasks.accounting import wrap_llm_result
        from cognitrix.utils.llm_response import LLMResponse

        response_format = kwds.get('response_format', self.response_format)
        is_json, schema_note = _json_format_details(response_format)
        json_mode = bool(kwds.get('json_mode', False)) or is_json
        timeout = float(kwds.get('timeout', self.timeout))
        max_chars = int(kwds.get('max_chars', self.max_chars))
        extra_images = kwds.get('images')
        system_extra = str(kwds.get('system', '') or '').strip()
        if schema_note:
            system_extra = f'{system_extra}\n\n{schema_note}'.strip() if system_extra else schema_note

        system_text, body_text, all_images = harness._flatten_headless_prompt(
            prompt,
            system=system_extra,
            explicit_images=extra_images,
        )

        if stream and not json_mode:
            async def _start_stream(runtime_llm: Any) -> AsyncIterator[LLMResponse]:
                return harness.stream_headless(
                    runtime_llm.provider,
                    runtime_llm.model,
                    body_text,
                    system=system_text,
                    json_mode=False,
                    images=all_images or None,
                    timeout=timeout,
                    max_chars=max_chars,
                    strict_tool_free=runtime_llm.strict_tool_free,
                    guard=runtime_llm.guard,
                    reject_on_error=runtime_llm.reject_on_error,
                )

            return await wrap_llm_result(
                self,
                _accounting_prompt(prompt, system_extra),
                _start_stream,
                stream=True,
            )

        result = await wrap_llm_result(
            self,
            _accounting_prompt(prompt, system_extra),
            lambda runtime_llm: harness.complete_headless(
                runtime_llm.provider,
                runtime_llm.model,
                body_text,
                system=system_text,
                json_mode=json_mode,
                images=all_images or None,
                timeout=timeout,
                max_chars=max_chars,
                strict_tool_free=runtime_llm.strict_tool_free,
                guard=runtime_llm.guard,
                reject_on_error=runtime_llm.reject_on_error,
            ),
            stream=False,
        )

        if json_mode and not result.error:
            cleaned = _strip_json_fences(result.llm_response)
            try:
                json.loads(cleaned)
                result = LLMResponse(
                    chunks=[cleaned] if cleaned else [],
                    error=None,
                    usage=result.usage,
                    finish_reason='stop',
                )
            except (ValueError, TypeError) as first_err:
                repair_prompt = (
                    'Your previous response was not valid JSON.\n'
                    f'JSON parse error: {first_err}\n\n'
                    'Fix the response so it is strictly valid JSON with no markdown code fences '
                    'and no surrounding prose. Output ONLY the repaired JSON.\n\n'
                    f'Previous response:\n{cleaned[:8000]}'
                )
                repaired = await wrap_llm_result(
                    self,
                    _accounting_prompt(repair_prompt, schema_note),
                    lambda runtime_llm: harness.complete_headless(
                        runtime_llm.provider,
                        runtime_llm.model,
                        repair_prompt,
                        system=schema_note,
                        json_mode=True,
                        timeout=timeout,
                        max_chars=max_chars,
                        strict_tool_free=runtime_llm.strict_tool_free,
                        guard=runtime_llm.guard,
                        reject_on_error=runtime_llm.reject_on_error,
                    ),
                    stream=False,
                )
                if repaired.error:
                    result = LLMResponse(
                        error=f'Invalid JSON response ({first_err}); repair failed: {repaired.error}',
                        usage=repaired.usage or result.usage,
                        finish_reason='error',
                    )
                else:
                    repaired_text = _strip_json_fences(repaired.llm_response)
                    try:
                        json.loads(repaired_text)
                        result = LLMResponse(
                            chunks=[repaired_text] if repaired_text else [],
                            error=None,
                            usage=repaired.usage or result.usage,
                            finish_reason='stop',
                        )
                    except (ValueError, TypeError) as second_err:
                        result = LLMResponse(
                            chunks=[repaired_text] if repaired_text else [],
                            error=f'Invalid JSON response after repair retry: {second_err}',
                            usage=repaired.usage or result.usage,
                            finish_reason='error',
                        )

        if stream:
            async def _single(resp: LLMResponse = result) -> AsyncIterator[LLMResponse]:
                resp.current_chunk = resp.llm_response
                yield resp

            return _single()
        return result


def _resolve_headless_cli_llm(
    llm: Any,
    *,
    rules: dict[str, Any] | None = None,
    preferred: tuple[str, str] | str | None = None,
    tier: str = 'fast',
    strict_tool_free: bool = False,
) -> tuple[HeadlessHarnessLLM | None, str]:
    """Select the best installed & signed-in CLI harness wrapped in
    ``HeadlessHarnessLLM``, or ``(None, reason)``."""
    from cognitrix.providers import acp_registry, backup, catalog, harness
    from cognitrix.tools.utils import (
        HostProcessMode,
        caller_host_process_mode,
        signed_in_host_process_mode,
    )

    if signed_in_host_process_mode() == HostProcessMode.DENY:
        return None, 'Host CLI harnesses are not allowed on this server.'
    if caller_host_process_mode() == HostProcessMode.DENY:
        return None, 'Host CLI harnesses are not permitted for this caller.'

    active_rules = backup.worker_rules.get() if rules is None else rules
    pref_prov, pref_model = _parse_preferred(preferred)
    pref_key = harness.harness_key(pref_prov) if pref_prov else ''

    llm_prov = str(getattr(llm, 'provider', '') or '').strip().lower() if llm is not None else ''
    llm_key = harness.harness_key(llm_prov) if llm_prov else ''
    llm_model = str(getattr(llm, 'model', '') or '').strip() if llm is not None else ''

    ordered: list[tuple[str, str]] = []
    seen_keys: set[str] = set()

    def _is_eligible_headless_key(k: str) -> bool:
        if strict_tool_free:
            return k in harness.STRICT_TOOL_FREE_HARNESSES
        if k in harness.HEADLESS_HARNESSES:
            return True
        if acp_registry.is_custom_acp_provider(k):
            spec = acp_registry.get_custom_harness(k)
            return spec is not None and spec.enabled
        return False

    def _add(k: str, explicit_model: str = '') -> None:
        if not k or k in seen_keys or not _is_eligible_headless_key(k):
            return
        seen_keys.add(k)
        ordered.append((k, explicit_model))

    if pref_key:
        _add(pref_key, pref_model)
    if llm_key:
        _add(llm_key, '')
    for k in _HEADLESS_ORDER:
        _add(k, '')
    if not strict_tool_free:
        for custom in acp_registry.list_custom_harnesses():
            if custom.enabled:
                _add(custom.provider_key, '')

    reasons: list[str] = []
    confirmed: list[HeadlessHarnessLLM] = []
    unconfirmed: list[HeadlessHarnessLLM] = []

    for key, explicit_model in ordered:
        label = harness.harness_label(key)
        if not catalog.allowed(key, active_rules):
            msg = f'{label} is blocked by provider rules'
            if msg not in reasons:
                reasons.append(msg)
            continue
        ok, program_or_why = harness.can_complete_headless(key, strict_tool_free=strict_tool_free)
        if not ok:
            if program_or_why and program_or_why not in reasons:
                reasons.append(program_or_why)
            continue
        source_model = llm_model if key == llm_key else ''
        chosen_model = explicit_model or harness_model_for_tier(key, tier=tier, source_model=source_model)
        eligible, is_confirmed = _harness_signed_in_state(key, chosen_model)
        if not eligible:
            msg = f'{label} is signed out or quota-blocked'
            if msg not in reasons:
                reasons.append(msg)
            continue
        side_for = f'{llm_prov}/{llm_model}' if (llm_prov and llm_model) else ''
        wrapped = HeadlessHarnessLLM(
            provider=key,
            model=chosen_model,
            tier=tier,
            strict_tool_free=strict_tool_free,
            side_for=side_for,
        )
        # Explicit preferred CLI or source CLI takes precedence immediately when eligible.
        if key == pref_key or key == llm_key:
            return wrapped, ''
        if is_confirmed:
            confirmed.append(wrapped)
        else:
            unconfirmed.append(wrapped)

    if confirmed:
        return confirmed[0], ''
    if unconfirmed:
        return unconfirmed[0], ''
    return None, '; '.join(reasons)


def background_llm(
    llm: Any,
    *,
    rules: dict[str, Any] | None = None,
    preferred: tuple[str, str] | str | None = None,
    tier: str = 'fast',
    strict_tool_free: bool = False,
) -> tuple[Any, str]:
    """Resolve an LLM for detached/background work (titles, cards, compaction,
    Dream, judges, planner, evaluator, safety reviewer).

    Resolution order:
    1. Explicit user-configured background model (``preferred`` argument, or
       ``COGNITRIX_SIDE_MODEL`` when ``tier == 'fast'``), whether API or CLI.
    2. Configured healthy & allowed API provider if present.
    3. Installed & signed-in CLI harness wrapped in ``HeadlessHarnessLLM``,
       preferring ``STRICT_TOOL_FREE_HARNESSES`` (required when
       ``strict_tool_free=True``), respecting ``signed_in_host_process_mode()``
       and selecting ``HARNESS_FAST_MODELS`` or ``HARNESS_FLAGSHIP_MODELS``
       according to ``tier``.

    Returns ``(llm_or_headless, '')``, or ``(None, why)`` when nothing usable
    is available.
    """
    from cognitrix import app_settings
    from cognitrix.providers import backup, harness

    norm_tier = 'flagship' if str(tier or '').strip().lower() == 'flagship' else 'fast'
    active_rules = backup.worker_rules.get() if rules is None else rules

    # 1. Explicit preference (preferred arg, or COGNITRIX_SIDE_MODEL for fast tier) — API or CLI.
    explicit_pref = preferred
    if not explicit_pref and norm_tier == 'fast':
        configured_side = str(app_settings.get('COGNITRIX_SIDE_MODEL', '') or '').strip()
        if configured_side:
            explicit_pref = configured_side

    pref_prov, pref_model = _parse_preferred(explicit_pref)
    pref_cli_key = harness.harness_key(pref_prov) if pref_prov else ''
    if pref_cli_key:
        wrapped, _cli_why = _resolve_headless_cli_llm(
            llm,
            rules=active_rules,
            preferred=(pref_cli_key, pref_model),
            tier=norm_tier,
            strict_tool_free=strict_tool_free,
        )
        if wrapped is not None and wrapped.provider == pref_cli_key:
            return wrapped, ''

    # 2. Configured healthy & allowed API provider (including explicit API preferred).
    api_pref = explicit_pref if (explicit_pref and not pref_cli_key) else None
    candidates, api_why = background_candidates(llm, rules=active_rules, preferred=api_pref)
    if candidates:
        return candidates[0], ''

    # 3. Installed & signed-in CLI harness wrapped in HeadlessHarnessLLM.
    wrapped, cli_why = _resolve_headless_cli_llm(
        llm,
        rules=active_rules,
        preferred=None,
        tier=norm_tier,
        strict_tool_free=strict_tool_free,
    )
    if wrapped is not None:
        return wrapped, ''

    if api_why:
        return None, api_why
    return None, cli_why or 'No allowed API or CLI model is available.'


# Reference used internally to detect when tests monkeypatch ``side.background_llm``.
_default_background_llm = background_llm


def background_cli_target(
    llm: Any,
    *,
    rules: dict[str, Any] | None = None,
    preferred: tuple[str, str] | str | None = None,
    fallback_llm: Any = None,
    tier: str | None = None,
    strict_tool_free: bool = True,
) -> tuple[Any, str]:
    """Return a headless CLI target for background work, or ``(None, why)``
    when none is allowed/available.

    Checks ``preferred`` (when it names a CLI), then ``llm``, then
    ``fallback_llm`` (e.g. the swarm lead when ``Reviewer`` is on a CLI without
    a tool-free headless mode). When ``llm`` is an API source and automatic
    backups are disabled (``COGNITRIX_BACKUP_ON=0`` or
    ``backup_provider='none'``), automatic fallback to ``fallback_llm`` is
    skipped while explicit ``preferred`` CLI targets are still honored.

    When ``strict_tool_free=True`` (default), only CLIs in
    ``harness.STRICT_TOOL_FREE_HARNESSES`` (``claude-code``, ``opencode``) that
    pass ``harness.cannot_run_here(..., look_only=True)``,
    ``harness.can_background_summarize(...)``, and ``catalog.allowed(..., rules)``
    are accepted. When ``strict_tool_free=False``, all 5 ``HEADLESS_HARNESSES``
    are eligible (preferring ``STRICT_TOOL_FREE_HARNESSES`` first among
    fallbacks) when allowed by ``signed_in_host_process_mode()`` and ``rules``.
    When ``tier`` (``'fast'`` or ``'flagship'``) is provided, selects the
    tier-appropriate model on the resolved target.
    """
    from cognitrix.providers import backup, catalog, harness
    from cognitrix.providers.base import LLM

    active_rules = backup.worker_rules.get() if rules is None else rules
    pref_provider, pref_model = _parse_preferred(preferred)
    pref_key = harness.harness_key(pref_provider) if pref_provider else ''

    targets: list[Any] = []
    seen: set[tuple[str, str]] = set()

    llm_provider = str(getattr(llm, 'provider', '') or '').strip().lower() if llm is not None else ''
    llm_model = str(getattr(llm, 'model', '') or '').strip() if llm is not None else ''

    if pref_key:
        if llm is not None and llm_provider == pref_key and (not pref_model or pref_model == llm_model):
            targets.append(llm)
            seen.add((pref_key, llm_model))
        else:
            try:
                targets.append(LLM(provider=pref_key, model=pref_model))
                seen.add((pref_key, pref_model))
            except Exception:
                logger.debug('Could not build CLI target %s:%s', pref_key, pref_model, exc_info=True)

    api_source = llm is not None and not harness.is_harness(llm_provider)
    api_backup_disabled = api_source and (
        not backup.enabled()
        or str(getattr(llm, 'backup_provider', '') or '').strip().lower() == 'none'
    )
    sources = (llm,) if api_backup_disabled else (llm, fallback_llm)

    for source in sources:
        if source is None:
            continue
        source_provider = str(getattr(source, 'provider', '') or '').strip().lower()
        if harness.is_harness(source_provider):
            source_model = str(getattr(source, 'model', '') or '').strip()
            if (source_provider, source_model) not in seen:
                targets.append(source)
                seen.add((source_provider, source_model))

    def _apply_tier(target_obj: Any, key: str) -> Any:
        if not tier:
            return target_obj
        src_mod = str(getattr(target_obj, 'model', '') or '').strip()
        if key == pref_key and pref_model:
            return target_obj
        tiered = harness_model_for_tier(key, tier=tier, source_model=src_mod)
        if not tiered or tiered == src_mod:
            return target_obj
        model_copy = getattr(target_obj, 'model_copy', None)
        if callable(model_copy):
            return model_copy(update={'model': tiered})
        return LLM(provider=key, model=tiered)

    reasons: list[str] = []
    for target in targets:
        key = harness.harness_key(getattr(target, 'provider', ''))
        if not key:
            continue
        label = harness.harness_label(key)
        if not catalog.allowed(key, active_rules):
            msg = f'{label} is blocked by provider rules'
            if msg not in reasons:
                reasons.append(msg)
            continue
        if strict_tool_free:
            if key not in harness.NO_COMMAND_HARNESSES:
                msg = f'{label} does not have a verified tool-free headless review mode'
                if msg not in reasons:
                    reasons.append(msg)
                continue
            cannot = harness.cannot_run_here(key, look_only=True)
            if cannot:
                if cannot not in reasons:
                    reasons.append(cannot)
                continue
            ok, cli_reason = harness.can_background_summarize(key)
            if ok:
                return _apply_tier(target, key), ''
            if cli_reason and cli_reason not in reasons:
                reasons.append(cli_reason)
        else:
            ok, cli_reason = harness.can_complete_headless(key, strict_tool_free=False)
            if ok:
                eligible, _ = _harness_signed_in_state(key, str(getattr(target, 'model', '') or ''))
                if eligible:
                    return _apply_tier(target, key), ''
                msg = f'{label} is signed out or quota-blocked'
                if msg not in reasons:
                    reasons.append(msg)
                continue
            if cli_reason and cli_reason not in reasons:
                reasons.append(cli_reason)

    return None, '; '.join(reasons)


def background_compaction_target(llm: Any, *, rules: dict[str, Any] | None = None) -> tuple[Any, str, str]:
    """Resolve how background compaction should summarize for ``llm``.

    Keeps the API fallback first whenever a configured provider key is healthy
    (``background_candidates``), and falls back to an isolated, strictly
    tool-free headless CLI summarizer for ``claude-code`` and ``opencode`` when
    no API model is available. Codex CLI is intentionally excluded because it
    has no verified tool-free mode, so Codex sessions use the API summarizer.

    Returns ``(target_llm, mode, why)`` where ``mode`` is ``'api'``, ``'cli'``,
    or ``'none'``.
    """
    if background_llm is not _default_background_llm:
        use, why = background_llm(llm) if rules is None else background_llm(llm, rules=rules)
        if use is not None and not getattr(use, 'is_headless_harness', False):
            return use, 'api', ''
    else:
        cands, why = background_candidates(llm, rules=rules)
        if cands:
            return cands[0], 'api', ''
    if llm is None:
        return None, 'none', why
    from cognitrix.providers import backup, catalog, harness

    active_rules = backup.worker_rules.get() if rules is None else rules
    provider = str(getattr(llm, 'provider', '') or '').strip().lower()
    if provider and not catalog.allowed(provider, active_rules):
        msg = f'{provider} is blocked by provider rules.'
        return None, 'none', f'{why} ({msg})' if why else msg
    ok, cli_reason = harness.can_background_summarize(provider)
    if ok:
        return llm, 'cli', ''
    if cli_reason and (provider in harness.BACKGROUND_SUMMARY_HARNESSES or provider == 'codex'):
        return None, 'none', f'{why} ({cli_reason})' if why else cli_reason
    return None, 'none', why
