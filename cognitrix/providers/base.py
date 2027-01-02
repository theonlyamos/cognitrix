"""
Provider-agnostic OpenAI-compatible LLM layer.

Runtime config (provider, base_url, api_key, model) from env or CLI.
Groq and Ollama: direct. Others: route through Helicone.
"""
import asyncio
import contextvars
import hashlib
import json
import logging
import os
import re
import sys
import time
import uuid
from contextvars import ContextVar
from typing import Any, TypeAlias
from urllib.parse import urlsplit

from pydantic import Field

from cognitrix.app_settings import get as app_setting
from cognitrix.common.lazy import lazy_module
from cognitrix.db import Model
from cognitrix.errors import ExecutionControlError
from cognitrix.utils import file_to_image_data_uri, image_to_base64
from cognitrix.utils.llm_response import LLMResponse

# The OpenAI SDK loads about a thousand modules; it is imported on the first
# model call (or by the warm-up right after start), not when the app starts.
openai = lazy_module('openai')


def AsyncOpenAI(**kwargs: Any):  # noqa: N802 - reads like the class it makes
    """A new ``openai.AsyncOpenAI`` client."""
    return openai.AsyncOpenAI(**kwargs)


# Cache async OpenAI clients by effective config to avoid per-request overhead.
# Async clients keep the server event loop free during the (long) provider call
# instead of blocking it for every socket read.
_client_cache: dict[tuple[str, str, tuple[tuple[str, str], ...]], tuple[asyncio.AbstractEventLoop | None, Any]] = {}

logging.basicConfig(
    format='%(asctime)s - %(levelname)s - [%(filename)s:%(lineno)d] - %(message)s',
    datefmt='%d-%b-%y %H:%M:%S',
    level=logging.WARNING
)
logger = logging.getLogger('cognitrix.log')

# Defaults for optional fields (overridable via CLI)
DEFAULT_TEMPERATURE = 0.4
# Put in front of a message the person sent while the agent was mid-task, so
# the model reads it as a course correction rather than a fresh request.
STEER_NOTE = '[The user sent this while you were working. Take it into account and carry on.]\n'
DEFAULT_MAX_TOKENS = 8192
# Models that can write much longer replies get more room by default. On
# these, thinking counts toward the same limit, so 8,192 left too little for
# a large file write: the call was cut off and tried again.
LARGE_MAX_TOKENS = 32_000
_LARGE_OUTPUT_MODEL = re.compile(
    r'(^|/)(claude-[a-z]+-[4-9]|gpt-[5-9]|o[3-9](-|$)|gemini-(2\.5|[3-9]|helium\b))', re.I)


def output_token_limit(llm: Any) -> int:
    """Most tokens to ask this model for in one reply.

    A limit set on the agent is used as it is. The default (8,192, which is
    also what agents saved before this had) becomes ``LARGE_MAX_TOKENS`` on
    models known to allow it; others keep 8,192, since asking a model for
    more than it allows is refused.
    """
    try:
        configured = int(getattr(llm, 'max_tokens', 0) or 0)
    except (TypeError, ValueError):
        configured = 0
    if configured and configured != DEFAULT_MAX_TOKENS:
        return configured
    model = str(getattr(llm, 'model', '') or '')
    if _LARGE_OUTPUT_MODEL.search(model) or is_ergo_model(model) or _nemotron_name(model) in _NEMOTRON_CONTEXT:
        return LARGE_MAX_TOKENS
    return DEFAULT_MAX_TOKENS

# Amazon Ergo (Dec 2026): `amazon.ergo-1.0` on Bedrock, called through the
# `global.` / `us.` inference profiles, and `amazon/ergo-1.0` on OpenRouter.
_ERGO_MODEL = re.compile(r'(^|[./])ergo-\d', re.I)


def is_ergo_model(model: str) -> bool:
    """Amazon Ergo, by whichever provider serves it.

    It always reasons (a reasoning_effort of 'none' is refused with a 400),
    reads text only, takes 1M tokens in and writes up to 128K out.
    """
    return bool(_ERGO_MODEL.search(model or ''))


# NVIDIA Nemotron on OpenRouter (Dec 2026). 3.5 Super VL and 3.5 Lightning
# read 1M tokens, 3 Ultra reads 262K. Only Super VL takes images.
_NEMOTRON_CONTEXT: dict[str, int] = {
    'nemotron-3.5-super-vl': 1_000_000,
    'nemotron-3.5-lightning': 1_000_000,
    'nemotron-3-ultra-550b-a55b': 262_144,
}
_NEMOTRON_TEXT_ONLY = ('nemotron-3.5-lightning', 'nemotron-3-ultra-550b-a55b')


def _nemotron_name(model: str) -> str:
    """`nvidia/nemotron-3.5-lightning:free` -> `nemotron-3.5-lightning`."""
    return (model or '').lower().rsplit('/', 1)[-1].split(':', 1)[0]


# Models that read text only: images and screenshots go in as a note instead.
def text_only_model(model: str) -> bool:
    return is_ergo_model(model) or _nemotron_name(model) in _NEMOTRON_TEXT_ONLY


def sees_images(llm: Any) -> bool:
    """True when images can be sent to this LLM."""
    return bool(getattr(llm, 'is_multimodal', True)) and not text_only_model(str(getattr(llm, 'model', '') or ''))


# Bedrock's OpenAI-compatible endpoint. The region is part of the address:
# change it under Settings, Models and keys, Amazon Bedrock address.
BEDROCK_DEFAULT_BASE_URL = 'https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1'

# Well-known base URLs when env does not provide them
_DEFAULT_BASE_URLS: dict[str, str] = {
    'groq': 'https://api.groq.com/openai/v1',
    'ollama': 'http://localhost:11434/v1',
    'openrouter': 'https://openrouter.ai/api/v1',
    'openai': 'https://api.openai.com/v1',
    'cerebras': 'https://api.cerebras.ai/v1',
    'google': 'https://generativelanguage.googleapis.com/v1beta/openai/v1',
    'anthropic': 'https://api.anthropic.com/v1/',
    # Amazon Bedrock, signed in with a Bedrock API key (sent as a bearer token).
    'bedrock': BEDROCK_DEFAULT_BASE_URL,
    # A ChatGPT Plus/Pro plan (chatgpt_plan.py). Always this URL, never overridden.
    'chatgpt': 'https://api.openai.com/v1',
}

# Conservative per-provider context windows (tokens) used for prompt budgeting
# when LLM.context_window is not set explicitly.
_PROVIDER_CONTEXT_WINDOWS: dict[str, int] = {
    'google': 1_000_000,
    'gemini': 1_000_000,
    'anthropic': 200_000,
    'openai': 128_000,
    'chatgpt': 128_000,
    'groq': 128_000,
    'openrouter': 128_000,
    'bedrock': 128_000,
    # Gemini on Google Vertex AI.
    'vertex': 1_000_000,
    'ollama': 32_000,
    # Coding agent CLIs that don't say (Claude Code and Codex usually do).
    'claude-code': 200_000,
    'antigravity-cli': 1_000_000,
}


def _env_key(provider: str, suffix: str) -> str:
    """Derive env key from provider: e.g. OPENROUTER_BASE_URL."""
    return f"{provider.upper()}_{suffix}"


# Optional per-request token tally, set by callers that report usage (the
# OpenAI-compatible /v1 endpoint). None means nobody is counting.
usage_sink: ContextVar[dict | None] = ContextVar('cognitrix_usage_sink', default=None)


def _usage_counts(raw: Any) -> dict[str, int]:
    """Token counts from an OpenAI-style usage object, cache reads included."""
    counts = {
        'prompt_tokens': getattr(raw, 'prompt_tokens', 0) or 0,
        'completion_tokens': getattr(raw, 'completion_tokens', 0) or 0,
    }
    details = getattr(raw, 'prompt_tokens_details', None)
    cached = getattr(details, 'cached_tokens', None) if details is not None else None
    if isinstance(cached, int) and cached > 0:
        counts['cached_tokens'] = cached
    return counts


def record_usage(usage: dict | None) -> None:
    from cognitrix import usage as usage_log

    usage_log.log(usage)
    sink = usage_sink.get()
    if sink is None or not usage:
        return
    for key in ('prompt_tokens', 'completion_tokens', 'cached_tokens', 'cache_write_tokens'):
        if key not in usage and key not in ('prompt_tokens', 'completion_tokens'):
            continue
        try:
            sink[key] = sink.get(key, 0) + int(usage.get(key) or 0)
        except (TypeError, ValueError):
            pass


class StreamTimer:
    """How quickly one streamed model call answered, timed with time.monotonic.

    Started just before the request is sent. ``event()`` marks every event or
    chunk read from the stream and ``text()`` each non-empty answer text delta
    (not reasoning, not tool arguments). ``finish()`` logs one line on the
    usage logger and returns the fields, which go out with the call's usage
    (``record_usage``) and on the reply (``LLMResponse.timing``):

    - ``open_ms``: until the provider accepted the request (headers back)
    - ``first_event_ms``: until the first event of any kind
    - ``ttft_ms``: until the first non-empty answer text (None if none came)
    - ``stream_ms``: the whole call, until the stream ended

    Retries before the stream opened count toward all of them.
    """

    __slots__ = ('provider', 'model', 'started', 'opened', 'first_event', 'first_text', 'service_tier', 'done')

    def __init__(self, provider: str = '', model: str = ''):
        from cognitrix import usage as usage_log

        noted_provider, noted_model = usage_log.current_model()
        self.provider = str(provider or noted_provider or '')
        self.model = str(model or noted_model or '')
        self.started = time.monotonic()
        self.opened: float | None = None
        self.first_event: float | None = None
        self.first_text: float | None = None
        self.service_tier: str | None = None
        self.done: dict[str, Any] | None = None

    def open(self) -> None:
        if self.opened is None:
            self.opened = time.monotonic()

    def event(self) -> None:
        if self.first_event is None:
            self.first_event = time.monotonic()

    def text(self) -> None:
        if self.first_text is None:
            self.first_text = time.monotonic()
            if self.first_event is None:
                self.first_event = self.first_text

    def tier(self, value: Any) -> None:
        if value and isinstance(value, str):
            self.service_tier = value

    def _ms(self, at: float | None) -> int | None:
        return None if at is None else int(round((at - self.started) * 1000))

    def finish(self, error: bool = False, usage: dict | None = None) -> dict[str, Any]:
        """The timing fields; logged once, the first time this is called."""
        if self.done is not None:
            return self.done
        fields: dict[str, Any] = {
            'open_ms': self._ms(self.opened),
            'first_event_ms': self._ms(self.first_event),
            'ttft_ms': self._ms(self.first_text),
            'stream_ms': self._ms(time.monotonic()),
        }
        if self.service_tier:
            fields['service_tier'] = self.service_tier
        self.done = fields
        logger.info(
            'Model call timing: provider=%s model=%s open_ms=%s first_event_ms=%s ttft_ms=%s stream_ms=%s '
            'service_tier=%s%s',
            self.provider, self.model, fields['open_ms'], fields['first_event_ms'], fields['ttft_ms'],
            fields['stream_ms'], self.service_tier or '-', ' error=1' if error else '',
        )
        try:
            from cognitrix.common import timing_log

            counts = usage if isinstance(usage, dict) else {}
            timing_log.emit('model_call', **{
                'provider': self.provider, 'model': self.model, **fields,
                'service_tier': self.service_tier, 'error': bool(error),
                **{k: counts.get(k) for k in ('prompt_tokens', 'completion_tokens', 'cached_tokens', 'cache_write_tokens')},
            })
        except Exception:
            pass
        return fields

    def record(self, response: Any, usage: dict | None) -> None:
        """Finish, put the fields on ``response`` and record ``usage`` with them."""
        fields = self.finish(usage=usage)
        try:
            response.timing = dict(fields)
        except Exception:
            pass
        if usage:
            record_usage({**usage, **{k: v for k, v in fields.items() if v is not None}})


class ProviderKeyDestinationError(ValueError):
    """A server-held provider key would be sent to a base URL the server does not trust."""


def _normalize_base_url(url: str | None) -> str:
    return (url or '').strip().rstrip('/').lower()


_KEY_ENV_SUFFIXES = ('_API_KEY', '_ACCESS_TOKEN', '_TOKEN')


