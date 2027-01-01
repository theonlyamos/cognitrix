"""A backup model for when a provider fails.

When an agent's provider says the key is wrong, out of credit, rate limited
(after the usual retries) or is down, the same request is sent to a backup
model instead of ending the turn with an error.

Which backup: the agent's own (``llm.backup_provider`` / ``llm.backup_model``),
else the one named in Settings (``COGNITRIX_BACKUP_MODEL``, "provider:model"),
else the first other provider that has a saved key, on its default model.
Agents on a coding agent CLI may fall back to a non-harness API backup model
when the CLI fails before producing output or tool calls.

A failed provider is remembered for a while (``_down``) so the next steps of
the same turn go straight to the backup instead of failing and waiting again.
The person is told once per provider and reason: a line in the reply and an
Inbox alert.
"""
from __future__ import annotations

import contextvars
import functools
import hashlib
import logging
import os
import re
import time
from typing import Any

logger = logging.getLogger('cognitrix.log')

AUTO_ORDER = ('anthropic', 'openai', 'google', 'vertex', 'openrouter', 'bedrock', 'groq', 'cerebras', 'together', 'cohere')
"""Providers tried, in this order, when no backup was named."""

CLI_AUTO_ORDER = ('claude-code', 'codex', 'antigravity-cli', 'copilot-cli', 'opencode')
"""Signed-in CLI harnesses tried when host CLIs are allowed."""

KEY, CREDIT, RATE, DOWN, PERMISSION = 'key', 'credit', 'rate', 'down', 'permission'
# Credit/quota exhaustion defaults to a 10-minute per-(provider, key) cooldown
# (overridable via COGNITRIX_PROVIDER_CREDIT_COOLDOWN_SECONDS).
# Only HTTP 401 (KEY) and billing exhaustion (CREDIT) are key-wide; HTTP 403
# and text-only auth/permission errors (PERMISSION) stay per-model.
COOLDOWN_SECONDS = {KEY: 30 * 60, CREDIT: 10 * 60, PERMISSION: 10 * 60, RATE: 5 * 60, DOWN: 3 * 60}
# Signed-in CLI harnesses frequently hit transient auth/credential-store errors
# right after OS wake from sleep; keep their auth cooldown short so normal runs
# resume quickly once network/OAuth settles.
HARNESS_AUTH_COOLDOWN_SECONDS = 3 * 60
_ACCOUNT_SCOPED_REASONS = frozenset({CREDIT, KEY})
REASON_TEXT = {
    KEY: 'refused its key',
    PERMISSION: 'refused access to this model',
    CREDIT: 'is out of credit',
    RATE: 'is rate limited',
    DOWN: 'is not answering',
}
NOTIFY_EVERY_SECONDS = 6 * 3600

_in_backup: contextvars.ContextVar[bool] = contextvars.ContextVar('cognitrix_in_backup', default=False)
_fallback_sink: contextvars.ContextVar[tuple[list[str], list[Any] | None] | None] = contextvars.ContextVar(
    'cognitrix_backup_fallback_sink', default=None
)
_NO_BACKUP_ATTR = '_backup_ineligible'
_PREFLIGHT_ATTR = '_backup_preflight'
show_notice: contextvars.ContextVar[bool] = contextvars.ContextVar('cognitrix_backup_notice', default=False)
"""Set by a chat turn: the reply may open with a line saying a backup model answered."""
_down: dict[str, tuple[float, str]] = {}
_provider_down: dict[str, tuple[float, str]] = {}
"""In-memory per-(provider, base_url, key_fingerprint) circuit-breaker for account-wide failures (CREDIT/KEY)."""
_notified: dict[tuple[str, str, str], float] = {}

_BILLING_ERROR_CODES = frozenset({
    'insufficient_quota',
    'insufficient_credits',
    'insufficient_balance',
    'billing_hard_limit_reached',
    'billing_not_active',
    'credit_balance_too_low',
    'payment_required',
    'no_credits',
    'out_of_credits',
    'subscription_sharing_usage_limit_exceeded',
})
_BILLING_CODE_RE = re.compile(
    r'\b(?:' + '|'.join(sorted(_BILLING_ERROR_CODES)) + r')\b',
    re.I,
)

