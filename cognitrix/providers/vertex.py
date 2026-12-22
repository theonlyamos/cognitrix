"""Google Vertex AI: Gemini through Vertex's OpenAI-compatible endpoint.

Signed in with a Google Cloud service-account key file (JSON), saved under
Settings › Models and keys like the other provider keys (sealed on disk).
Vertex takes an OAuth access token, not the file itself, and a token lasts
an hour, so agents carry ``TOKEN_PLACEHOLDER`` as their api_key (like the
ChatGPT plan) and ``VertexClient`` swaps in a current token just before each
request. The token is only ever sent to ``*aiplatform.googleapis.com``
(``is_vertex_url``), whatever base URL an agent was saved with.

The project comes from VERTEX_PROJECT, else the key file's ``project_id``;
the location from VERTEX_LOCATION, else ``global``.

The key file is a long-lived private key: it is never logged, never put in
an error message and never shared with the person's other devices
(devices/provider_keys.SHAREABLE leaves it out).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger('cognitrix.log')

PROVIDER = 'vertex'
LABEL = 'Google Vertex AI'
# The api_key agents on Vertex carry; the real token is fetched per request.
TOKEN_PLACEHOLDER = 'vertex-service-account'
SCOPE = 'https://www.googleapis.com/auth/cloud-platform'
DEFAULT_LOCATION = 'global'
# Renew a token this long before it runs out (tokens last an hour).
REFRESH_MARGIN = timedelta(minutes=5)
# A service-account file is about 2.4 KB.
MAX_CREDENTIAL_LENGTH = 16_384

_REQUIRED_FIELDS = ('client_email', 'private_key')
# Project ids: 6-30 lowercase letters, digits and hyphens (older ones may
# carry a "domain.com:" prefix).
_PROJECT = re.compile(r'^(?:[a-z0-9.-]+:)?[a-z][a-z0-9-]{4,61}[a-z0-9]$')
# Locations: global, us-central1, europe-west4, the "us"/"eu" multi-regions...
_LOCATION = re.compile(r'^[a-z][a-z0-9-]{0,40}[a-z0-9]$')
_HOST = re.compile(r'^(?:[a-z0-9-]+-)?aiplatform\.googleapis\.com$')


class VertexError(ValueError):
    """Vertex AI can't be used as set up (no or bad key file, no project...)."""


# ── the key file ────────────────────────────────────────────────────────────


def parse_service_account(raw: str) -> dict[str, Any]:
    """The key file's fields, or VertexError. Messages never quote the file."""
    text = (raw or '').strip()
    if not text:
        raise VertexError('Paste the service-account key file (JSON) first.')
    if len(text) > MAX_CREDENTIAL_LENGTH:
        raise VertexError('That is too long to be a service-account key file.')
    try:
        info = json.loads(text)
    except ValueError:
        raise VertexError('That is not a JSON key file. Paste the whole file Google Cloud downloaded.') from None
    if not isinstance(info, dict):
        raise VertexError('That is not a service-account key file.')
    if info.get('type') != 'service_account':
        raise VertexError('That is not a service-account key file (its "type" should be "service_account").')
    missing = [f for f in _REQUIRED_FIELDS if not isinstance(info.get(f), str) or not info[f].strip()]
    if missing:
        raise VertexError(f'The key file has no {" or ".join(missing)}.')
    if 'PRIVATE KEY' not in info['private_key']:
        raise VertexError('The key file\'s private_key is not a private key.')
    return info


def normalize_credential(raw: str) -> str:
    """The key file as compact JSON, ready to save. Raises VertexError."""
    return json.dumps(parse_service_account(raw), separators=(',', ':'), sort_keys=True)


def saved_credential() -> str:
    from cognitrix.providers.saved_keys import get_saved_key

    return get_saved_key(PROVIDER)


def client_email(raw: str | None = None) -> str:
    """The service account's address, to show which key is saved ('' if none)."""
    raw = saved_credential() if raw is None else raw
    try:
        return str(parse_service_account(raw).get('client_email') or '')
    except VertexError:
        return ''


# ── where requests go ───────────────────────────────────────────────────────


def project_id(info: dict[str, Any] | None = None) -> str:
    from cognitrix.app_settings import get as app_setting

    configured = str(app_setting('VERTEX_PROJECT', '') or '').strip()
    if configured:
        return configured
    if info is None:
        raw = saved_credential()
        try:
            info = parse_service_account(raw) if raw else {}
        except VertexError:
            info = {}
    return str(info.get('project_id') or '').strip()


def location() -> str:
    from cognitrix.app_settings import get as app_setting

    return str(app_setting('VERTEX_LOCATION', '') or '').strip().lower() or DEFAULT_LOCATION