def _server_held_keys() -> dict[str, set[str]]:
    """Map every provider key the server holds to the providers it belongs to.

    Covers <PROVIDER>_API_KEY style env vars and the keys known to settings,
    so a key is recognised however it was configured.
    """
    from cognitrix.config import settings
    from cognitrix.providers.saved_keys import saved_providers

    held: dict[str, set[str]] = {}
    for provider in set(_DEFAULT_BASE_URLS) | {'together', 'cohere', 'groq', 'cerebras', 'vertex'}:
        try:
            value = settings.get_api_key(provider)
        except Exception:
            value = ''
        if value:
            held.setdefault(value, set()).add(provider)
    for provider, value in saved_providers().items():
        held.setdefault(value, set()).add(provider)
    return held


def _trusted_base_urls(providers: set[str]) -> set[str]:
    """Base URLs a server-held key may be sent to.

    That is the operator's <PROVIDER>_BASE_URL (or the built-in default) for
    the key's own provider, plus any extra URLs listed in
    COGNITRIX_TRUSTED_BASE_URLS (comma-separated).
    """
    trusted: set[str] = set()
    for provider in providers:
        for candidate in (
            app_setting(_env_key(provider, 'BASE_URL')),
            _DEFAULT_BASE_URLS.get(provider),
        ):
            if candidate:
                trusted.add(_normalize_base_url(candidate))
    extra = app_setting('COGNITRIX_TRUSTED_BASE_URLS', '').replace('\n', ',')
    trusted.update(_normalize_base_url(u) for u in extra.split(',') if u.strip())
    return trusted


def assert_key_destination_allowed(base_url: str, api_key: str) -> None:
    """Refuse to send a server-held provider key to an untrusted base URL.

    Agents can be created by any logged-in user with their own `base_url`.
    Without this check the server would attach its own provider key to a
    request to whatever host the user picked.
    """
    if not api_key:
        return
    from cognitrix.providers import vertex

    if api_key == vertex.TOKEN_PLACEHOLDER:
        # Stands for a Vertex access token: it only ever goes to Vertex.
        if vertex.is_vertex_url(base_url):
            return
        raise ProviderKeyDestinationError(
            f"base_url '{base_url}' is not a Google Vertex AI address. Vertex AI access tokens "
            "only go to aiplatform.googleapis.com."
        )
    owners = _server_held_keys().get(api_key)
    if owners and vertex.PROVIDER in owners:
        owners = owners - {vertex.PROVIDER}
        if not owners:
            # The service-account key file is never sent anywhere as a key.
            raise ProviderKeyDestinationError(
                "The Google Vertex AI service-account key file can't be used as an api_key."
            )
    if not owners:
        return  # caller-supplied key: theirs to send wherever they like
    if _normalize_base_url(base_url) in _trusted_base_urls(owners):
        return
    raise ProviderKeyDestinationError(
        f"base_url '{base_url}' is not a trusted endpoint for the server's "
        f"{'/'.join(sorted(owners))} key. Supply your own api_key for a custom "
        "base_url, or ask an admin to add it under Settings, Models and keys, Other trusted addresses."
    )


class MissingApiKey(ValueError):
    """The provider needs a key and none is set (Settings, env or saved keys)."""


def provider_key_missing(provider: str) -> bool:
    """True when `provider` (or AI_PROVIDER when empty) has no key to use yet."""
    try:
        _resolve_runtime_config(provider)
    except MissingApiKey:
        return True
    except Exception:
        return False
    return False