# Explicit rate-limit / per-window signals (e.g. Gemini per-minute / per-day 429s
# that say "exceeded your current quota ... Quota exceeded for metric ... per minute"
# with status RESOURCE_EXHAUSTED). Always transient RATE, never key-wide CREDIT.
_RATE_LIMIT_SIGNAL = re.compile(
    r'resource[_ ]exhausted'
    r'|quota exceeded for metric'
    r'|\bmetric\s*:'
    r'|(?:quota|limit|requests?|tokens?)[^\n]{0,80}\bper[- ]?(?:minute|min|second|sec|hour|day)\b'
    r'|\bper[- ]?(?:minute|min|second|sec|hour|day)\b[^\n]{0,80}(?:quota|limit|exceeded)'
    r'|\b(?:rpm|tpm|rpd|tpd)\b',
    re.I,
)

# Credit/billing text signals (separated from HTTP 402 matching so an unrelated
# 400 validation error mentioning "line 402" is never misclassified as out-of-credit,
# and excluding generic quota/billing-details text that Gemini emits on 429 RPM limits).
_CREDIT_TEXT = re.compile(
    r'insufficient[_ ]quota'
    r'|insufficient (?:credit|credits|balance|funds)'
    r'|credit balance(?: is)? too low|credit balance'
    r'|(?:have )?no credits? remaining|out of credits?|zero credits? remaining'
    r'|requires more credits|can only afford [\d,]+(?:\s+tokens?)?'
    # "billing" alone is not enough: a refused request can mention a field of that name.
    r'|billing[_ ](?:hard[_ ])?limit|billing[_ ]not[_ ]active'
    r'|payment required'
    r'|reached (?:its|your) usage limit'
    r'|is out of usage\b',
    re.I,
)
_HTTP_401 = re.compile(
    r'(?:^\s*|\b(?:http|status(?:[_ ]code)?|error(?:[_ ]code)?|code)[:\s=]+)401\b|\b401\s+unauthori[sz]ed\b',
    re.I,
)
_HTTP_402 = re.compile(
    r'(?:^\s*|\b(?:http|status(?:[_ ]code)?|error(?:[_ ]code)?|code)[:\s=]+)402\b|\b402\s+payment\b',
    re.I,
)
_HTTP_403 = re.compile(
    r'(?:^\s*|\b(?:http|status(?:[_ ]code)?|error(?:[_ ]code)?|code)[:\s=]+)403\b'
    r'|\b403\s+(?:forbidden|permission[_ ]denied)\b',
    re.I,
)
_HTTP_429 = re.compile(
    r'(?:^\s*|\b(?:http|status(?:[_ ]code)?|error(?:[_ ]code)?|code)[:\s=]+)429\b|\b429\s+too\s+many\b',
    re.I,
)
_CREDIT = re.compile(f'{_HTTP_402.pattern}|{_CREDIT_TEXT.pattern}', re.I)
_KEY = re.compile(
    r'invalid[_ ]api[_ ]key|incorrect api key|invalid x-api-key|authentication[_ ]error'
    r'|authentication required|authentication failed|not logged in|login required|sign in to [^\n]{1,60} first'
    r'|unauthori[sz]ed|api key (?:not valid|expired|is invalid)|permission[_ ]denied', re.I)
_RATE = re.compile(
    r'\b429\b|rate[_ -]?limit|too many requests|resource[_ ]exhausted'
    r'|quota exceeded for metric|exceeded your current quota|quota exceeded',
    re.I,
)
_DOWN = re.compile(
    r'\b50[0234]\b|\b529\b|overloaded|service unavailable|bad gateway|gateway time-?out|internal server error'
    r'|connection error|connection refused|connection reset|could not connect|failed to connect|unable to connect'
    r'|fetch failed|socket hang up|network(?: is)? unreachable|timed out|timeout'
    r'|econnrefused|econnreset|enetunreach|ehostunreach|etimedout|eai_again|enotfound'
    r'|name or service not known|temporary failure in name resolution|getaddrinfo', re.I)


def _collect_body(obj: Any, codes: set[str], texts: list[str]) -> None:
    if isinstance(obj, list):
        for item in obj:
            _collect_body(item, codes, texts)
        return
    if isinstance(obj, dict):
        for key in ('code', 'type', 'status'):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                codes.add(val.strip().lower())
        for key in ('message', 'detail'):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                texts.append(val.strip())
        nested = obj.get('error')
        if isinstance(nested, (dict, list)):
            _collect_body(nested, codes, texts)
    elif isinstance(obj, str) and obj.strip():
        texts.append(obj.strip())


