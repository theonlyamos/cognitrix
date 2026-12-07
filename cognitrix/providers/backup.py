"""A backup model for when a provider fails.

When an agent's provider says the key is wrong, out of credit, rate limited
(after the usual retries) or is down, the same request is sent to a backup
model instead of ending the turn with an error.

Which backup: the agent's own (``llm.backup_provider`` / ``llm.backup_model``),
else the one named in Settings (``COGNITRIX_BACKUP_MODEL``, "provider:model"),
else the first other provider that has a saved key, on its default model.
Agents on a coding agent CLI have no backup: the CLI runs its own tools.

A failed provider is remembered for a while (``_down``) so the next steps of
the same turn go straight to the backup instead of failing and waiting again.
The person is told once per provider and reason: a line in the reply and an
Inbox alert.
"""
from __future__ import annotations

import contextvars
import logging
import re
import time
from typing import Any

logger = logging.getLogger('cognitrix.log')

AUTO_ORDER = ('anthropic', 'openai', 'google', 'openrouter', 'bedrock', 'groq', 'cerebras', 'together', 'cohere')
"""Providers tried, in this order, when no backup was named."""

KEY, CREDIT, RATE, DOWN = 'key', 'credit', 'rate', 'down'
COOLDOWN_SECONDS = {KEY: 30 * 60, CREDIT: 30 * 60, RATE: 5 * 60, DOWN: 3 * 60}
REASON_TEXT = {
    KEY: 'refused its key',
    CREDIT: 'is out of credit',
    RATE: 'is rate limited',
    DOWN: 'is not answering',
}
NOTIFY_EVERY_SECONDS = 6 * 3600

_in_backup: contextvars.ContextVar[bool] = contextvars.ContextVar('cognitrix_in_backup', default=False)
show_notice: contextvars.ContextVar[bool] = contextvars.ContextVar('cognitrix_backup_notice', default=False)
"""Set by a chat turn: the reply may open with a line saying a backup model answered."""
_down: dict[str, tuple[float, str]] = {}
_notified: dict[tuple[str, str, str], float] = {}

_CREDIT = re.compile(
    r'\b402\b|insufficient[_ ]quota|insufficient (?:credit|balance|funds)|credit balance|out of credits?'
    # "billing" alone is not enough: a refused request can mention a field of that name.
    r'|billing[_ ](?:hard[_ ])?limit|billing[_ ]not[_ ]active|check your (?:plan and )?billing'
    r'|payment required|exceeded your current quota|quota exceeded', re.I)
_KEY = re.compile(
    r'\b401\b|invalid[_ ]api[_ ]key|incorrect api key|invalid x-api-key|authentication[_ ]error'
    r'|unauthori[sz]ed|api key (?:not valid|expired|is invalid)|permission[_ ]denied', re.I)
_RATE = re.compile(r'\b429\b|rate[_ -]?limit|too many requests|resource[_ ]exhausted', re.I)
_DOWN = re.compile(
    r'\b50[0234]\b|\b529\b|overloaded|service unavailable|bad gateway|gateway time-?out|internal server error'
    r'|connection error|connection refused|connection reset|could not connect|timed out|timeout'
    r'|name or service not known|temporary failure in name resolution|getaddrinfo', re.I)


def failure_reason(error: str | None) -> str:
    """'' when the error is not the provider's fault (a bad request, a refused tool...)."""
    text = str(error or '')
    if not text:
        return ''
    # Credit first: providers answer "429 ... insufficient_quota" for an empty balance.
    for reason, pattern in ((CREDIT, _CREDIT), (KEY, _KEY), (RATE, _RATE), (DOWN, _DOWN)):
        if pattern.search(text):
            return reason
    return ''


def enabled() -> bool:
    from cognitrix import app_settings

    return app_settings.get_bool('COGNITRIX_BACKUP_ON', True)


def _slot(llm: Any) -> str:
    # Only ever a key of the in-memory table below: never logged, saved or shown.
    # The model is part of it: a backup may be another model on the same key.
    return (f'{(llm.provider or "").lower()}|{getattr(llm, "base_url", "") or ""}'
            f'|{getattr(llm, "api_key", "") or ""}|{getattr(llm, "model", "") or ""}')


def known_down(llm: Any) -> str:
    """The reason this provider failed a moment ago, '' when it should be tried."""
    slot = _slot(llm)
    hit = _down.get(slot)
    if not hit:
        return ''
    if hit[0] < time.monotonic():
        _down.pop(slot, None)
        return ''
    return hit[1]


def mark_down(llm: Any, reason: str) -> None:
    _down[_slot(llm)] = (time.monotonic() + COOLDOWN_SECONDS.get(reason, 180), reason)


def reset() -> None:
    """Forget failures (tests, and after keys change in Settings)."""
    _down.clear()
    _notified.clear()