def _resolve_runtime_config(provider: str, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    Resolve runtime config from env and overrides.
    Provider name drives env keys: <PROVIDER>_BASE_URL, <PROVIDER>_API_KEY, <PROVIDER>_MODEL.
    AI_PROVIDER used when provider not explicitly passed.
    """
    from cognitrix.config import settings
    from cognitrix.providers.saved_keys import get_saved_key

    provider = str(provider).strip().lower()
    overrides = overrides or {}

    # Resolve provider: explicit or AI_PROVIDER
    effective_provider = provider or app_setting('AI_PROVIDER', 'openrouter').lower()

    if effective_provider == 'chatgpt':
        return _chatgpt_plan_config(overrides)
    if effective_provider == 'vertex':
        # A service-account file, not a key: the address is fixed to Vertex
        # and the token is fetched per request (providers/vertex.py).
        from cognitrix.providers import vertex

        return vertex.runtime_config(overrides, DEFAULT_TEMPERATURE, DEFAULT_MAX_TOKENS)

    from cognitrix.providers import harness

    if harness.is_harness(effective_provider) or effective_provider in harness.REMOVED_HARNESSES:
        # A coding agent CLI that signs itself in (harness.py): no key, no URL.
        return {
            'provider': effective_provider,
            'base_url': '',
            'api_key': harness.PLACEHOLDER_KEY,
            'model': overrides.get('model') or '',
            'temperature': DEFAULT_TEMPERATURE,
            'max_tokens': overrides.get('max_tokens') or DEFAULT_MAX_TOKENS,
        }

    base_url = (
        overrides.get('base_url')
        or app_setting(_env_key(effective_provider, 'BASE_URL'))
        or _DEFAULT_BASE_URLS.get(effective_provider, '')
    )
    api_key = (
        overrides.get('api_key')
        or settings.get_api_key(effective_provider)
        or get_saved_key(effective_provider)
        # A local Ollama ignores the key, but the OpenAI client needs one.
        or ('ollama' if effective_provider == 'ollama' else '')
    )
    model = (
        overrides.get('model')
        or settings.get_default_model(effective_provider)
    )
    temperature = overrides.get('temperature')
    if temperature is None:
        temperature = DEFAULT_TEMPERATURE
    max_tokens = overrides.get('max_tokens')
    if max_tokens is None:
        max_tokens = DEFAULT_MAX_TOKENS

    # Validate required fields with clear errors
    if not base_url:
        raise ValueError(
            f"Missing base_url for provider '{effective_provider}'. "
            "Set its address in Settings, Models and keys, or pass base_url."
        )
    if not api_key:
        raise MissingApiKey(
            f"Missing api_key for provider '{effective_provider}'. "
            "Add a key in Settings, Models and keys, or pass api_key."
        )
    if not model:
        raise ValueError(
            f"Missing model for provider '{effective_provider}'. "
            "Pick a model for the agent, or pass model."
        )

    assert_key_destination_allowed(base_url, api_key)

    config: dict[str, Any] = {
        'provider': effective_provider,
        'base_url': base_url,
        'api_key': api_key,
        'model': model,
        'temperature': temperature,
        'max_tokens': max_tokens,
    }
    for k in ('extra_headers', 'extra_body', 'response_format'):
        if k in overrides and overrides[k] is not None:
            config[k] = overrides[k]
    return config


def _chatgpt_plan_config(overrides: dict[str, Any]) -> dict[str, Any]:
    """Config for the ChatGPT plan provider.

    The key is a placeholder: chatgpt_plan reads the signed-in token just
    before each request. The base URL is fixed so the token can only ever go
    to OpenAI, whatever an agent's settings say.
    """
    from cognitrix.config import settings
    from cognitrix.providers import chatgpt_plan

    config: dict[str, Any] = {
        'provider': 'chatgpt',
        'base_url': chatgpt_plan.API_BASE,
        'api_key': chatgpt_plan.TOKEN_PLACEHOLDER,
        'model': overrides.get('model') or settings.get_default_model('chatgpt'),
        'temperature': DEFAULT_TEMPERATURE,
        'max_tokens': overrides.get('max_tokens') or DEFAULT_MAX_TOKENS,
    }
    if overrides.get('response_format') is not None:
        config['response_format'] = overrides['response_format']
    return config


_OPENAI_REASONING_MODEL = re.compile(r'^(gpt-(?:[5-9]|\d{2,})|o\d)')


def _is_openai_reasoning_model(model: str) -> bool:
    """GPT-5.x and o-series models reject a custom temperature."""
    name = (model or '').lower().rsplit('/', 1)[-1]
    return bool(_OPENAI_REASONING_MODEL.match(name)) and '-chat' not in name


_CLAUDE_VERSION = re.compile(r'^claude-(?:opus|sonnet|haiku|fable|mythos)-(\d+)(?:-(\d{1,2}))?(?!\d)')
# "claude-sonnet-4.6" is accepted and sent as "claude-sonnet-4-6"
# (anthropic_native.api_model_id); read it the same way here.
_CLAUDE_DOTTED = re.compile(r'^(claude-(?:opus|sonnet|haiku|fable|mythos)-\d+)\.(\d{1,2})(?!\d)')


def _claude_name(model: str) -> str:
    """A Claude model id in Anthropic's dashed form, without any vendor prefix."""
    return _CLAUDE_DOTTED.sub(r'\1-\2', (model or '').strip().lower().rsplit('/', 1)[-1])


# Vertex AI MaaS / partner models whose context window differs from Vertex's 1M Gemini default.
_VERTEX_MODEL_CONTEXT: dict[str, int] = {
    'openai/gpt-oss-120b-maas': 131_072,
    'google/gemma-4-26b-a4b-it-maas': 262_144,
    'xai/grok-4.7': 524_288,
    'xai/grok-4.6': 524_288,
}


def _model_context_window(provider: str, model: str) -> int:
    """Context window for models known to differ from their provider's default.

    0 when the model is not recognised, so the provider default applies.
    Claude Opus/Sonnet 4.6 and later, and every 5.x model, read 1M tokens;
    older ones (Haiku 4.5, Sonnet 4.5, claude-3) stay at 200k. Amazon Ergo
    reads 1M wherever it is served; NVIDIA Nemotron per _NEMOTRON_CONTEXT;
    Vertex MaaS/partner models per _VERTEX_MODEL_CONTEXT.
    """
    if is_ergo_model(model):
        return 1_000_000
    if _nemotron_name(model) in _NEMOTRON_CONTEXT:
        return _NEMOTRON_CONTEXT[_nemotron_name(model)]
    if (provider or '').strip().lower() == 'vertex':
        key = (model or '').strip().lower()
        if key and '/' not in key:
            key = f'google/{key}'
        return _VERTEX_MODEL_CONTEXT.get(key, 0)
    if provider != 'anthropic':
        return 0
    name = _claude_name(model)
    m = _CLAUDE_VERSION.match(name)
    if not m:
        return 0
    version = (int(m.group(1)), int(m.group(2) or 0))
    if version >= (5, 0) or (version >= (4, 6) and 'haiku' not in name):
        return 1_000_000
    return 0


# Anthropic's tuned compaction level for its 1M-context models: Claude Code
# compacts these near 400k tokens by default instead of near the full 1M,
# because later requests stay smaller and long chats cost less
# (code.claude.com/docs/en/model-config, "Compaction near 400K on a 1M model").
ANTHROPIC_1M_COMPACT_WINDOW = 400_000


def _anthropic_rejects_temperature(model: str) -> bool:
    """Claude Opus 4.7 and every later model reject `temperature` with a 400.

    Older names (claude-3-*, Sonnet/Haiku 4.5, Opus 4.6 and earlier) still
    accept it. Names we can't parse keep it, so behaviour is unchanged.
    """
    m = _CLAUDE_VERSION.match(_claude_name(model))
    if not m:
        return False
    major, minor = int(m.group(1)), int(m.group(2) or 0)
    return (major, minor) >= (4, 7)


_OPENAI_API_HOST = re.compile(r'^(?:[a-z0-9-]+\.)?api\.openai\.com$')
_PROMPT_CACHE_KEY_MAX = 64
_PROMPT_CACHE_KEY_DIGEST_HEX = 32


def _is_official_openai_api(llm: Any) -> bool:
    """True when ``llm`` targets OpenAI's official API with an API key.

    Excludes the ChatGPT plan provider (``chatgpt``), every non-OpenAI
    provider, and custom OpenAI-compatible third-party base URLs.
    """
    if str(getattr(llm, 'provider', '') or '').strip().lower() != 'openai':
        return False
    base = _normalize_base_url(getattr(llm, 'base_url', ''))
    if not base:
        return False
    if base == _DEFAULT_BASE_URLS['openai']:
        return True
    try:
        parsed = urlsplit(base)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme != 'https' or port not in (None, 443):
        return False
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return False
    host = (parsed.hostname or '').lower()
    if not _OPENAI_API_HOST.match(host):
        return False
    return parsed.path.rstrip('/') == '/v1'


def _prompt_cache_scope() -> tuple[str, str, str]:
    """(scope_kind, primary_id, owner_id) for the active turn, or ('', '', '').

    Prefers the active agent (isolated by owner when present) so chats and
    tool-loop rounds of the same agent share its system-prompt and tool-list
    cache shard, falling back to the active session when no agent id is set.
    Public-link sessions shard by session id so independent anonymous visitors
    do not contend on one cache shard. An explicit agent-less usage owner
    (``usage.set_owner(user_id, None)``) never inherits an outer
    ``live_session`` or execution context.
    Reads ``sessions.base`` and ``tools.utils`` only if already loaded so
    provider code never introduces circular imports.
    """
    from cognitrix import usage as usage_log

    sessions_mod = sys.modules.get('cognitrix.sessions.base')
    live_var = getattr(sessions_mod, 'live_session', None)
    live = live_var.get() if live_var is not None else None

    owner = usage_log.current_owner()
    if owner is not None:
        user_id = str(owner.get('user_id') or '').strip()
        agent_id = str(owner.get('agent_id') or '').strip()
        if not agent_id:
            return '', '', ''
        if live is not None and getattr(live, 'public_link_id', None):
            live_agent_id = str(getattr(live, 'agent_id', '') or '').strip()
            live_user_id = str(getattr(live, 'user_id', '') or '').strip()
            if (not live_agent_id or live_agent_id == agent_id) and (
                not live_user_id or live_user_id == user_id
            ):
                live_session_id = str(getattr(live, 'id', '') or '').strip()
                return ('s', live_session_id, user_id) if live_session_id else ('', '', '')
        return 'a', agent_id, user_id

    user_id = ''
    agent_id = ''
    session_id = ''

    if live is not None:
        session_id = str(getattr(live, 'id', '') or '').strip()
        user_id = str(getattr(live, 'user_id', '') or '').strip()
        if getattr(live, 'public_link_id', None):
            return ('s', session_id, user_id) if session_id else ('', '', '')
        agent_id = str(getattr(live, 'agent_id', '') or '').strip()

    if not (agent_id and user_id):
        tools_mod = sys.modules.get('cognitrix.tools.utils')
        ctx_fn = getattr(tools_mod, 'current_execution_context', None)
        if callable(ctx_fn):
            try:
                ctx = ctx_fn()
            except Exception:
                ctx = None
            if ctx is not None:
                if not agent_id:
                    agent_id = str(getattr(ctx, 'agent_id', '') or '').strip()
                if not session_id:
                    session_id = str(getattr(ctx, 'session_id', '') or '').strip()
                if not user_id:
                    user_id = str(getattr(ctx, 'user_id', '') or '').strip()

    if agent_id:
        return 'a', agent_id, user_id
    if session_id:
        return 's', session_id, user_id
    return '', '', ''


def prompt_cache_key_for(llm: Any) -> str | None:
    """Deterministic OpenAI ``prompt_cache_key`` (<= 64 chars, no raw PII), or None.

    Only populated for official OpenAI API-key requests when a stable agent or
    session context is active. Always hashed so arbitrarily long or sensitive
    identifiers stay bounded and opaque.
    """
    if not _is_official_openai_api(llm):
        return None
    scope, primary_id, user_id = _prompt_cache_scope()
    if not scope or not primary_id:
        return None
    payload = json.dumps([scope, primary_id, user_id], separators=(',', ':'), ensure_ascii=True)
    digest = hashlib.sha256(payload.encode('utf-8')).hexdigest()[:_PROMPT_CACHE_KEY_DIGEST_HEX]
    return f'cognitrix:{scope}:{digest}'[:_PROMPT_CACHE_KEY_MAX]


def _apply_provider_param_rules(llm: 'LLM', params: dict[str, Any]) -> dict[str, Any]:
    """Adapt request params to what the provider's API accepts.

    OpenAI deprecated `max_tokens` in favour of `max_completion_tokens`, and
    GPT-5.x / o-series models reject `max_tokens` outright. They also only
    accept the default temperature, so it is left out for them. Official
    OpenAI API-key requests also get a bounded `prompt_cache_key` when a
    stable agent/session context is active. Newer Claude models reject
    `temperature` too, and Anthropic rejects `json_object`. Amazon Ergo can't
    stop reasoning, so 'none'/'minimal' become its lightest level, 'low'.
    Bedrock's endpoint takes `max_completion_tokens`. 'max' effort is native
    to Anthropic's Messages API; OpenAI clamps it to 'xhigh', Vertex applies
    its own rules, and other providers clamp to 'high'.
    """
    if is_ergo_model(llm.model) and params.get('reasoning_effort') in ('none', 'minimal'):
        params['reasoning_effort'] = 'low'
    if llm.provider == 'vertex':
        from cognitrix.providers import vertex

        return vertex.apply_param_rules(params)
    if llm.provider == 'bedrock':
        if 'max_tokens' in params:
            params['max_completion_tokens'] = params.pop('max_tokens')
        if params.get('reasoning_effort') == 'max':
            params['reasoning_effort'] = 'high'
        return params
    if llm.provider == 'anthropic':
        if _anthropic_rejects_temperature(llm.model):
            params.pop('temperature', None)
        if params.get('reasoning_effort') == 'max':
            # Native Messages API handles 'max' directly (anthropic_native.build_params);
            # the OpenAI-compatible fallback endpoint caps at 'high'.
            params['reasoning_effort'] = 'high'
        # Anthropic's OpenAI-compatible endpoint only accepts strict
        # `json_schema` formats and rejects `json_object` with a 400. Callers
        # that ask for json_object already parse JSON out of the text, so
        # leaving it out is safe.
        fmt = params.get('response_format')
        if isinstance(fmt, dict) and fmt.get('type') == 'json_object':
            params.pop('response_format')
        return params
    if str(getattr(llm, 'provider', '') or '').strip().lower() != 'openai':
        if params.get('reasoning_effort') == 'max':
            params['reasoning_effort'] = 'high'
        return params
    if 'max_tokens' in params:
        params['max_completion_tokens'] = params.pop('max_tokens')
    if _is_openai_reasoning_model(llm.model):
        params.pop('temperature', None)
    if params.get('reasoning_effort') == 'max':
        params['reasoning_effort'] = 'xhigh'
    extra = params.get('extra_body')
    if isinstance(extra, dict) and 'prompt_cache_key' in extra:
        explicit = extra['prompt_cache_key']
        cleaned = explicit.strip() if isinstance(explicit, str) else ''
        updated_extra = dict(extra)
        if cleaned and len(cleaned) <= _PROMPT_CACHE_KEY_MAX:
            updated_extra['prompt_cache_key'] = cleaned
        else:
            updated_extra.pop('prompt_cache_key', None)
        if updated_extra:
            params['extra_body'] = updated_extra
        else:
            params.pop('extra_body', None)
    elif 'prompt_cache_key' not in params:
        cache_key = prompt_cache_key_for(llm)
        if cache_key:
            params['prompt_cache_key'] = cache_key
    if _is_official_openai_api(llm):
        extra_dict = params.get('extra_body') if isinstance(params.get('extra_body'), dict) else {}
        if 'service_tier' not in params and 'service_tier' not in extra_dict:
            api_tier = openai_api_service_tier(llm)
            if api_tier:
                params['service_tier'] = api_tier
        if 'verbosity' not in params and 'verbosity' not in extra_dict:
            verbosity = resolve_text_verbosity(llm)
            if verbosity and _supports_openai_verbosity(llm.model):
                params['verbosity'] = verbosity
    return params


def _client_cache_key(
    base_url: str, api_key: str, headers: dict[str, str] | None
) -> tuple[str, str, tuple[tuple[str, str], ...]]:
    """Cache key for an OpenAI client config. The cache is in memory and the
    cached client holds the same key anyway, so the key isn't hashed."""
    return base_url, api_key, tuple(sorted((headers or {}).items()))


def _get_or_create_client(
    base_url: str, api_key: str, default_headers: dict[str, str] | None = None
) -> Any:
    """Reuse an async OpenAI client per effective config and event loop.

    An async client's connection pool is bound to the loop that first used it;
    openai 3.x fails with "Event loop is closed" if it is reused after that
    loop ends (CLI helpers and tests run separate asyncio.run() calls).
    """
    key = _client_cache_key(base_url, api_key, default_headers)
    try:
        loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    cached = _client_cache.get(key)
    if cached is None or cached[0] is not loop:
        # The explicit, budget-accounted retry loop owns provider retries.
        kwargs: dict[str, Any] = {
            'api_key': api_key,
            'base_url': base_url,
            'max_retries': 0,
        }
        if default_headers:
            kwargs['default_headers'] = default_headers
        _client_cache[key] = (loop, AsyncOpenAI(**kwargs))
    return _client_cache[key][1]


def _transient_errors() -> tuple[type[BaseException], ...]:
    # Looked up per call so tests (and SDK upgrades) can swap the classes.
    return (
        openai.RateLimitError, openai.APITimeoutError,
        openai.APIConnectionError, openai.InternalServerError,
    )

_MAX_ATTEMPTS = 3
# Rate limits get more tries: on a tokens-per-minute limit (Groq's free
# tier is 8k TPM) a long tool loop hits 429 again and again, and a third
# 429 used to end the whole turn and lose its work.
_MAX_RATE_LIMIT_ATTEMPTS = 6
# Groq asks for waits of up to a minute ("try again in 39.66s"); a lower cap
# made the retry land inside the same window and fail again.
_MAX_RETRY_AFTER_SECONDS = 60.0
# Extra samples when the provider rejects a tool call the model invented.
_MAX_INVALID_TOOL_RETRIES = 2


def _retry_delay(error: Exception, attempt: int) -> float:
    """Seconds to wait before the next attempt.

    Honours the provider's Retry-After header (capped), otherwise uses
    jittered exponential backoff.
    """
    import random

    response = getattr(error, 'response', None)
    headers = getattr(response, 'headers', None) or {}
    try:
        retry_after = headers.get('retry-after')
    except Exception:
        retry_after = None
    base = 2 ** (attempt - 1)
    if retry_after:
        try:
            # Never wait less than the backoff: some providers (Together)
            # answer every 429 with "retry in ~2s" while the limit lasts longer.
            return min(max(float(retry_after), float(base)), _MAX_RETRY_AFTER_SECONDS)
        except (TypeError, ValueError):
            pass
    return base + random.uniform(0, base / 2)


# Models that refused function tools while reasoning on /chat/completions
# (e.g. gpt-6.x). Later calls send reasoning_effort='none' up front.
_NO_REASONING_WITH_TOOLS: set[str] = set()


_OPENAI_GPT = re.compile(r'^gpt-(\d+)')


def _wants_responses_api(llm: Any) -> bool:
    """OpenAI's own API, on a model that needs /v1/responses to use tools well.

    GPT-6 and later refuse function tools on /chat/completions unless reasoning
    is off, and some (gpt-6.1-sol) can't turn it off at all. Any model seen
    refusing the pair is sent this way too, so it keeps reasoning.
    """
    if not _is_official_openai_api(llm):
        return False
    model = str(llm.model or '').lower()
    match = _OPENAI_GPT.match(model)
    return bool(match and int(match.group(1)) >= 6) or model in _NO_REASONING_WITH_TOOLS


REASONING_EFFORTS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')
SERVICE_TIERS = ('standard', 'fast', 'ultrafast')
TEXT_VERBOSITIES = ('low', 'medium', 'high')

_OPENAI_SERVICE_TIERS: dict[str, str] = {
    'standard': 'default',
    'fast': 'priority',
    'ultrafast': 'priority',
}
_OPENAI_VERBOSITY_MODEL = re.compile(r'^gpt-(?:[5-9]|\d{2,})(?:\b|[.-])')

# A per-turn override from the chat window; wins over the agent's setting.
turn_reasoning_effort: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    'turn_reasoning_effort', default=None
)
# The chat window's fast mode switch for this turn (None = the agent's setting).
turn_fast_mode: contextvars.ContextVar[bool | None] = contextvars.ContextVar(
    'turn_fast_mode', default=None
)
# Per-turn API speed tier override ('standard', 'fast', 'ultrafast').
turn_service_tier: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    'turn_service_tier', default=None
)
# Per-turn response verbosity override ('low', 'medium', 'high').
turn_text_verbosity: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    'turn_text_verbosity', default=None
)