def _error_parts(error: BaseException) -> tuple[int | None, set[str], str]:
    """Extract (http_status, lowercase_codes, combined_text) from a provider exception."""
    status = getattr(error, 'status_code', None)
    if status is None:
        response = getattr(error, 'response', None)
        status = getattr(response, 'status_code', None)
    codes: set[str] = set()
    texts: list[str] = []
    for attr in ('code', 'type'):
        val = getattr(error, attr, None)
        if isinstance(val, str) and val.strip():
            codes.add(val.strip().lower())
    body = getattr(error, 'body', None)
    if body is not None:
        _collect_body(body, codes, texts)
    msg = str(error or '').strip()
    if msg:
        texts.append(msg)
    return status, codes, ' '.join(texts)


def is_billing_or_quota_error(error: BaseException | str | None) -> bool:
    """True when ``error`` indicates non-transient billing, credit, or quota exhaustion.

    Matches HTTP 402 (including bare/empty-body 402s), explicit structured billing error
    codes or explicit credit/balance exhaustion messages on HTTP 429, and explicit
    credit/balance exhaustion messages on 400/402/403 or plain text. Does NOT match
    transient RPM/TPM/RPD 429 rate limits (including Gemini's RESOURCE_EXHAUSTED /
    per-minute quota messages) or unrelated 400 validation errors.
    """
    if error is None:
        return False
    if isinstance(error, BaseException):
        status, codes, text = _error_parts(error)
        if status == 402:
            return True
        if 'resource_exhausted' in codes or (text and _RATE_LIMIT_SIGNAL.search(text)):
            return False
        if status == 429:
            return bool((codes & _BILLING_ERROR_CODES) or (text and _CREDIT_TEXT.search(text)))
        if codes & _BILLING_ERROR_CODES:
            return True
        if status in (None, 400, 402, 403):
            if text and _CREDIT_TEXT.search(text):
                return True
            if status is None and text and _HTTP_402.search(text):
                return True
        return False
    text = str(error).strip()
    if not text:
        return False
    if _RATE_LIMIT_SIGNAL.search(text):
        return False
    if _HTTP_402.search(text):
        return True
    if _HTTP_429.search(text):
        return bool(_BILLING_CODE_RE.search(text) or _CREDIT_TEXT.search(text))
    return bool(_CREDIT_TEXT.search(text))


def failure_reason(error: BaseException | str | None) -> str:
    """'' when the error is not the provider's fault (a bad request, a refused tool...)."""
    if error is None:
        return ''
    # Credit first: providers answer "429 ... insufficient_quota" or "400 ... credit balance"
    # for an empty balance, and Google/OpenRouter can return a bare HTTP 402.
    if is_billing_or_quota_error(error):
        return CREDIT
    if isinstance(error, BaseException):
        status, _codes, text = _error_parts(error)
        if status == 401:
            return KEY
        if status == 403:
            return PERMISSION
        if status == 429:
            return RATE
        if status in (500, 502, 503, 504, 529):
            return DOWN
    else:
        text = str(error or '')
        if _HTTP_401.search(text):
            return KEY
        if _HTTP_403.search(text):
            return PERMISSION
    if not text:
        return ''
    if _RATE_LIMIT_SIGNAL.search(text):
        return RATE
    for reason, pattern in ((PERMISSION, _KEY), (RATE, _RATE), (DOWN, _DOWN)):
        if pattern.search(text):
            return reason
    return ''


def enabled() -> bool:
    from cognitrix import app_settings

    return app_settings.get_bool('COGNITRIX_BACKUP_ON', True)


_FINGERPRINT_SALT = os.urandom(32)
_FINGERPRINT_ITERATIONS = 100_000


@functools.lru_cache(maxsize=256)
def _derive_key_fingerprint(secret_value: str) -> str:
    return hashlib.pbkdf2_hmac(
        'sha256',
        secret_value.encode('utf-8'),
        _FINGERPRINT_SALT,
        _FINGERPRINT_ITERATIONS,
    ).hex()[:16]