def base_url(project: str, loc: str = DEFAULT_LOCATION) -> str:
    """Vertex's OpenAI-compatible address for ``project`` in ``loc``."""
    project = (project or '').strip()
    loc = (loc or DEFAULT_LOCATION).strip().lower()
    if not project:
        raise VertexError('No Google Cloud project for Vertex AI. Set it under Settings › Models and keys, '
                          'or use a key file that names one.')
    if not _PROJECT.match(project):
        raise VertexError(f"'{project}' is not a Google Cloud project id.")
    if not _LOCATION.match(loc):
        raise VertexError(f"'{loc}' is not a Vertex AI location.")
    host = 'aiplatform.googleapis.com' if loc == 'global' else f'{loc}-aiplatform.googleapis.com'
    return f'https://{host}/v1/projects/{project}/locations/{loc}/endpoints/openapi'


def current_base_url() -> str:
    """The address for the saved settings. Raises VertexError."""
    return base_url(project_id(), location())


def is_vertex_url(url: str) -> bool:
    """True for an https address on Vertex AI's own hosts, the only place a token may go."""
    try:
        parts = urlsplit((url or '').strip())
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == 'https'
        and not parts.username and not parts.password
        and port in (None, 443)
        and bool(_HOST.match((parts.hostname or '').lower()))
    )


def model_name(model: str) -> str:
    """Vertex names models publisher/model; a plain Gemini name gets ``google/``."""
    model = (model or '').strip()
    if model and '/' not in model:
        return f'google/{model}'
    return model


# ── access tokens ───────────────────────────────────────────────────────────

_lock = threading.Lock()
_refresh_lock = threading.Lock()
# (fingerprint of the key file, google-auth Credentials) for the saved file.
_creds: tuple[str, Any] | None = None


def _load_credentials(info: dict[str, Any]) -> Any:
    """google-auth Credentials for the key file (imported here: it's only needed on Vertex)."""
    from google.oauth2 import service_account

    return service_account.Credentials.from_service_account_info(info, scopes=[SCOPE])


def _transport_request() -> Any:
    from google.auth.transport.requests import Request

    return Request()


def _credentials(raw: str) -> Any:
    """One Credentials object per key file, so its token is reused until it expires."""
    global _creds
    fingerprint = hashlib.sha256(raw.encode('utf-8')).hexdigest()
    with _lock:
        if _creds is not None and _creds[0] == fingerprint:
            return _creds[1]
    creds = _load_credentials(parse_service_account(raw))
    with _lock:
        if _creds is None or _creds[0] != fingerprint:
            _creds = (fingerprint, creds)
        return _creds[1]


def _utcnow() -> datetime:
    # google-auth keeps expiry as a naive UTC datetime.
    return datetime.now(UTC).replace(tzinfo=None)


def _fresh(creds: Any) -> bool:
    token = getattr(creds, 'token', None)
    expiry = getattr(creds, 'expiry', None)
    if not token:
        return False
    if expiry is None:
        return True
    if getattr(expiry, 'tzinfo', None) is not None:
        expiry = expiry.astimezone(UTC).replace(tzinfo=None)
    return expiry - _utcnow() > REFRESH_MARGIN


def _refresh_blocking(creds: Any, stale: str | None, force: bool) -> str:
    """Renew the token (google-auth blocks: run off the event loop)."""
    with _refresh_lock:
        token = getattr(creds, 'token', None)
        # Someone else renewed it while this call waited for the lock.
        if token and token != stale and _fresh(creds):
            return token
        if not force and _fresh(creds):
            return token
        try:
            creds.refresh(_transport_request())
        except Exception as exc:  # google.auth.exceptions.RefreshError, TransportError...
            # The error names the problem (invalid_grant, a disabled key...),
            # never the key itself.
            logger.warning('Google refused to renew the Vertex AI access token: %s', type(exc).__name__)
            raise VertexError(
                f"Google didn't give Vertex AI an access token ({type(exc).__name__}). Check that the "
                'service-account key is still active and has the Vertex AI User role.'
            ) from None
        token = getattr(creds, 'token', None)
        if not token:
            raise VertexError("Google didn't give Vertex AI an access token.")
        return token


async def access_token(*, force_refresh: bool = False) -> str:
    """A current access token for the saved key file, renewed close to expiry."""
    raw = saved_credential()
    if not raw:
        raise VertexError('No Google Vertex AI key file is saved. Add one under Settings › Models and keys.')
    creds = _credentials(raw)
    if not force_refresh and _fresh(creds):
        return creds.token
    return await asyncio.to_thread(_refresh_blocking, creds, getattr(creds, 'token', None), force_refresh)


def forget() -> None:
    """Drop the cached credentials (the key file was replaced or removed)."""
    global _creds, _last_token
    with _lock:
        _creds = None
    _drop_clients(_last_token)
    _last_token = ''