# A per-turn model picked in the chat window: (id of the agent's own LLM, the
# LLM to call instead). Only calls made on that exact LLM are redirected, so
# sub-agents and the action reviewer keep their own models, and the saved
# agent never changes.
# The part of a turn's system prompt that is the same for every chat of the
# agent (its own prompt). Providers that cache by marker cache it apart from
# the per-chat notes after it (anthropic_native.build_params).
stable_system_prefix: contextvars.ContextVar[str] = contextvars.ContextVar('stable_system_prefix', default='')

turn_llm_override: contextvars.ContextVar['tuple[str, LLM] | None'] = contextvars.ContextVar(
    'turn_llm_override', default=None
)
# A non-harness API backup pinned for the rest of a CLI harness turn after
# fallback: kept separate from turn_llm_override so chat-picker / Switch Model
# state and harness detection stay unchanged while effective_turn_llm sees it.
turn_pinned_backup_llm: contextvars.ContextVar['tuple[str, LLM] | None'] = contextvars.ContextVar(
    'turn_pinned_backup_llm', default=None
)

# Model providers a chat can switch to for one turn. The coding agent CLIs
# (harness.HARNESSES) can be picked too; the session then runs the turn on the
# CLI. An agent that itself runs on a CLI can switch too: to another of its
# CLI's models (passed to the CLI as --model) or to another provider.
CHAT_MODEL_PROVIDERS = (
    'openrouter', 'openai', 'chatgpt', 'anthropic', 'google', 'vertex', 'bedrock', 'groq', 'cerebras', 'ollama',
)


GEMINI_PROVIDERS = frozenset({'google', 'gemini', 'vertex'})


def is_gemini_provider(provider: str | None, model: str | None = None) -> bool:
    """True when ``provider`` serves Gemini directly: Google AI Studio
    ('google', or its old name 'gemini') or Google Vertex AI ('vertex').
    When ``model`` is provided for Vertex, returns True only for Gemini
    models (not partner/MaaS models such as xai/grok-* or google/gemma-*).
    Gemini-only behaviour (thought signatures, 0-1000 screen coordinates,
    retired-model mapping) keys off this, not off a list at each call site."""
    prov = str(provider or '').strip().lower()
    if prov not in GEMINI_PROVIDERS:
        return False
    if prov == 'vertex' and model is not None:
        name = str(model).strip().lower()
        if not name:
            return True
        if '/' in name:
            return name.startswith('google/gemini')
        return name.startswith('gemini')
    return True


def _is_gemini_model_id(model: str | None) -> bool:
    """True when ``model`` names a Gemini model (including prefixed ids like
    ``google/gemini-3.5-flash-lite``), excluding partner/Gemma models."""
    name = str(model or '').strip().lower()
    if not name:
        return False
    if name.startswith(('google/gemini', 'vertex/gemini', 'gemini/gemini')):
        return True
    tail = name.rsplit('/', 1)[-1]
    return tail == 'gemini' or tail.startswith('gemini-')


def uses_gemini_coords(provider: str | None, model: str | None = None) -> bool:
    """Whether ``(provider, model)`` emits desktop coordinates on Gemini's 0-1000
    normalized grid.

    Matches direct Gemini providers (Google AI Studio, Vertex AI Gemini),
    Gemini models on OpenRouter, and Gemini models served through CLI/ACP
    harnesses (``antigravity-cli``, ``opencode``, ``copilot-cli``, ``acp:*``).
    """
    prov = str(provider or '').strip().lower()
    if not prov:
        return False
    if is_gemini_provider(prov, model):
        return True
    name = str(model or '').strip().lower()
    if prov == 'openrouter':
        return _is_gemini_model_id(name)
    if prov in ('antigravity-cli', 'antigravity', 'agy'):
        if not name or name in ('default', 'auto'):
            return True
        return _is_gemini_model_id(name)
    if prov in ('opencode', 'copilot-cli', 'copilot') or prov.startswith('acp:'):
        return _is_gemini_model_id(name)
    return False


def _current_model(provider: str, model: str) -> str:
    """``model``, or Google's replacement when Google has retired it
    (providers/google_models.py). Saved agents keep working past a shutdown."""
    from cognitrix.providers import google_models

    if is_gemini_provider(provider, model) or (
        str(provider or '').strip().lower() != 'vertex' and str(model or '').startswith('google/')
    ):
        return google_models.current(model)
    return model


def effective_turn_llm(llm: Any) -> Any:
    """The LLM a call on ``llm`` really reaches this turn: a pinned fallback
    backup (turn_pinned_backup_llm), else the model picked in the chat window
    (turn_llm_override), else ``llm``. Anything sized to the model (prompt
    budget, compaction) should read this."""
    if llm is not None:
        llm_id = getattr(llm, 'id', None)
        if llm_id is not None:
            pinned = turn_pinned_backup_llm.get()
            if pinned is not None and pinned[0] == llm_id:
                return pinned[1]
        override = turn_llm_override.get()
        if override is not None and override[0] == llm_id:
            return override[1]
    return llm


def check_pick(provider: Any, model: Any) -> None:
    """ValueError unless provider/model could be picked for a chat at all
    (whether this device can run it is build_turn_llm's question)."""
    from cognitrix.providers.harness import is_harness

    provider = str(provider or '').strip().lower()
    model = str(model or '').strip()
    if provider not in CHAT_MODEL_PROVIDERS and not is_harness(provider):
        raise ValueError(f'{provider or "That provider"} can not be picked for a chat.')
    if not model or len(model) > 200:
        raise ValueError('Pick a model.')


def build_turn_llm(base: 'LLM', provider: str, model: str) -> 'LLM':
    """The LLM for a turn that runs on another provider/model than the agent's.

    The same provider keeps the agent's key and endpoint; another provider
    uses the key the engine holds for it. Raises ValueError when the choice
    can't be used (unknown provider, no key)."""
    provider = str(provider or '').strip().lower()
    model = str(model or '').strip()
    from cognitrix.providers.harness import is_harness

    # An agent on a coding agent CLI can switch too: when its plan limit runs
    # out, the chat goes on with another plan or the same model on a key.
    if provider not in CHAT_MODEL_PROVIDERS and not is_harness(provider):
        raise ValueError(f'{provider or "That provider"} can not be picked for a chat.')
    if not model or len(model) > 200:
        raise ValueError('Pick a model.')
    if provider == (base.provider or '').lower():
        return base.model_copy(update={'id': str(uuid.uuid4()), 'model': _current_model(provider, model),
                                       'context_window': 0})
    return LLM(
        provider=provider,
        model=model,
        temperature=base.temperature,
        max_tokens=base.max_tokens,
        reasoning_effort=base.reasoning_effort,
        service_tier=base.service_tier,
        text_verbosity=base.text_verbosity,
        # A CLI picked for the chat works with the same permission level.
        harness_mode=base.harness_mode if is_harness(provider) else '',
        # The agent's own choice of backup (or "never switch") goes with it:
        # picking another model for one chat must not undo it.
        backup_provider=base.backup_provider,
        backup_model=base.backup_model,
    )


_THINK_BLOCK = re.compile(r'<think>.*?(?:</think>|$)\s*', re.DOTALL)


def strip_thinking(text: str) -> str:
    """``text`` without its <think>...</think> blocks (an unclosed one runs to the end)."""
    return _THINK_BLOCK.sub('', text).strip()


def normalize_reasoning_effort(value: Any) -> str:
    """'' for unset or unknown values, else one of REASONING_EFFORTS."""
    text = str(value or '').strip().lower()
    return text if text in REASONING_EFFORTS else ''


def normalize_service_tier(val: Any) -> str:
    """'' for unset or unknown values, else 'standard', 'fast', or 'ultrafast'."""
    text = str(val or '').strip().lower()
    return text if text in SERVICE_TIERS else ''


def normalize_text_verbosity(val: Any) -> str:
    """'' for unset or unknown values, else 'low', 'medium', or 'high'."""
    text = str(val or '').strip().lower()
    return text if text in TEXT_VERBOSITIES else ''


def resolve_service_tier(llm: Any) -> str:
    """Effective speed tier: turn_service_tier -> llm.service_tier -> COGNITRIX_MODEL_SPEED."""
    turn_val = normalize_service_tier(turn_service_tier.get())
    if turn_val:
        return turn_val
    llm_val = normalize_service_tier(getattr(llm, 'service_tier', ''))
    if llm_val:
        return llm_val
    return normalize_service_tier(app_setting('COGNITRIX_MODEL_SPEED', ''))


def resolve_text_verbosity(llm: Any) -> str:
    """Effective text verbosity: turn_text_verbosity -> llm.text_verbosity."""
    turn_val = normalize_text_verbosity(turn_text_verbosity.get())
    if turn_val:
        return turn_val
    return normalize_text_verbosity(getattr(llm, 'text_verbosity', ''))


def _supports_openai_verbosity(model: str) -> bool:
    """GPT-5+ models accept OpenAI's verbosity parameter."""
    name = (model or '').strip().lower().rsplit('/', 1)[-1]
    return bool(_OPENAI_VERBOSITY_MODEL.match(name))


def openai_api_service_tier(llm: Any) -> str:
    """OpenAI API ``service_tier`` for official API-key calls, or ''."""
    if not _is_official_openai_api(llm):
        return ''
    return _OPENAI_SERVICE_TIERS.get(resolve_service_tier(llm), '')


def _error_mentions(err: BaseException, needle: str) -> bool:
    needle_l = needle.lower()
    if needle_l in str(err).lower():
        return True
    body = getattr(err, 'body', None)
    return bool(body and needle_l in repr(body).lower())


def _rejects_tools_with_reasoning(err: BaseException) -> bool:
    text = str(err).lower()
    return 'reasoning_effort' in text and 'function tools' in text


def _reasoning_effort_pinned(params: dict[str, Any]) -> bool:
    """True when extra_body sets reasoning_effort by hand: that is left alone.

    The agent's or chat's reasoning level is not pinned. A model that can't
    reason while using tools falls back to 'none' rather than failing the turn.
    """
    extra = params.get('extra_body') or {}
    return isinstance(extra, dict) and 'reasoning_effort' in extra


_OPENROUTER_AFFORDABLE_TOKENS = re.compile(r'can only afford\s+([\d,]+)(?:\s+tokens?)?', re.I)
_OPENROUTER_MIN_CLAMPED_TOKENS = 256
_OPENROUTER_CLAMP_SAFETY_RATIO = 0.95


def _error_text(exc: BaseException) -> str:
    """Human-readable error text that preserves bare HTTP status codes (e.g. Google 402)."""
    text = str(exc).strip()
    status = getattr(exc, 'status_code', None)
    if status is None:
        status = getattr(getattr(exc, 'response', None), 'status_code', None)
    if text:
        if status in (401, 402, 403) and str(status) not in text:
            return f'Error code: {status} - {text}'
        return text
    if status is not None:
        return f'Error code: {status}'
    return type(exc).__name__


def _inferred_provider(client: Any, provider: str = '') -> str:
    if provider:
        return provider.strip().lower()
    headers = getattr(client, 'default_headers', None)
    if isinstance(headers, dict):
        for k, v in headers.items():
            if str(k).lower() == 'helicone-target-provider' and v:
                return str(v).strip().lower()
    base_url = str(getattr(client, 'base_url', '') or '').lower()
    if 'openrouter' in base_url:
        return 'openrouter'
    return ''


def _is_openrouter_402(exc: BaseException, client: Any, provider: str, text: str) -> bool:
    status = getattr(exc, 'status_code', None)
    if status is None:
        status = getattr(getattr(exc, 'response', None), 'status_code', None)
    if status != 402:
        return False
    inferred = _inferred_provider(client, provider)
    if inferred:
        return inferred == 'openrouter'
    lower = text.lower()
    return 'openrouter.ai' in lower or ('fewer max_tokens' in lower and 'can only afford' in lower)