def _key_fingerprint(llm: Any) -> str:
    """Short opaque KDF fingerprint of the credential/account backing ``llm`` (never stores raw keys)."""
    provider = str(getattr(llm, 'provider', '') or '').strip().lower()
    raw = str(getattr(llm, 'api_key', '') or '')
    if provider == 'chatgpt':
        try:
            from cognitrix.providers import chatgpt_plan

            acct = chatgpt_plan.session_key()
            if acct:
                raw = f'chatgpt:{acct}'
        except Exception:
            pass
    if not raw:
        return ''
    return _derive_key_fingerprint(raw)


def _provider_slot(llm: Any) -> str:
    """Per-(provider, base_url, key_fingerprint) slot for account-wide failures (CREDIT/KEY)."""
    provider = str(getattr(llm, 'provider', '') or '').strip().lower()
    base_url = str(getattr(llm, 'base_url', '') or '').strip().rstrip('/').lower()
    return f'{provider}|{base_url}|{_key_fingerprint(llm)}'


def _slot(llm: Any) -> str:
    # Model-scoped slot for per-model failures (RATE/DOWN):
    # a backup may be another model on the same key.
    model = str(getattr(llm, 'model', '') or '').strip()
    return f'{_provider_slot(llm)}|{model}'


def _lookup(table: dict[str, tuple[float, str]], key: str) -> tuple[str, float]:
    hit = table.get(key)
    if not hit:
        return '', 0.0
    remaining = hit[0] - time.monotonic()
    if remaining <= 0:
        table.pop(key, None)
        return '', 0.0
    return hit[1], remaining


def _cooldown_seconds(reason: str, llm: Any = None) -> float:
    if reason == CREDIT:
        from cognitrix import app_settings

        raw = str(app_settings.get('COGNITRIX_PROVIDER_CREDIT_COOLDOWN_SECONDS', '') or '').strip()
        if raw:
            try:
                return max(0.0, float(raw))
            except ValueError:
                pass
    if llm is not None and reason in (KEY, PERMISSION):
        from cognitrix.providers.harness import is_harness

        if is_harness(getattr(llm, 'provider', None)):
            return float(HARNESS_AUTH_COOLDOWN_SECONDS)
    return float(COOLDOWN_SECONDS.get(reason, 180))


def known_down(llm: Any) -> str:
    """The reason this provider failed a moment ago, '' when it should be tried."""
    reason, _ = _lookup(_provider_down, _provider_slot(llm))
    if reason:
        return reason
    reason, _ = _lookup(_down, _slot(llm))
    return reason


def cooldown_remaining(llm: Any) -> tuple[str, float]:
    """(reason, remaining_seconds) when ``llm`` is in cooldown, else ('', 0.0)."""
    reason, remaining = _lookup(_provider_down, _provider_slot(llm))
    if reason:
        return reason, remaining
    return _lookup(_down, _slot(llm))


def mark_down(llm: Any, reason: str, ttl: float | None = None) -> None:
    if not reason:
        return
    duration = _cooldown_seconds(reason, llm) if ttl is None else max(0.0, float(ttl))
    if duration <= 0:
        return
    expires = time.monotonic() + duration
    if reason in _ACCOUNT_SCOPED_REASONS:
        _provider_down[_provider_slot(llm)] = (expires, reason)
    else:
        _down[_slot(llm)] = (expires, reason)


def clear(provider: str | None = None) -> None:
    """Forget failures for one provider (after its key/sign-in changes), or all."""
    if not provider:
        reset()
        return
    target = provider.strip().lower()
    prefix = f'{target}|'
    for table in (_down, _provider_down):
        for key in [k for k in table if k.startswith(prefix)]:
            table.pop(key, None)
    for key in [k for k in _notified if k[1] == target]:
        _notified.pop(key, None)


def reset() -> None:
    """Forget failures (tests, and after keys change in Settings)."""
    _down.clear()
    _provider_down.clear()
    _notified.clear()


def parse_choice(value: str | None) -> tuple[str, str]:
    """'provider:model' (or 'acp:<slug>[:model|/model]', or just 'provider') -> (provider, model)."""
    text = str(value or '').strip()
    if not text:
        return '', ''
    if text.lower().startswith('acp:'):
        rest = text[4:]
        slash_idx = rest.find('/')
        colon_idx = rest.find(':')
        if slash_idx != -1 and (colon_idx == -1 or slash_idx < colon_idx):
            slug, _, model = rest.partition('/')
        elif colon_idx != -1:
            slug, _, model = rest.partition(':')
        else:
            slug, model = rest, ''
        clean_slug = slug.strip().lower()
        if not clean_slug:
            return '', ''
        return f'acp:{clean_slug}', model.strip()
    provider, _, model = text.partition(':')
    return provider.strip().lower(), model.strip()