def parse_choice(value: str | None) -> tuple[str, str]:
    """'provider:model' (or just 'provider') -> (provider, model)."""
    text = str(value or '').strip()
    if not text:
        return '', ''
    provider, _, model = text.partition(':')
    return provider.strip().lower(), model.strip()


def _usable(provider: str) -> bool:
    from cognitrix.config import settings
    from cognitrix.providers.harness import is_harness

    if not provider or is_harness(provider):
        return False
    if provider == 'ollama':
        return True
    return settings.has_api_key(provider)


worker_rules: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    'cognitrix_backup_worker_rules', default=None)
"""A swarm worker's provider rules ({'blocked', 'only'}, swarms/service.py):
its turn never moves to a backup on a provider they keep it off."""


def backup_for(llm: Any) -> Any | None:
    """The LLM to use instead of ``llm``, or None when there is none."""
    from cognitrix import app_settings
    from cognitrix.config import settings
    from cognitrix.providers.base import LLM
    from cognitrix.providers.harness import is_harness

    primary = (llm.provider or '').lower()
    if is_harness(primary) or not enabled():
        return None
    choices: list[tuple[str, str]] = []
    own = (str(getattr(llm, 'backup_provider', '') or '').lower(), str(getattr(llm, 'backup_model', '') or ''))
    if own[0] == 'none':
        return None
    if own[0]:
        choices.append(own)
    named = parse_choice(app_settings.get('COGNITRIX_BACKUP_MODEL', ''))
    if named[0]:
        choices.append(named)
    choices.extend((p, '') for p in AUTO_ORDER)
    rules = worker_rules.get()
    for provider, picked in choices:
        model = picked or settings.get_default_model(provider)
        if not model or not _usable(provider):
            continue
        if rules:
            from cognitrix.providers.catalog import allowed

            if not allowed(provider, rules):
                continue
        # The same provider only helps when someone picked another model on purpose.
        if provider == primary and (not picked or model == llm.model):
            continue
        try:
            candidate = LLM(
                provider=provider, model=model, temperature=llm.temperature,
                max_tokens=llm.max_tokens, reasoning_effort=llm.reasoning_effort,
            )
        except Exception:
            logger.debug('Backup model %s:%s could not be built', provider, model, exc_info=True)
            continue
        if candidate.response_format is None and getattr(llm, 'response_format', None):
            candidate.response_format = llm.response_format
        if known_down(candidate):
            continue
        return candidate
    return None


def notice(llm: Any, backup: Any, reason: str) -> str:
    return (f'_{provider_label(llm.provider)} {REASON_TEXT.get(reason, "failed")}, '
            f'so this reply uses {backup.model} ({provider_label(backup.provider)})._\n\n')


def provider_label(provider: str) -> str:
    names = {
        'openai': 'OpenAI', 'chatgpt': 'ChatGPT', 'anthropic': 'Anthropic', 'google': 'Google',
        'openrouter': 'OpenRouter', 'bedrock': 'Amazon Bedrock', 'groq': 'Groq', 'cerebras': 'Cerebras', 'ollama': 'Ollama',
        'together': 'Together', 'cohere': 'Cohere',
    }
    return names.get((provider or '').lower(), (provider or 'The provider').title())


def first_time(llm: Any, reason: str) -> bool:
    """True once per person, provider and reason every few hours."""
    from cognitrix import usage

    owner = usage.current_owner() or {}
    key = (str(owner.get('user_id') or ''), (llm.provider or '').lower(), reason)
    now = time.monotonic()
    if _notified.get(key, 0) > now:
        return False
    _notified[key] = now + NOTIFY_EVERY_SECONDS
    return True


async def tell_owner(llm: Any, backup: Any, reason: str) -> None:
    """One Inbox alert saying which provider failed and what took over."""
    from cognitrix import usage

    owner = usage.current_owner() or {}
    user_id = str(owner.get('user_id') or '')
    if not user_id:
        return
    fix = {
        KEY: 'Check its key in Settings, Models and keys.',
        CREDIT: 'Add credit with the provider, or change the agent to another model.',
        RATE: 'It will be tried again in a few minutes.',
        DOWN: 'It will be tried again in a few minutes.',
    }.get(reason, '')
    try:
        from cognitrix.tasks.automation import create_notification

        await create_notification(
            user_id,
            f'{provider_label(llm.provider)} {REASON_TEXT.get(reason, "failed")}',
            f'Your agents are using {backup.model} ({provider_label(backup.provider)}) as a backup '
            f'instead of {llm.model}. {fix}'.strip(),
            link='/settings/models',
        )
    except Exception:
        logger.debug('Could not post the backup model alert', exc_info=True)


def active() -> bool:
    return _in_backup.get()


class using_backup:
    """Marks calls made on a backup so a failing backup is not backed up again."""

    def __enter__(self):
        self._token = _in_backup.set(True)
        return self

    def __exit__(self, *exc):
        _in_backup.reset(self._token)
        return False