def _openrouter_clamped_max_tokens(
    exc: BaseException, client: Any, params: dict[str, Any], provider: str = ''
) -> int | None:
    """Extract a safe lower max_tokens from an OpenRouter HTTP 402 credit error, or None."""
    from cognitrix.providers import backup

    _status, _codes, text = backup._error_parts(exc)
    if not _is_openrouter_402(exc, client, provider, text):
        return None
    match = _OPENROUTER_AFFORDABLE_TOKENS.search(text)
    if not match:
        return None
    try:
        affordable = int(match.group(1).replace(',', ''))
    except ValueError:
        return None
    if affordable < _OPENROUTER_MIN_CLAMPED_TOKENS:
        return None
    # Leave a small safety margin against tokenizer/pricing drift between retries.
    clamped = min(affordable, int(affordable * _OPENROUTER_CLAMP_SAFETY_RATIO))
    if clamped < _OPENROUTER_MIN_CLAMPED_TOKENS:
        return None
    token_key = 'max_completion_tokens' if 'max_completion_tokens' in params else 'max_tokens'
    current = params.get(token_key)
    if isinstance(current, int) and current > 0 and clamped >= current:
        return None
    return clamped


async def _create_with_retry(client: Any, params: dict[str, Any], *, provider: str = ''):
    """chat.completions.create with retries on transient 429/5xx/timeouts.

    Used by both paths. For streaming this covers failures before the first
    chunk, which is where rate limits and overload errors surface; a stream
    that breaks midway is not replayed. Non-transient billing/quota/credit
    errors fail fast without backoff; OpenRouter 402 max_tokens errors clamp
    once when an affordable budget is reported.
    """
    from cognitrix.providers import backup
    from cognitrix.tasks.accounting import current_task_accounting

    accounting = current_task_accounting()
    model = str(params.get('model') or '')
    if (params.get('tools') and model in _NO_REASONING_WITH_TOOLS and not _reasoning_effort_pinned(params)
            and not is_ergo_model(model)):
        params = {**params, 'reasoning_effort': 'none'}
    attempt = 0
    invalid_tool_retries = 0
    clamped_for_credits = False
    credit_token_cap: int | None = None
    stripped_prediction = False
    stripped_service_tier = False
    stripped_verbosity = False
    while True:
        attempt += 1
        if attempt > 1 and accounting is not None:
            retry_output_tokens = await accounting.begin_provider_retry()
            if retry_output_tokens is not None:
                # Re-apply the live token clamp after the failed attempt
                # has consumed budget, without raising a credit-clamped ceiling.
                if credit_token_cap is not None:
                    retry_output_tokens = min(retry_output_tokens, credit_token_cap)
                token_key = 'max_completion_tokens' if 'max_completion_tokens' in params else 'max_tokens'
                params = {**params, token_key: retry_output_tokens}
        try:
            return await client.chat.completions.create(**params)
        except openai.BadRequestError as e:
            if (
                not stripped_prediction
                and 'prediction' in params
                and _error_mentions(e, 'prediction')
            ):
                stripped_prediction = True
                logger.warning('Provider rejected prediction param; stripping and retrying once: %s', e)
                if accounting is not None:
                    await accounting.finish_failed_provider_attempt()
                params = {k: v for k, v in params.items() if k != 'prediction'}
                continue
            if (
                not stripped_service_tier
                and 'service_tier' in params
                and _error_mentions(e, 'service_tier')
            ):
                stripped_service_tier = True
                logger.warning(
                    'Provider rejected service_tier=%r; stripping and retrying once: %s',
                    params.get('service_tier'), e,
                )
                if accounting is not None:
                    await accounting.finish_failed_provider_attempt()
                params = {k: v for k, v in params.items() if k != 'service_tier'}
                continue
            if (
                not stripped_verbosity
                and 'verbosity' in params
                and _error_mentions(e, 'verbosity')
            ):
                stripped_verbosity = True
                logger.warning(
                    'Provider rejected verbosity=%r; stripping and retrying once: %s',
                    params.get('verbosity'), e,
                )
                if accounting is not None:
                    await accounting.finish_failed_provider_attempt()
                params = {k: v for k, v in params.items() if k != 'verbosity'}
                continue
            # Groq checks the model's tool calls on its side and answers 400
            # when the model calls a tool that wasn't offered (gpt-oss called
            # 'Shell' instead of 'Bash'). The model usually gets it right on
            # a second sample, so try again rather than end the turn.
            if (
                'tool call validation failed' in str(e).lower()
                and invalid_tool_retries < _MAX_INVALID_TOOL_RETRIES
            ):
                invalid_tool_retries += 1
                logger.warning("Provider rejected the model's tool call; sampling again: %s", e)
                if accounting is not None:
                    await accounting.finish_failed_provider_attempt()
                continue
            # Some OpenAI models only take function tools on /chat/completions
            # with reasoning turned off. Retry once that way rather than fail
            # every chat with tools.
            if (
                not (params.get('tools') and _rejects_tools_with_reasoning(e))
                or params.get('reasoning_effort') == 'none'
                or _reasoning_effort_pinned(params)
                # Ergo refuses 'none' too; turning reasoning off can't help it.
                or is_ergo_model(model)
            ):
                raise
            logger.info("%s refuses tools while reasoning; retrying with reasoning_effort='none'", model)
            _NO_REASONING_WITH_TOOLS.add(model)
            params = {**params, 'reasoning_effort': 'none'}
            return await client.chat.completions.create(**params)
        except _transient_errors() as e:
            if accounting is not None:
                # The request may be billable even when it failed before
                # returning usage. Close this attempt conservatively
                # before reserving any subsequent request.
                await accounting.finish_failed_provider_attempt()
            if backup.is_billing_or_quota_error(e):
                logger.warning("Non-transient billing/quota error; not retrying: %s", _error_text(e))
                raise
            limit = _MAX_RATE_LIMIT_ATTEMPTS if isinstance(e, openai.RateLimitError) else _MAX_ATTEMPTS
            if attempt >= limit:
                raise
            delay = _retry_delay(e, attempt)
            logger.warning("Transient LLM error (attempt %s, retrying in %.1fs): %s", attempt, delay, e)
            if accounting is not None:
                await accounting.wait_within_wall(asyncio.sleep(delay))
            else:
                await asyncio.sleep(delay)
        except openai.APIStatusError as e:
            if not clamped_for_credits:
                clamped = _openrouter_clamped_max_tokens(e, client, params, provider)
                if clamped is not None:
                    clamped_for_credits = True
                    credit_token_cap = clamped
                    token_key = 'max_completion_tokens' if 'max_completion_tokens' in params else 'max_tokens'
                    logger.warning(
                        "OpenRouter credit limit on %s (%s=%s); clamping to %s and retrying once",
                        model, token_key, params.get(token_key), clamped,
                    )
                    if accounting is not None:
                        await accounting.finish_failed_provider_attempt()
                    params = {**params, token_key: clamped}
                    continue
            raise


def _malformed_arguments_error(name: str, raw: Any, truncated: bool) -> str:
    snippet = str(raw)
    if len(snippet) > 200:
        snippet = snippet[:200] + '...'
    reason = (
        'the response hit the output token limit, so the arguments were cut off'
        if truncated else 'the arguments were not valid JSON'
    )
    return (
        f"Error: tool call '{name}' was not run because {reason}. "
        f"Received: {snippet}. Send the call again with complete, valid JSON arguments"
        + (' (split large content into smaller calls).' if truncated else '.')
    )


_HARNESS_KEY = 'signed-in-cli'  # harness.PLACEHOLDER_KEY


class LLM(Model):
    """
    Provider-agnostic LLM backed by OpenAI-compatible API.
    Config: provider, base_url, api_key, model (+ optional temperature, max_tokens).
    """
    __table_name__ = 'llms'


    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    provider: str = Field(default='openrouter')
    model: str = Field(default='')
    temperature: float = Field(default=DEFAULT_TEMPERATURE)
    api_key: str = Field(default='')
    base_url: str = ''
    max_tokens: int = Field(default=DEFAULT_MAX_TOKENS)
    context_window: int = Field(default=0)
    """Model context window in tokens; 0 = use the provider default."""
    is_multimodal: bool = Field(default=True)
    supports_tool_use: bool = Field(default=True)
    client: Any = None
    extra_headers: dict[str, str] = Field(default_factory=dict)
    extra_body: dict[str, Any] = Field(default_factory=dict)
    response_format: dict[str, Any] | None = None
    harness_mode: str = ''
    """For a coding agent CLI provider (harness.py): read_only, edit (default) or full."""
    reasoning_effort: str = ''
    """How hard the model thinks: none, minimal, low, medium, high, xhigh or max.
    Empty = the provider's default. Sent as the OpenAI `reasoning_effort` param."""
    fast_mode: bool = False
    """For a coding agent CLI that has a fast mode (harness.FAST_HARNESSES): turn it on.
    Off leaves the CLI on its own setting."""
    service_tier: str = ''
    """Opt-in API speed tier: standard, fast, or ultrafast ('' = provider/app default)."""
    text_verbosity: str = ''
    """Preferred response verbosity: low, medium, or high ('' = model default)."""
    backup_provider: str = ''
    """Provider to switch to when this one fails (providers/backup.py). Empty = the
    app's choice, 'none' = never switch."""
    backup_model: str = ''
    side_for: str = ''
    """Set on a copy made for side work (providers/side.py): the "provider/model"
    it stands in for, so usage can say what the small model saved."""

    def __init__(self, provider: str | None = None, **data: Any):
        if provider is not None or any(k in data for k in ('base_url', 'api_key', 'model')):
            overrides = {k: v for k, v in data.items() if v is not None and v != ''}
            resolved = _resolve_runtime_config(provider or data.get('provider', 'openrouter'), overrides)
            data = {**resolved, **overrides}
            if resolved.get('provider') in ('chatgpt', 'vertex') or resolved.get('api_key') == _HARNESS_KEY:
                # The plan's token only goes to OpenAI, a Vertex token only to
                # Vertex, and a CLI signs itself in: ignore any saved base URL or key.
                data.update(base_url=resolved['base_url'], api_key=resolved['api_key'])
        super().__init__(**data)
        if provider and 'provider' not in data:
            self.provider = provider.lower()
        if self.model:
            self.model = _current_model(self.provider, self.model)

    def get_context_window(self) -> int:
        if self.context_window > 0:
            return self.context_window
        return _model_context_window(self.provider, self.model) or _PROVIDER_CONTEXT_WINDOWS.get(self.provider, 128_000)

    def get_compact_window(self) -> int:
        """How full the chat may get before its history is compacted.

        The model's context window, except for Anthropic models with a 1M
        window, which compact at ANTHROPIC_1M_COMPACT_WINDOW (400k) as
        Anthropic recommends. A smaller window set by hand still wins.
        """
        window = self.get_context_window()
        if self.provider == 'anthropic' and _model_context_window(self.provider, self.model) >= 1_000_000:
            return min(window, ANTHROPIC_1M_COMPACT_WINDOW)
        return window

    def format_query(self, messages: list[dict[str, Any]]) -> list:
        return LLMManager.format_query(self, messages)

    @staticmethod
    def load_llm(provider: str | dict[str, Any]) -> 'LLM | None':
        return LLMManager.load_llm(provider)

    def get_supported_models(self):
        return LLMManager.get_supported_models(self)

    async def async_get_supported_models(self):
        return await LLMManager.async_get_supported_models(self)

    async def __call__(self, prompt: list[dict[str, Any]], stream: bool = False, tools: Any = None, **kwds: Any):
        override = turn_llm_override.get()
        if override is not None and override[0] == self.id and override[1] is not self:
            return await override[1](prompt, stream=stream, tools=tools, **kwds)
        if tools is None:
            tools = []
        # Imported lazily to keep the provider layer usable without the task
        # runtime and to avoid a module cycle through provider limiters.
        from cognitrix.providers.saved_keys import refresh_key
        from cognitrix.tasks.accounting import wrap_llm_result

        # Agents and the LLM cache keep the key they were built with; swap in
        # the current one if that was a saved key replaced in Settings since.
        self.api_key = refresh_key(self.provider, self.api_key)

        async def once(llm: 'LLM') -> Any:
            return await wrap_llm_result(
                llm,
                prompt,
                lambda runtime_llm: LLMManager.generate_response(
                    runtime_llm,
                    prompt,
                    stream,
                    tools,
                    **kwds,
                ),
                stream=stream,
            )

        from cognitrix.providers import backup

        if backup.active():
            return await once(self)
        return await _with_backup(self, once, prompt, stream, tools, kwds)