def _cli_usable(provider: str, model: str = '') -> bool:
    """True when host CLIs are allowed, ``provider`` is installed, not
    explicitly signed out, and not quota-exhausted for ``model``."""
    try:
        from cognitrix.agents import engines as eng
        from cognitrix.common.process_security import HostProcessMode
        from cognitrix.providers import harness
        from cognitrix.tools.utils import caller_host_process_mode
        from cognitrix.usage import harness_limits

        if caller_host_process_mode() != HostProcessMode.TRUSTED_LOCAL:
            return False
        key = harness.harness_key(provider)
        if not key or key not in harness.installed():
            return False
        spec = harness.get_harness(key)
        if spec is None:
            return False
        snap = harness_limits.snapshot(local=True)
        readings = {c['key']: c for c in (snap.get('clis') or []) if isinstance(c, dict) and c.get('key')}
        info = eng.cli_engine(
            key,
            spec.label,
            spec.models,
            installed=True,
            reading=readings.get(key),
            reports_limits=key in harness_limits.PROBED,
        )
        if info.get('signed_in') is False:
            return False
        check_model = model or (spec.models[0] if spec.models else '')
        if harness_limits.blocking(key, check_model).get('blocked'):
            return False
        return True
    except Exception:
        logger.debug('Could not check CLI usability for %s', provider, exc_info=True)
        return False


def _usable(provider: str, model: str = '') -> bool:
    from cognitrix.config import settings
    from cognitrix.providers.harness import is_harness

    if not provider:
        return False
    if is_harness(provider):
        return _cli_usable(provider, model)
    if provider == 'ollama':
        return True
    return settings.has_api_key(provider)


worker_rules: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    'cognitrix_backup_worker_rules', default=None)
"""A swarm worker's provider rules ({'blocked', 'only'}, swarms/service.py):
its turn never moves to a backup on a provider they keep it off."""


def _default_model_for(provider: str) -> str:
    from cognitrix.config import settings
    from cognitrix.providers import harness

    model = settings.get_default_model(provider)
    if model:
        return model
    spec = harness.get_harness(provider)
    return spec.models[0] if (spec and spec.models) else ''


def backup_for(llm: Any) -> Any | None:
    """The LLM to use instead of ``llm``, or None when there is none."""
    from cognitrix import app_settings
    from cognitrix.common.process_security import HostProcessMode
    from cognitrix.providers import harness
    from cognitrix.providers.base import LLM
    from cognitrix.providers.harness import is_harness
    from cognitrix.tools.utils import caller_host_process_mode

    primary = (llm.provider or '').lower()
    if not enabled():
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
    allow_clis = caller_host_process_mode() == HostProcessMode.TRUSTED_LOCAL
    can_cli_failover = allow_clis and (is_harness(primary) or harness.turn.get() is not None)
    if is_harness(primary):
        # Prefer another signed-in non-exhausted CLI before falling back to APIs.
        if can_cli_failover:
            choices.extend((p, '') for p in CLI_AUTO_ORDER)
        choices.extend((p, '') for p in AUTO_ORDER)
    else:
        choices.extend((p, '') for p in AUTO_ORDER)
        if can_cli_failover:
            choices.extend((p, '') for p in CLI_AUTO_ORDER)
    rules = worker_rules.get()
    for provider, picked in choices:
        if is_harness(provider) and not can_cli_failover:
            continue
        model = picked or _default_model_for(provider)
        if not model or not _usable(provider, model):
            continue
        if rules:
            from cognitrix.providers.catalog import allowed

            if not allowed(provider, rules):
                continue
        # The same provider only helps when someone picked another model on purpose.
        if provider == primary and (not picked or model == llm.model):
            continue
        kwargs: dict[str, Any] = {
            'provider': provider,
            'model': model,
            'temperature': llm.temperature,
            'max_tokens': llm.max_tokens,
            'reasoning_effort': llm.reasoning_effort,
        }
        if is_harness(provider) and getattr(llm, 'harness_mode', None):
            kwargs['harness_mode'] = llm.harness_mode
        try:
            candidate = LLM(**kwargs)
        except Exception:
            logger.debug('Backup model %s:%s could not be built', provider, model, exc_info=True)
            continue
        if candidate.response_format is None and getattr(llm, 'response_format', None):
            candidate.response_format = llm.response_format
        if known_down(candidate):
            continue
        return candidate
    return None