# ── the client ──────────────────────────────────────────────────────────────

# The token the cached OpenAI client was last made for; its client is dropped
# when the token changes, so an hourly token doesn't leave a client behind.
_last_token = ''


def _drop_clients(token: str) -> None:
    if not token:
        return
    from cognitrix.providers import base

    for key in [k for k in base._client_cache if k[1] == token]:
        base._client_cache.pop(key, None)


def _client(url: str, token: str, headers: dict[str, str] | None) -> Any:
    global _last_token
    from cognitrix.providers import base

    if token != _last_token:
        _drop_clients(_last_token)
        _last_token = token
    return base._get_or_create_client(url, token, headers)


class VertexClient:
    """Stands in for an AsyncOpenAI client on Vertex.

    Each ``chat.completions.create`` call reads a current token first, and a
    401 gets one forced token renewal and a second try. The address is
    worked out from the settings at call time and must be a Vertex host.
    """

    def __init__(self, url: str | None = None, default_headers: dict[str, str] | None = None):
        url = url or current_base_url()
        if not is_vertex_url(url):
            from cognitrix.providers.base import ProviderKeyDestinationError

            raise ProviderKeyDestinationError(
                f"Vertex AI access tokens only go to aiplatform.googleapis.com, not '{url}'.")
        self.base_url = url
        self.default_headers = dict(default_headers or {})
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **params: Any) -> Any:
        import openai

        token = await access_token()
        headers = self.default_headers or None
        try:
            return await _client(self.base_url, token, headers).chat.completions.create(**params)
        except openai.AuthenticationError:
            logger.info('Vertex AI refused the access token; renewing it and trying once more')
            token = await access_token(force_refresh=True)
            return await _client(self.base_url, token, headers).chat.completions.create(**params)


# ── request params ──────────────────────────────────────────────────────────

# Vertex's reasoning_effort takes minimal, low, medium or high.
_EFFORTS = {'none': 'minimal', 'xhigh': 'high', 'max': 'high'}
# Gemini 4 and 3.8 Flash reject 'minimal' on Vertex (HTTP 400); their lowest level is 'low'.
_NO_MINIMAL_EFFORTS = {'none': 'low', 'minimal': 'low', 'xhigh': 'high', 'max': 'high'}


def _no_minimal_effort(model: str) -> bool:
    lower = model.lower()
    return (
        lower.startswith('google/gemini-4-')
        or lower == 'google/gemini-3.8-flash'
        or lower.startswith('google/gemini-3.8-flash-')
    )


def apply_param_rules(params: dict[str, Any]) -> dict[str, Any]:
    """Shape a chat.completions request for Vertex."""
    model = model_name(str(params.get('model') or ''))
    params['model'] = model
    if model.lower().startswith('xai/grok-'):
        # Vertex Grok models do not support reasoning_effort.
        params.pop('reasoning_effort', None)
    else:
        effort = params.get('reasoning_effort')
        if effort:
            efforts = _NO_MINIMAL_EFFORTS if _no_minimal_effort(model) else _EFFORTS
            params['reasoning_effort'] = efforts.get(effort, effort)
    # Vertex refuses reasoning_effort together with a thinking_config.
    extra = params.get('extra_body')
    google = extra.get('google') if isinstance(extra, dict) else None
    if isinstance(google, dict) and google.get('thinking_config') is not None:
        params.pop('reasoning_effort', None)
    return params


# ── config ──────────────────────────────────────────────────────────────────


def runtime_config(overrides: dict[str, Any], default_temperature: float, default_max_tokens: int) -> dict[str, Any]:
    """Config for an LLM on Vertex. Raises MissingApiKey with no key file,
    VertexError when the project or location is unusable."""
    from cognitrix.config import settings
    from cognitrix.providers.base import MissingApiKey

    if not saved_credential():
        raise MissingApiKey(
            "Missing service-account key file for provider 'vertex'. "
            'Add it in Settings, Models and keys.'
        )
    model = overrides.get('model') or settings.get_default_model(PROVIDER)
    if not model:
        raise ValueError("Missing model for provider 'vertex'. Pick a model for the agent, or pass model.")
    temperature = overrides.get('temperature')
    max_tokens = overrides.get('max_tokens')
    config: dict[str, Any] = {
        'provider': PROVIDER,
        'base_url': current_base_url(),
        'api_key': TOKEN_PLACEHOLDER,
        'model': model,
        'temperature': default_temperature if temperature is None else temperature,
        'max_tokens': default_max_tokens if max_tokens is None else max_tokens,
    }
    for k in ('extra_headers', 'extra_body', 'response_format'):
        if overrides.get(k) is not None:
            config[k] = overrides[k]
    return config