def _credit_cooldown_response(llm: 'LLM', remaining: float, *, stream: bool = False) -> LLMResponse:
    from cognitrix.providers import backup, harness

    secs = max(1, int(round(remaining))) if remaining > 0 else int(backup.COOLDOWN_SECONDS[backup.CREDIT])
    if harness.is_harness(getattr(llm, 'provider', None)):
        msg = (
            f'{backup.provider_label(llm.provider)} is out of usage '
            f'(in cooldown for {secs}s). Wait for your usage limit to reset or switch to another model.'
        )
    else:
        msg = (
            f'{backup.provider_label(llm.provider)} is out of credit '
            f'(in cooldown for {secs}s). Add credit with the provider or switch to another model.'
        )
    resp = LLMResponse(llm_response=msg, error=msg)
    if stream:
        resp.current_chunk = msg
    return resp


async def _with_backup(llm: 'LLM', once: Any, prompt: list[dict[str, Any]], stream: bool, tools: Any,
                       kwds: dict[str, Any]) -> Any:
    """Run the request; when the provider itself fails, run it on the backup model."""
    from cognitrix.providers import backup, harness

    async def on_backup(spare: 'LLM', reason: str, tell: bool, *, record: bool = True) -> Any:
        if record:
            backup.record_fallback(spare.provider, spare)
        if tell:
            await backup.tell_owner(llm, spare, reason)
        clear_harness = not harness.is_harness(spare.provider)
        turn_token = harness.turn.set(None) if clear_harness else None
        try:
            with backup.using_backup():
                reply = await spare(prompt, stream=stream, tools=tools, **kwds)
        finally:
            if turn_token is not None:
                harness.turn.reset(turn_token)
        if not stream:
            spare_reason = backup.failure_reason(getattr(reply, 'error', None))
            if spare_reason:
                backup.mark_down(spare, spare_reason)
            return reply

        async def observed():
            iterator = reply.__aiter__()
            marked = False
            try:
                while True:
                    obs_token = harness.turn.set(None) if clear_harness else None
                    try:
                        item = await anext(iterator)
                    except StopAsyncIteration:
                        break
                    finally:
                        if obs_token is not None:
                            harness.turn.reset(obs_token)
                    if not marked and getattr(item, 'error', None):
                        spare_reason = backup.failure_reason(item.error)
                        if spare_reason:
                            backup.mark_down(spare, spare_reason)
                            marked = True
                    yield item
            finally:
                closer = getattr(iterator, 'aclose', None)
                if closer is not None:
                    close_token = harness.turn.set(None) if clear_harness else None
                    try:
                        await closer()
                    finally:
                        if close_token is not None:
                            harness.turn.reset(close_token)

        return observed()

    def spare_for(reason: str) -> 'LLM | None':
        try:
            return backup.backup_for(llm)
        except Exception:
            logger.debug('Could not pick a backup model', exc_info=True)
            return None

    down = backup.known_down(llm)
    if down:
        spare = spare_for(down)
        if spare is not None:
            return await on_backup(spare, down, False)
        if down == backup.CREDIT:
            _, remaining = backup.cooldown_remaining(llm)
            logger.warning(
                'Skipping %s:%s during credit cooldown (%ds remaining; no healthy backup available)',
                llm.provider, llm.model, max(1, int(round(remaining))) if remaining > 0 else 0,
            )
            blocked = _credit_cooldown_response(llm, remaining, stream=stream)
            if stream:
                async def _blocked():
                    yield blocked
                return _blocked()
            return blocked

    result = await once(llm)
    if not stream:
        reason = backup.failure_reason(getattr(result, 'error', None))
        if reason:
            # Mark before picking a spare so account-wide failures (CREDIT/KEY)
            # exclude other models on the same key and enter cooldown even if
            # no spare is available.
            backup.mark_down(llm, reason)
        spare = spare_for(reason) if (reason and backup.allows_fallback(result)) else None
        if spare is None:
            return result
        logger.warning('%s %s: using %s:%s', llm.provider, reason, spare.provider, spare.model)
        return await on_backup(spare, reason, backup.first_time(llm, reason))

    async def guarded():
        iterator = result.__aiter__()
        preflight: list[Any] = []
        first = None
        try:
            while True:
                item = await anext(iterator)
                if backup.is_preflight(item) and not getattr(item, 'error', None):
                    preflight.append(item)
                    continue
                first = item
                break
        except StopAsyncIteration:
            for item in preflight:
                yield item
            return
        reason = backup.failure_reason(getattr(first, 'error', None))
        if reason:
            backup.mark_down(llm, reason)
        spare = spare_for(reason) if (reason and backup.allows_fallback(first)) else None
        if spare is None:
            # Closing this stream early must close the provider's stream too,
            # here and now: task accounting settles the call when it closes.
            try:
                for item in preflight:
                    yield item
                yield first
                async for item in iterator:
                    yield item
            finally:
                closer = getattr(iterator, 'aclose', None)
                if closer is not None:
                    await closer()
            return
        # The provider failed before saying anything: nothing was shown yet.
        closer = getattr(iterator, 'aclose', None)
        if closer is not None:
            try:
                await closer()
            except Exception:
                pass
        logger.warning('%s %s: using %s:%s', llm.provider, reason, spare.provider, spare.model)
        backup.record_fallback(spare.provider, spare)
        tell = backup.first_time(llm, reason)
        if tell and backup.show_notice.get() and not kwds.get('response_format', llm.response_format):
            # Only the piece is shown; a consumer that builds the saved text
            # from llm_response of later pieces is not affected.
            yield LLMResponse(current_chunk=backup.notice(llm, spare, reason))
        other = (await on_backup(spare, reason, tell, record=False)).__aiter__()
        try:
            async for item in other:
                yield item
        finally:
            # Same as the first stream: closing early settles the call now.
            closer = getattr(other, 'aclose', None)
            if closer is not None:
                await closer()

    return guarded()


LLMList: TypeAlias = list[LLM]


def helicone_base_for(llm: Any) -> str:
    """The Helicone gateway URL a request from ``llm`` goes through, or ''
    when it goes straight to its own endpoint. The one place that decides it,
    for the call itself and for showing people where their text goes."""
    from cognitrix.config import settings

    provider = str(getattr(llm, 'provider', '') or '')
    # Groq and Ollama go direct; Bedrock keys are AWS bearer tokens Helicone can't
    # forward, and a Vertex access token goes only to Google.
    if provider in ('groq', 'ollama', 'bedrock', 'chatgpt', 'vertex') or not settings.has_api_key('helicone'):
        return ''
    base = settings.helicone_base_url or 'https://gateway.helicone.ai/v1'
    if provider == 'openrouter':
        base = base.replace('v1', 'api/v1')
    if provider in ('google', 'gemini'):
        base = base + 'beta/openai/v1'
    return base


def request_route(llm: Any) -> list[str]:
    """Every URL a non-CLI request from ``llm`` is sent to, in order: the
    gateway (when one is used), then the model's endpoint."""
    provider = str(getattr(llm, 'provider', '') or '')
    if provider == 'chatgpt':
        from cognitrix.providers import chatgpt_plan

        return [chatgpt_plan.API_BASE]
    if provider == 'vertex':
        from cognitrix.providers import vertex

        try:
            return [vertex.current_base_url()]
        except vertex.VertexError:
            return [str(getattr(llm, 'base_url', '') or '')]
    target = str(getattr(llm, 'base_url', '') or '').strip() or 'https://api.openai.com/v1'
    gateway = helicone_base_for(llm)
    return [gateway, target] if gateway else [target]