def _reason_text(llm: Any, reason: str) -> str:
    from cognitrix.providers.harness import is_harness

    if is_harness(getattr(llm, 'provider', None)):
        if reason in (KEY, PERMISSION):
            return 'needs sign-in'
        if reason == CREDIT:
            return 'is out of usage'
    return REASON_TEXT.get(reason, 'failed')


def notice(llm: Any, backup: Any, reason: str) -> str:
    return (f'_{provider_label(llm.provider)} {_reason_text(llm, reason)}, '
            f'so this reply uses {backup.model} ({provider_label(backup.provider)})._\n\n')


def provider_label(provider: str) -> str:
    from cognitrix.providers.harness import get_harness

    key = (provider or '').lower()
    spec = get_harness(key)
    if spec is not None:
        return spec.label
    names = {
        'openai': 'OpenAI', 'chatgpt': 'ChatGPT', 'anthropic': 'Anthropic', 'google': 'Google',
        'vertex': 'Google Vertex AI', 'openrouter': 'OpenRouter', 'bedrock': 'Amazon Bedrock', 'groq': 'Groq', 'cerebras': 'Cerebras', 'ollama': 'Ollama',
        'together': 'Together', 'cohere': 'Cohere',
    }
    return names.get(key, (provider or 'The provider').title())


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
    from cognitrix.providers.harness import is_harness

    if is_harness(getattr(llm, 'provider', None)) and reason in (KEY, PERMISSION):
        fix = f'Sign in to {provider_label(llm.provider)} on this computer, or it will be tried again in a few minutes.'
    elif is_harness(getattr(llm, 'provider', None)) and reason == CREDIT:
        fix = (
            f'Wait for your {provider_label(llm.provider)} usage limit to reset, '
            'or change the agent to another model.'
        )
    else:
        fix = {
            KEY: 'Check its key in Settings, Models and keys.',
            PERMISSION: 'Check model access or pick another model in Settings, Models and keys.',
            CREDIT: 'Add credit with the provider, or change the agent to another model.',
            RATE: 'It will be tried again in a few minutes.',
            DOWN: 'It will be tried again in a few minutes.',
        }.get(reason, '')
    try:
        from cognitrix.tasks.automation import create_notification

        await create_notification(
            user_id,
            f'{provider_label(llm.provider)} {_reason_text(llm, reason)}',
            f'Your agents are using {backup.model} ({provider_label(backup.provider)}) as a backup '
            f'instead of {llm.model or provider_label(llm.provider)}. {fix}'.strip(),
            link='/settings/models',
        )
    except Exception:
        logger.debug('Could not post the backup model alert', exc_info=True)


def watch_fallback(sink: list[str], llms: list[Any] | None = None) -> contextvars.Token:
    """Register per-call lists that receive the backup provider name (and optionally
    the selected backup LLM instance) on fallback."""
    return _fallback_sink.set((sink, llms))


def unwatch_fallback(token: contextvars.Token) -> None:
    _fallback_sink.reset(token)


def record_fallback(provider: str, llm: Any = None) -> None:
    entry = _fallback_sink.get()
    if entry is not None:
        providers, llms = entry
        providers.append(str(provider or '').lower())
        if llms is not None and llm is not None:
            llms.append(llm)


def mark_after_progress(response: Any) -> Any:
    """Mark an error response as occurring after real output or tool side effects,
    so backup fallback must not replay the request on another model."""
    if response is not None and hasattr(response, '__dict__'):
        response.__dict__[_NO_BACKUP_ATTR] = True
    return response


def allows_fallback(response: Any) -> bool:
    """True when ``response`` failed cleanly before any output or tool execution."""
    return not bool(getattr(response, '__dict__', {}).get(_NO_BACKUP_ATTR, False))


def mark_preflight(response: Any) -> Any:
    """Mark a pre-flight informational chunk emitted before the provider has started."""
    if response is not None and hasattr(response, '__dict__'):
        response.__dict__[_PREFLIGHT_ATTR] = True
    return response


def is_preflight(response: Any) -> bool:
    """True for pre-flight informational chunks that should not block startup fallback."""
    return bool(getattr(response, '__dict__', {}).get(_PREFLIGHT_ATTR, False))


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
