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
import logging
import uuid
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


def side_llm(llm: Any) -> Any:
    """``llm`` for side work: the named small model, else its provider's own.
    Clamps reasoning effort low and sets ``text_verbosity='low'``.
    The same object comes back when there is nothing smaller or lighter to use."""
    if llm is None or not enabled():
        return llm
    from cognitrix import app_settings
    from cognitrix.providers import backup, base, catalog
    from cognitrix.providers.backup import _usable, parse_choice
    from cognitrix.providers.harness import is_harness

    provider = str(getattr(llm, 'provider', '') or '').lower()
    if is_harness(provider) or getattr(llm, 'side_for', ''):
        return llm
    source_effort = getattr(llm, 'reasoning_effort', '')
    original = f'{provider}/{llm.model}'
    named_provider, named_model = parse_choice(app_settings.get('COGNITRIX_SIDE_MODEL', ''))
    try:
        if (named_provider and named_model and _usable(named_provider)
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
    if text.lower().startswith('acp:'):
        rest = text[4:]
        slash_idx = rest.find('/')
        colon_idx = rest.find(':')
        if slash_idx != -1 and (colon_idx == -1 or slash_idx < colon_idx):
            slug, _, model = rest.partition('/')
            return f'acp:{slug.strip().lower()}', model.strip()
        if colon_idx != -1:
            slug, _, model = rest.partition(':')
            return f'acp:{slug.strip().lower()}', model.strip()
        return f'acp:{rest.strip().lower()}', ''
    from cognitrix.providers import backup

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


def background_llm(
    llm: Any,
    *,
    rules: dict[str, Any] | None = None,
    preferred: tuple[str, str] | str | None = None,
) -> tuple[Any, str]:
    """``llm`` for a job with nobody in the chat (chat review, memory tidy).

    A coding agent CLI (Claude Code, Codex...) only runs inside a chat turn on
    this computer, so a background call to it fails straight away. Such an
    agent gets an API model instead: the same model on its own provider when
    there is a key, else the backup model, else the first provider with a key.
    Respects ``rules`` (defaulting to active ``backup.worker_rules``).
    Returns ``(llm, '')``, or ``(None, why)`` when there is nothing to use.
    """
    candidates, why = background_candidates(llm, rules=rules, preferred=preferred)
    if candidates:
        return candidates[0], ''
    return None, why


# Reference used internally to detect when tests monkeypatch ``side.background_llm``.
_default_background_llm = background_llm


def background_cli_target(
    llm: Any,
    *,
    rules: dict[str, Any] | None = None,
    preferred: tuple[str, str] | str | None = None,
    fallback_llm: Any = None,
) -> tuple[Any, str]:
    """Return a strictly tool-free headless CLI target for background work, or
    ``(None, why)`` when none is allowed/available.

    Checks ``preferred`` (when it names a CLI), then ``llm``, then
    ``fallback_llm`` (e.g. the swarm lead when ``Reviewer`` is on a CLI without
    a tool-free headless mode). When ``llm`` is an API source and automatic
    backups are disabled (``COGNITRIX_BACKUP_ON=0`` or
    ``backup_provider='none'``), automatic fallback to ``fallback_llm`` is
    skipped while explicit ``preferred`` CLI targets are still honored. Only
    CLIs in ``harness.NO_COMMAND_HARNESSES`` that also pass
    ``harness.cannot_run_here(..., look_only=True)``,
    ``harness.can_background_summarize(...)``, and ``catalog.allowed(..., rules)``
    are accepted.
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

    reasons: list[str] = []
    for target in targets:
        key = str(getattr(target, 'provider', '') or '').strip().lower()
        label = harness.harness_label(key)
        if not catalog.allowed(key, active_rules):
            msg = f'{label} is blocked by provider rules'
            if msg not in reasons:
                reasons.append(msg)
            continue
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
            return target, ''
        if cli_reason and cli_reason not in reasons:
            reasons.append(cli_reason)

    return None, '; '.join(reasons)


def background_compaction_target(llm: Any, *, rules: dict[str, Any] | None = None) -> tuple[Any, str, str]:
    """Resolve how background compaction should summarize for ``llm``.

    Keeps the API fallback first whenever a configured provider key is healthy
    (``background_llm``), and falls back to an isolated, strictly tool-free
    headless CLI summarizer for ``claude-code`` and ``opencode`` when no API
    model is available. Codex CLI is intentionally excluded because it has no
    verified tool-free mode, so Codex sessions use the API summarizer.

    Returns ``(target_llm, mode, why)`` where ``mode`` is ``'api'``, ``'cli'``,
    or ``'none'``.
    """
    use, why = background_llm(llm) if rules is None else background_llm(llm, rules=rules)
    if use is not None:
        return use, 'api', ''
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