class LLMManager:
    """Manager for provider-agnostic LLM logic."""

    @staticmethod
    def _normalize_role(role: str) -> str:
        """Map role variants to canonical system/user/assistant/tool for API compatibility."""
        r = (role or '').strip().lower()
        if r in ('system',):
            return 'system'
        if r in ('user',):
            return 'user'
        if r in ('tool',):
            return 'tool'
        # Assistant, agent names, and any other non-user role -> assistant
        return 'assistant'

    @staticmethod
    def _image_url_from_content(content: Any) -> str | None:
        """Resolve `type:'image'` content to an image_url string, or None if unusable.

        Handles the three shapes that reach the formatter: a PIL image (screenshot
        tool), an already-built `data:` URI, and a path to an uploaded image on disk.
        """
        try:
            if isinstance(content, str):
                if content.startswith('data:'):
                    return content
                from cognitrix.sessions.blobs import is_blob_ref, resolve_blob_uri

                if is_blob_ref(content):
                    return resolve_blob_uri(content)
                if os.path.isfile(content):
                    return file_to_image_data_uri(content)
                return None
            return f'data:image/jpeg;base64,{image_to_base64(content)}'
        except Exception:
            return None

    @staticmethod
    def format_query(llm: LLM, messages: list[dict[str, Any]]) -> list:
        from cognitrix.sessions.blobs import is_blob_ref, resolve_blob_uri

        formatted_messages = []
        # Only the newest screenshots go in as images; older ones become a note.
        shot_ids = [i for i, m in enumerate(messages) if m.get('type') == 'screenshot']
        keep_shots = set(shot_ids[-3:])
        for idx, fm in enumerate(messages):
            if fm.get('type') == 'screenshot':
                if idx in keep_shots and sees_images(llm):
                    raw_shot = fm.get('content')
                    url = resolve_blob_uri(raw_shot) if is_blob_ref(raw_shot) else raw_shot
                    if url:
                        formatted_messages.append({'role': 'user', 'content': [
                            {'type': 'text', 'text': 'Screenshot from take_screenshot:'},
                            {'type': 'image_url', 'image_url': {'url': url}},
                        ]})
                    else:
                        formatted_messages.append({'role': 'user', 'content': '[older screenshot removed]'})
                else:
                    formatted_messages.append({'role': 'user', 'content': '[older screenshot removed]'})
                continue
            role = LLMManager._normalize_role(fm.get('role', 'user'))
            content = fm.get('content', '')
            msg_type = fm.get('type', 'text')
            tool_call_id = fm.get('tool_call_id')
            tool_calls = fm.get('tool_calls')
            if tool_calls:
                # Assistant message that issued native tool calls. Reconstruct the
                # OpenAI-spec shape from the parsed form so the tool-result messages
                # that follow have a valid preceding assistant.tool_calls.
                formatted_messages.append({
                    'role': 'assistant',
                    'content': content or None,
                    'tool_calls': [
                        {
                            'id': tc.get('tool_call_id') or f'call_{i}',
                            'type': 'function',
                            'function': {
                                'name': str(tc.get('name', '')).replace(' ', '_'),
                                'arguments': json.dumps(tc.get('arguments', {})),
                            },
                            # Echo provider extras (Gemini's thought_signature) on
                            # the re-prompt — but only to Gemini (AI Studio or
                            # Vertex); other providers can reject unknown fields
                            # in tool_calls.
                            **({'extra_content': tc['extra_content']}
                               if tc.get('extra_content') and is_gemini_provider(llm.provider, llm.model) else {}),
                        }
                        for i, tc in enumerate(tool_calls)
                    ],
                })
            elif msg_type == 'steer':
                # Sent by the person while the agent was mid-task.
                formatted_messages.append({'role': 'user', 'content': STEER_NOTE + str(content or '')})
            elif msg_type in ('text', 'summary', 'progress_summary', 'media_context'):
                # Summaries and turn-local media instructions are text messages
                # with distinct internal types so context shaping can preserve them.
                if role == 'assistant' and isinstance(content, str) and '<think>' in content:
                    # Thinking shown in the chat (some replies carry it inline) is
                    # never sent back: only the answer, whichever model reads it
                    # next (the chat may have moved to another provider).
                    content = strip_thinking(content)
                msg = {'role': role, 'content': content}
                # Add tool_call_id for tool role messages (OpenAI format)
                if role == 'tool' and tool_call_id:
                    msg['tool_call_id'] = tool_call_id
                formatted_messages.append(msg)
            elif msg_type == 'image' and sees_images(llm):
                # content may be a PIL image (screenshot tool), a data: URI, or a
                # path to a user-uploaded image on disk.
                url = LLMManager._image_url_from_content(content)
                if url:
                    caption = ('This is the result of the latest screenshot'
                               if not isinstance(content, str) else 'User-provided image')
                    formatted_messages.append({
                        'role': role,
                        'content': [
                            {'type': 'text', 'text': caption},
                            {'type': 'image_url', 'image_url': {'url': url}},
                        ],
                    })
                else:
                    formatted_messages.append({
                        'role': role,
                        'content': '[An image was provided but could not be loaded.]',
                    })
            elif msg_type == 'image':
                # Non-multimodal model: don't silently drop the image — leave a text
                # placeholder so the turn keeps context, and warn.
                logger.warning("Dropping image content for non-multimodal model '%s'", llm.model)
                formatted_messages.append({
                    'role': role,
                    'content': '[An image/screenshot was provided but this model cannot view images.]',
                })
        return formatted_messages

    @staticmethod
    def load_llm(provider: str | dict[str, Any]) -> LLM | None:
        """Load LLM with caching to avoid repeated instantiation."""
        cache_key = json.dumps(provider, sort_keys=True) if isinstance(provider, dict) else provider

        if not hasattr(LLMManager, '_llm_cache'):
            LLMManager._llm_cache = {}

        if cache_key in LLMManager._llm_cache:
            cached = LLMManager._llm_cache[cache_key]
            if isinstance(cached, LLM):
                # Deep copy: callers mutate the returned instance (temperature/model,
                # and potentially the extra_headers/extra_body dicts). A shallow copy
                # would share those nested dicts with the cached instance.
                return cached.model_copy(deep=True)

        try:
            if isinstance(provider, dict):
                llm = LLM(**provider)
            else:
                llm = LLM(provider=str(provider))
            LLMManager._llm_cache[cache_key] = llm
            return llm.model_copy(deep=True)
        except Exception as e:
            logging.exception(e)
            return None

    @staticmethod
    def get_supported_models(llm: LLM):
        if llm.provider == 'openrouter':
            return _openrouter_list_models(llm.api_key)
        assert_key_destination_allowed(llm.base_url, llm.api_key)
        client = openai.OpenAI(api_key=llm.api_key, base_url=llm.base_url)
        return client.models.list()

    @staticmethod
    async def async_get_supported_models(llm: LLM):
        return await async_get_supported_models(llm)

    @staticmethod
    async def generate_response(
        llm: LLM, prompt: list[dict[str, Any]], stream: bool = False, tools: Any = None, **kwds: Any
    ):
        if tools is None:
            tools = []
        try:
            from cognitrix import usage as usage_log
            from cognitrix.config import settings

            usage_log.note_model(llm.provider, llm.model, getattr(llm, 'side_for', ''))

            # A person over their monthly spending cap gets a plain message
            # instead of a model call (cognitrix/usage/caps.py).
            owner = usage_log.current_owner()
            if owner:
                from cognitrix.usage import caps

                capped = await caps.blocked_message(owner.get('user_id'))
                if capped:
                    blocked = LLMResponse(llm_response=capped, error=capped)
                    if stream:
                        async def _one(response=blocked):
                            yield response
                        return _one()
                    return blocked

            from cognitrix.providers import harness

            gone = harness.removed_message(llm.provider)
            if gone:
                dropped = LLMResponse(llm_response=gone, error=gone)
                if stream:
                    async def _gone(response=dropped):
                        yield response
                    return _gone()
                return dropped

            if harness.is_harness(llm.provider):
                # A coding agent CLI signed in on this computer runs the turn.
                effort = normalize_reasoning_effort(turn_reasoning_effort.get() or llm.reasoning_effort)
                harness_llm = llm
                explicit_fast = turn_fast_mode.get()
                if explicit_fast is None and normalize_service_tier(turn_service_tier.get()) == 'standard':
                    if getattr(llm, 'fast_mode', False):
                        model_copy = getattr(llm, 'model_copy', None)
                        if callable(model_copy):
                            harness_llm = model_copy(update={'fast_mode': False})
                        else:
                            import copy as _copy

                            harness_llm = _copy.copy(llm)
                            harness_llm.fast_mode = False
                elif explicit_fast is not False:
                    tier = resolve_service_tier(llm)
                    if tier in ('fast', 'ultrafast') and not getattr(llm, 'fast_mode', False):
                        model_copy = getattr(llm, 'model_copy', None)
                        if callable(model_copy):
                            harness_llm = model_copy(update={'fast_mode': True})
                        else:
                            import copy as _copy

                            harness_llm = _copy.copy(llm)
                            harness_llm.fast_mode = True
                messages = LLMManager.format_query(harness_llm, prompt)
                if stream:
                    return harness.stream(harness_llm, messages, effort)
                return await harness.respond(harness_llm, messages, effort)

            if llm.provider == 'chatgpt':
                # A ChatGPT plan: OpenAI's Responses API with the signed-in
                # token, never through Helicone or a custom base URL.
                from cognitrix.providers import chatgpt_plan

                effort = normalize_reasoning_effort(turn_reasoning_effort.get() or llm.reasoning_effort)
                plan_params = chatgpt_plan.build_params(
                    llm, LLMManager.format_query(llm, prompt), tools or None, effort,
                    kwds.get('response_format', llm.response_format),
                )
                if stream:
                    return chatgpt_plan.stream(llm, plan_params)
                return await chatgpt_plan.respond(llm, plan_params)

            # Groq and Ollama: direct. Others: Helicone (helicone_base_for).
            helicone_base = helicone_base_for(llm)
            use_helicone = bool(helicone_base)

            # Re-checked here because an LLM's fields can change after it
            # was constructed (and stored agents predate the check).
            assert_key_destination_allowed(llm.base_url, llm.api_key)

            if llm.provider == 'vertex':
                # A current access token per request, to Vertex's own address
                # for the saved project and location (providers/vertex.py).
                from cognitrix.providers import vertex

                client = vertex.VertexClient(default_headers=dict(llm.extra_headers) if llm.extra_headers else None)
            elif use_helicone:
                headers: dict[str, str] = {
                    'Helicone-Auth': f'Bearer {settings.get_api_key("helicone")}',
                    'Helicone-Target-Url': llm.base_url,
                    'Helicone-Target-Provider': llm.provider.upper(),
                }
                if llm.extra_headers:
                    for k, v in llm.extra_headers.items():
                        headers[k] = str(v)
                client = _get_or_create_client(helicone_base, llm.api_key, headers)
            else:
                default_headers = dict(llm.extra_headers) if llm.extra_headers else None
                client = _get_or_create_client(llm.base_url, llm.api_key, default_headers)

            formatted_messages = LLMManager.format_query(llm, prompt)
            formatted_tools = tools if tools else None
            response_format = kwds.get('response_format', llm.response_format)
            effort = normalize_reasoning_effort(turn_reasoning_effort.get() or llm.reasoning_effort)

            from cognitrix.providers import openai_responses, prediction

            prediction_param = (
                prediction.active_prediction_param(llm, has_tools=bool(formatted_tools))
                if _is_official_openai_api(llm)
                else None
            )

            completion_params: dict[str, Any] = {
                'model': _current_model(llm.provider, llm.model),
                'messages': formatted_messages,
                'max_tokens': output_token_limit(llm) if llm.max_tokens else llm.max_tokens,
                'temperature': llm.temperature,
                'stream': stream,
            }
            if stream:
                # Ask for real token usage on the final stream chunk.
                completion_params['stream_options'] = {'include_usage': True}
            if formatted_tools:
                completion_params['tools'] = formatted_tools
            if response_format:
                completion_params['response_format'] = response_format
            if llm.extra_body:
                completion_params['extra_body'] = llm.extra_body
            if effort:
                completion_params['reasoning_effort'] = effort
            if prediction_param is not None and 'prediction' not in completion_params:
                completion_params['prediction'] = prediction_param
            completion_params = _apply_provider_param_rules(llm, completion_params)

            responses_session_key = (
                openai_responses.active_session_key(llm)
                if (prediction_param is None and not use_helicone and openai_responses.can_use_responses(llm))
                else None
            )
            if responses_session_key:
                wants_responses_only = bool(tools and _wants_responses_api(llm))
                if stream:
                    fallback_fn = (
                        None
                        if wants_responses_only
                        else (lambda: LLMManager._handle_streaming_response(client, completion_params))
                    )
                    return openai_responses.stream(
                        llm,
                        formatted_messages,
                        formatted_tools,
                        client,
                        session_key=responses_session_key,
                        effort=effort,
                        response_format=response_format,
                        fallback=fallback_fn,
                    )
                fallback_fn = (
                    None
                    if wants_responses_only
                    else (lambda: LLMManager._handle_non_streaming_response(client, completion_params))
                )
                return await openai_responses.respond(
                    llm,
                    formatted_messages,
                    formatted_tools,
                    client,
                    session_key=responses_session_key,
                    effort=effort,
                    response_format=response_format,
                    fallback=fallback_fn,
                )

            if tools and _wants_responses_api(llm):
                # Newer OpenAI models only reason while using tools on the
                # Responses API; chat completions refuses the pair.
                from cognitrix.providers import chatgpt_plan

                api_params = chatgpt_plan.build_params(
                    llm, formatted_messages, tools, effort, response_format,
                )
                # The plan route refuses an output limit; a key takes one. It
                # covers the model's reasoning too, so it is never set tiny.
                if llm.max_tokens:
                    api_params['max_output_tokens'] = max(output_token_limit(llm), 16)
                api_tier = openai_api_service_tier(llm)
                if api_tier:
                    api_params['service_tier'] = api_tier
                verbosity = resolve_text_verbosity(llm)
                if verbosity and _supports_openai_verbosity(llm.model):
                    text_cfg = dict(api_params.get('text') or {})
                    text_cfg['verbosity'] = verbosity
                    api_params['text'] = text_cfg
                # Route requests sharing a prefix to the same OpenAI cache shard
                # on API-key Responses calls (never sent on the ChatGPT plan route).
                extra = llm.extra_body if isinstance(llm.extra_body, dict) else {}
                if 'prompt_cache_key' in extra:
                    explicit = extra['prompt_cache_key']
                    if isinstance(explicit, str) and explicit.strip():
                        cleaned = explicit.strip()
                        if len(cleaned) <= _PROMPT_CACHE_KEY_MAX:
                            api_params['prompt_cache_key'] = cleaned
                else:
                    cache_key = prompt_cache_key_for(llm)
                    if cache_key:
                        api_params['prompt_cache_key'] = cache_key
                if stream:
                    return chatgpt_plan.stream(llm, api_params, client)
                return await chatgpt_plan.respond(llm, api_params, client)

            from cognitrix.providers import anthropic_native

            if anthropic_native.can_handle(llm, response_format):
                # Claude goes through Anthropic's own API so the prompt is
                # cached between the steps of a turn. The OpenAI-shaped
                # request above stays as the fallback if this one is refused.
                native_headers = dict(llm.extra_headers) if llm.extra_headers else {}
                native_base = 'https://' + anthropic_native.ANTHROPIC_HOST
                if use_helicone:
                    native_base = anthropic_native.HELICONE_ANTHROPIC_BASE
                    native_headers['Helicone-Auth'] = f'Bearer {settings.get_api_key("helicone")}'
                native_client = anthropic_native._client(native_base, llm.api_key, native_headers)
                native_params = anthropic_native.build_params(llm, formatted_messages, formatted_tools, effort)
                if stream:
                    return anthropic_native.stream(
                        native_client, native_params,
                        lambda: LLMManager._handle_streaming_response(client, completion_params),
                    )
                return await anthropic_native.respond(
                    native_client, native_params,
                    lambda: LLMManager._handle_non_streaming_response(client, completion_params),
                )

            if stream:
                return LLMManager._handle_streaming_response(client, completion_params)
            return await LLMManager._handle_non_streaming_response(client, completion_params)

        except ExecutionControlError:
            raise
        except openai.OpenAIError as e:
            detail = _error_text(e)
            logger.error(f"OpenAI API error: {detail}")
            msg = f"Error: OpenAI API encountered an issue - {detail}"
            return LLMResponse(llm_response=msg, error=msg)
        except TimeoutError:
            logger.error("Request to OpenAI API timed out")
            msg = "Error: Request timed out. Please try again later."
            return LLMResponse(llm_response=msg, error=msg)
        except Exception as e:
            logger.exception(f"Unexpected error in LLM generate_response: {str(e)}")
            msg = f"An unexpected error occurred: {str(e)}"
            return LLMResponse(llm_response=msg, error=msg)

    @staticmethod
    def _get_reasoning_from_delta(delta) -> str | None:
        """Extract reasoning from delta (provider-agnostic)."""
        if delta is None:
            return None
        for key in ('reasoning_content', 'reasoning', 'thinking'):
            val = getattr(delta, key, None)
            if val is not None and val != '':
                return str(val)
        return None

    @staticmethod
    def _parse_native_tool_calls(tool_calls: list[Any] | None, truncated: bool = False) -> list[dict[str, Any]]:
        """
        Map OpenAI-style message.tool_calls to [{name, arguments, tool_call_id}] for agent.call_tools.
        arguments is parsed from JSON string to dict.
        """
        if not tool_calls:
            return []
        result: list[dict[str, Any]] = []
        for tc in tool_calls:
            fn = getattr(tc, 'function', None) or (tc.get('function') if isinstance(tc, dict) else None)
            if not fn:
                continue
            name = getattr(fn, 'name', None) or (fn.get('name') if isinstance(fn, dict) else None)
            args_raw = getattr(fn, 'arguments', None) or (fn.get('arguments') if isinstance(fn, dict) else None)
            tool_call_id = getattr(tc, 'id', None) or (tc.get('id') if isinstance(tc, dict) else None)
            if not name:
                continue
            args: dict[str, Any] = {}
            args_error = None
            if args_raw:
                try:
                    args = json.loads(args_raw) if isinstance(args_raw, str) else (args_raw or {})
                except json.JSONDecodeError:
                    logger.warning("Tool call '%s' had malformed JSON arguments. Raw: %r", name, args_raw)
                    args_error = _malformed_arguments_error(name, args_raw, truncated)
            if not isinstance(args, dict) and args_error is None:
                args_error = _malformed_arguments_error(name, args_raw, truncated)
                args = {}
            parsed = {'name': name, 'arguments': args if args_error is None else {}, 'tool_call_id': tool_call_id}
            if args_error:
                # The tool is not run; the model gets this error instead of a
                # misleading "Missing required parameter" from empty args.
                parsed['arguments_error'] = args_error
            # Gemini's OpenAI-compat layer attaches a thought_signature under
            # extra_content that MUST be echoed back on the re-prompt.
            extra = getattr(tc, 'extra_content', None) or (tc.get('extra_content') if isinstance(tc, dict) else None)
            if extra:
                parsed['extra_content'] = extra
            result.append(parsed)
        return result

    @staticmethod
    async def _handle_streaming_response(client: Any, params: dict[str, Any]):
        # Read by the error path too: a failure inside a thinking block closes it first.
        in_reasoning = False
        timer = StreamTimer(model=str(params.get('model') or ''))
        try:
            stream = await _create_with_retry(client, params)
            timer.open()
            response = LLMResponse()
            finish_reason = None
            # Accumulate partial tool calls by index for streaming
            tool_call_accum: dict[int, dict[str, Any]] = {}
            async for chunk in stream:
                timer.event()
                timer.tier(getattr(chunk, 'service_tier', None))
                chunk_usage = getattr(chunk, 'usage', None)
                if chunk_usage:
                    response.usage = _usage_counts(chunk_usage)
                if not chunk.choices:
                    continue
                finish_reason = getattr(chunk.choices[0], 'finish_reason', None) or finish_reason
                delta = chunk.choices[0].delta
                reasoning = LLMManager._get_reasoning_from_delta(delta)
                content = delta.content if hasattr(delta, 'content') else None
                # Accumulate delta.tool_calls
                delta_tc = getattr(delta, 'tool_calls', None) or []
                for dtc in delta_tc:
                    idx = getattr(dtc, 'index', None)
                    if idx is None and isinstance(dtc, dict):
                        idx = dtc.get('index')
                    tc_id = getattr(dtc, 'id', None) or (dtc.get('id') if isinstance(dtc, dict) else None)
                    if idx is None:
                        # Some OpenAI-compat endpoints (e.g. Gemini) stream tool
                        # calls without an index: a delta carrying an id starts a
                        # new call; one without continues the last.
                        idx = len(tool_call_accum) if (tc_id or not tool_call_accum) else max(tool_call_accum)
                    if idx not in tool_call_accum:
                        tool_call_accum[idx] = {'name': '', 'arguments': '', 'tool_call_id': None}
                    extra = getattr(dtc, 'extra_content', None) or (dtc.get('extra_content') if isinstance(dtc, dict) else None)
                    if extra:
                        tool_call_accum[idx]['extra_content'] = extra
                    fn = getattr(dtc, 'function', None) or (dtc.get('function') if isinstance(dtc, dict) else None)
                    a = None
                    if fn:
                        n = getattr(fn, 'name', None) or (fn.get('name') if isinstance(fn, dict) else None)
                        a = getattr(fn, 'arguments', None) or (fn.get('arguments') if isinstance(fn, dict) else None)
                        if n:
                            tool_call_accum[idx]['name'] = (tool_call_accum[idx]['name'] or '') + (n or '')
                        if a:
                            tool_call_accum[idx]['arguments'] = (tool_call_accum[idx]['arguments'] or '') + (a or '')
                    if tc_id and not tool_call_accum[idx].get('_streamed_id'):
                        tool_call_accum[idx]['tool_call_id'] = tc_id
                    if a:
                        try:
                            from cognitrix.cards.stream import is_streamable_ui_tool, tool_arg_delta_sink

                            sink = tool_arg_delta_sink.get()
                            if sink is not None:
                                tc_name = (tool_call_accum[idx].get('name') or '').strip()
                                if is_streamable_ui_tool(tc_name):
                                    resolved_tid = tool_call_accum[idx].get('tool_call_id')
                                    if not resolved_tid:
                                        resolved_tid = f'call_{idx}'
                                        tool_call_accum[idx]['tool_call_id'] = resolved_tid
                                    tool_call_accum[idx]['_streamed_id'] = True
                                    sink(
                                        str(resolved_tid),
                                        tc_name,
                                        str(a),
                                    )
                        except Exception:
                            logger.debug('Card delta sink error ignored', exc_info=True)
                if reasoning:
                    response.add_reasoning_chunk(reasoning)
                if delta_tc:
                    # Thinking ends where the first tool call starts (after the
                    # reasoning in this same delta, if any, has started the clock).
                    response.end_reasoning()
                if reasoning:
                    if not in_reasoning:
                        response.current_chunk = '<think>' + reasoning
                        in_reasoning = True
                    else:
                        response.current_chunk = reasoning
                    yield response
                if delta_tc and in_reasoning and not content:
                    # A tool call ended the thinking: close the block now, so
                    # the chat stops counting while its arguments stream in.
                    response.current_chunk = '\n</think>\n'
                    in_reasoning = False
                    yield response
                if content:
                    timer.text()
                    emit_chunk = content
                    if in_reasoning:
                        emit_chunk = '\n</think>\n' + content
                        in_reasoning = False
                    response.add_chunk(content)
                    response.current_chunk = emit_chunk
                    yield response
            # Finalize native tool calls from accumulated fragments
            if tool_call_accum:
                sorted_items = sorted(tool_call_accum.items())
                parsed = []
                for _idx, acc in sorted_items:
                    name = (acc.get('name') or '').strip()
                    args_raw = acc.get('arguments') or '{}'
                    args_error = None
                    try:
                        args = json.loads(args_raw) if isinstance(args_raw, str) else (args_raw or {})
                    except json.JSONDecodeError:
                        args = {}
                        if name:
                            logger.warning("Streamed tool call '%s' had malformed JSON arguments. Raw: %r", name, args_raw)
                            args_error = _malformed_arguments_error(name, args_raw, finish_reason == 'length')
                    if not isinstance(args, dict):
                        args_error = _malformed_arguments_error(name, args_raw, finish_reason == 'length')
                        args = {}
                    if name:
                        item = {'name': name, 'arguments': args, 'tool_call_id': acc.get('tool_call_id')}
                        if args_error:
                            item['arguments_error'] = args_error
                        if acc.get('extra_content'):
                            item['extra_content'] = acc['extra_content']
                        parsed.append(item)
                response.tool_calls = parsed
            response.finish_reason = finish_reason
            timer.record(response, getattr(response, 'usage', None))
            # Final yield delivers tool_calls/finalization only — clear
            # current_chunk so consumers don't print the last chunk twice.
            response.current_chunk = '\n</think>\n' if in_reasoning else ''
            yield response
        except ExecutionControlError:
            raise
        except Exception as e:
            detail = _error_text(e)
            logger.exception(f"Error in streaming response: {detail}")
            msg = f"Streaming error: {detail}"
            err = LLMResponse(llm_response=msg, error=msg, timing=timer.finish(error=True))
            # Streaming consumers print current_chunk — without it the error
            # is invisible to the user. Outside any open thinking block, so
            # the chat shows it as the reply, not folded into the thought.
            err.current_chunk = ('\n</think>\n' if in_reasoning else '') + msg
            yield err

    @staticmethod
    def _get_reasoning_from_message(msg) -> str | None:
        """Extract reasoning from message (provider-agnostic)."""
        if msg is None:
            return None
        for key in ('reasoning_content', 'reasoning', 'thinking'):
            val = getattr(msg, key, None)
            if val is not None and val != '':
                return str(val)
        return None

    @staticmethod
    async def _handle_non_streaming_response(client: Any, params: dict[str, Any]):
        timer = StreamTimer(model=str(params.get('model') or ''))
        try:
            # Retry transient errors (rate limit / timeout / connection / 5xx) with
            # backoff; other errors (e.g. 400 invalid request) fail fast.
            response = await _create_with_retry(client, params)
            timer.open()
            timer.event()
            timer.tier(getattr(response, 'service_tier', None))
            msg = response.choices[0].message
            finish_reason = getattr(response.choices[0], 'finish_reason', None)
            content = msg.content or ""
            if content:
                timer.text()
            reasoning = LLMManager._get_reasoning_from_message(msg)
            native_tool_calls = LLMManager._parse_native_tool_calls(
                getattr(msg, 'tool_calls', None), truncated=finish_reason == 'length'
            )
            llm_resp = LLMResponse()
            llm_resp.finish_reason = finish_reason
            if reasoning:
                llm_resp.add_whole_reasoning(reasoning)
                llm_resp.add_chunk(f'<think>{reasoning}</think>\n\n{content}')
                llm_resp.thinking_embedded = True
            else:
                llm_resp.add_chunk(content)
            if native_tool_calls:
                llm_resp.tool_calls = native_tool_calls
            resp_usage = getattr(response, 'usage', None)
            if resp_usage:
                llm_resp.usage = _usage_counts(resp_usage)
            timer.record(llm_resp, llm_resp.usage)
            return llm_resp
        except ExecutionControlError:
            raise
        except Exception as e:
            detail = _error_text(e)
            logger.exception(f"Error in non-streaming response: {detail}")
            msg = f"Response error: {detail}"
            return LLMResponse(llm_response=msg, error=msg, timing=timer.finish(error=True))


async def async_get_supported_models(llm: LLM):
    """Fetch supported models asynchronously without blocking the event loop."""
    if str(getattr(llm, 'provider', '') or '').strip().lower() == 'openrouter':
        return await _async_openrouter_list_models(llm.api_key)
    assert_key_destination_allowed(llm.base_url, llm.api_key)
    default_headers = dict(llm.extra_headers) if getattr(llm, 'extra_headers', None) else None
    client = _get_or_create_client(llm.base_url, llm.api_key, default_headers)
    return await client.models.list()


async def _async_openrouter_list_models(api_key: str) -> list[str]:
    """Fetch model ids from OpenRouter API asynchronously."""
    try:
        import httpx

        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                'https://openrouter.ai/api/v1/models',
                headers={'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'},
            )
        if r.status_code == 200:
            return [e['id'] for e in r.json().get('data', [])]
    except Exception as e:
        logger.exception(e)
    return []


def _openrouter_list_models(api_key: str) -> list[str]:
    """Fetch model ids from OpenRouter API."""
    try:
        import httpx

        r = httpx.get(
            'https://openrouter.ai/api/v1/models',
            headers={'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'},
            timeout=10.0,
        )
        if r.status_code == 200:
            return [e['id'] for e in r.json().get('data', [])]
    except Exception as e:
        logger.exception(e)
    return []
