"""Each provider's live model list, for the model pickers.

The pickers start from the curated lists in ``frontend/src/lib/providers.ts``
(good defaults, in a useful order). This module adds what the provider itself
lists for the engine's key, newest first, and says which models are retired
or on their way out, so the pickers can hide them, curated ones included.

Where a provider says it:
- OpenAI: ``shutdown_date`` on each model.
- Anthropic: ``lifecycle`` / ``deprecated_at`` / ``retires_at``.
- OpenRouter: ``expiration_date`` (its list is public: no key needed).
- Google: no dates, but a shut model leaves the list, so the list is
  ``complete`` and a curated model missing from it is gone.
Others (Groq, Cerebras, Ollama, Bedrock) use the OpenAI-style ``/models``.

Lists are kept 10 minutes in memory and on disk, so a restart or a failed
call still has the last good list. Keys never leave the engine: only model
ids, names and dates go to the browser.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

TTL = 600
TIMEOUT = 12
# Most a picker shows under "From your account" (OpenRouter lists hundreds).
MAX_SHOWN = 120

# Model ids that aren't chat models (OpenAI, Google and OpenRouter list everything).
NOT_CHAT = ('embed', 'whisper', 'tts', 'dall-e', 'davinci', 'babbage', 'moderation',
            'transcribe', 'audio', 'realtime', 'image', 'imagen', 'veo', 'sora', 'aqa', 'guard',
            'lyria', 'genie', 'robotics', 'live', 'banana', 'deep-research', 'computer-use',
            'healthcare', 'search-api', 'omni-', 'antigravity', 'orpheus')
# Providers whose list holds every model the key can use, so a curated model
# missing from it is gone (or not open to this key) and can be hidden.
COMPLETE = frozenset({'openai', 'anthropic', 'google'})


@dataclass
class ModelList:
    models: list[str] = field(default_factory=list)
    """Chat model ids the provider offers, newest first, retiring ones left out."""
    names: dict[str, str] = field(default_factory=dict)
    """Display names the provider gives, where it gives one."""
    retired: dict[str, str] = field(default_factory=dict)
    """Model id -> the date it stops (or stopped) working, ISO; '' when undated."""
    complete: bool = False
    fetched_at: float = 0.0

    def public(self, *, live: bool) -> dict[str, Any]:
        # A complete list goes out whole (they're short), so the picker can
        # tell a missing curated model; a long open list is cut to the newest.
        shown = self.models if self.complete else self.models[:MAX_SHOWN]
        out: dict[str, Any] = {
            'models': shown,
            'names': {m: self.names[m] for m in shown if m in self.names},
            'retired': self.retired,
            'complete': self.complete,
            'live': live,
        }
        if self.fetched_at:
            out['fetched_at'] = datetime.fromtimestamp(self.fetched_at, UTC).isoformat()
        return out


_lock = threading.Lock()
_memory: dict[str, tuple[float, ModelList]] = {}
# When forget() ran: a saved list from before then may be from an old key.
_forgot_at: dict[str, float] = {}


def _cache_file() -> Path:
    from cognitrix.config import settings

    return Path(settings.workdir) / 'model-lists.json'


def _read_disk() -> dict[str, Any]:
    try:
        return json.loads(_cache_file().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _write_disk(provider: str, found: ModelList) -> None:
    try:
        with _lock:
            data = _read_disk()
            data[provider] = asdict(found)
            path = _cache_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix('.tmp')
            tmp.write_text(json.dumps(data), encoding='utf-8')
            tmp.replace(path)
    except OSError:
        logger.info('Could not save the %s model list', provider, exc_info=True)


def _from_disk(provider: str) -> ModelList | None:
    row = _read_disk().get(provider)
    if not isinstance(row, dict):
        return None
    try:
        return ModelList(
            models=[str(m) for m in row.get('models') or []],
            names={str(k): str(v) for k, v in (row.get('names') or {}).items()},
            retired={str(k): str(v) for k, v in (row.get('retired') or {}).items()},
            complete=bool(row.get('complete')),
            fetched_at=float(row.get('fetched_at') or 0),
        )
    except (TypeError, ValueError):
        return None


def forget(provider: str | None = None) -> None:
    """Drop cached lists (all, or one provider's), e.g. after a key change.
    The saved copy stays as a fallback for when the provider can't be reached."""
    if provider is None:
        _memory.clear()
    else:
        _memory.pop(provider, None)
    _forgot_at[provider or '*'] = time.time()


def cached(provider: str) -> ModelList | None:
    """The last list fetched for ``provider``, however old, without a network call."""
    hit = _memory.get(provider)
    if hit:
        return hit[1]
    return _from_disk(provider)


def retired_ids(provider: str) -> set[str]:
    """Models known to be retired or retiring, from the last fetched list only."""
    found = cached(provider)
    return set(found.retired) if found else set()


def get(provider: str, *, refresh: bool = False) -> tuple[ModelList, bool]:
    """``(list, live)``: a fresh list, or the last good one with live False when
    the provider can't be reached. Raises when there's nothing to fall back on."""
    hit = _memory.get(provider)
    if hit and not refresh and time.monotonic() - hit[0] < TTL:
        return hit[1], True
    if not refresh:
        disk = _from_disk(provider)
        forgot = max(_forgot_at.get('*', 0.0), _forgot_at.get(provider, 0.0))
        if disk and disk.fetched_at > forgot and time.time() - disk.fetched_at < TTL:
            _memory[provider] = (time.monotonic() - (time.time() - disk.fetched_at), disk)
            return disk, True
    try:
        found = fetch(provider)
    except Exception as exc:
        from cognitrix.providers.base import MissingApiKey

        # No key any more: an old list would offer models nothing can run.
        stale = None if isinstance(exc, MissingApiKey) else cached(provider)
        if stale and stale.models:
            logger.info('Listing %s models failed; using the list from before', provider, exc_info=True)
            return stale, False
        raise
    found.fetched_at = time.time()
    _memory[provider] = (time.monotonic(), found)
    _write_disk(provider, found)
    return found, True


# ── fetching ─────────────────────────────────────────────────────────────


def _is_chat(model_id: str) -> bool:
    low = model_id.lower()
    return bool(low) and not any(word in low for word in NOT_CHAT)


def _stamp(value: Any) -> float:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        except ValueError:
            return 0.0
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


# gpt-5.5-2026-04-23, claude-x-20251001: a dated copy of a model.
_DATED = re.compile(r'-(?:\d{4}-\d{2}-\d{2}|\d{8})$')


def _build(rows: list[dict[str, Any]], *, complete: bool) -> ModelList:
    """rows: {id, name, created, retires} with ``retires`` None, '' (undated) or ISO."""
    rows = sorted(rows, key=lambda r: _stamp(r.get('created')), reverse=True)
    out = ModelList(complete=complete)
    for row in rows:
        model_id = str(row.get('id') or '').strip()
        if not model_id:
            continue
        if not _is_chat(model_id):
            continue
        retires = row.get('retires')
        if retires is not None:
            out.retired[model_id] = str(retires)[:10]
            continue
        if model_id in out.models:
            continue
        out.models.append(model_id)
        name = str(row.get('name') or '').strip()
        if name and name != model_id:
            out.names[model_id] = name
    # A dated copy only clutters the picker when its plain name is listed too.
    listed = set(out.models)
    out.models = [m for m in out.models if not (_DATED.search(m) and _DATED.sub('', m) in listed)]
    return out


def _config(provider: str) -> dict[str, Any]:
    from cognitrix.providers.base import _resolve_runtime_config

    return _resolve_runtime_config(provider)


def _get_json(url: str, *, headers: dict[str, str] | None = None, params: dict[str, Any] | None = None) -> Any:
    response = httpx.get(url, headers=headers, params=params, timeout=TIMEOUT)
    response.raise_for_status()
    return response.json()


def _root(base_url: str, suffix: str) -> str:
    """https://api.openai.com/v1 -> https://api.openai.com/v1/models."""
    return base_url.rstrip('/') + suffix


def _openai(provider: str) -> ModelList:
    config = _config(provider)
    data = _get_json(_root(config['base_url'], '/models'),
                     headers={'Authorization': f"Bearer {config['api_key']}"})
    rows = []
    for m in data.get('data') or []:
        shutdown = m.get('shutdown_date')
        rows.append({'id': m.get('id'), 'created': m.get('created'),
                     # A dated shutdown means it's on its way out: hide it now.
                     'retires': shutdown if shutdown else None})
    return _build(rows, complete=provider == 'openai')


def _anthropic() -> ModelList:
    config = _config('anthropic')
    headers = {'x-api-key': config['api_key'], 'anthropic-version': '2023-06-01'}
    url = _root(config['base_url'], '/models')
    rows: list[dict[str, Any]] = []
    after = None
    for _ in range(20):
        params: dict[str, Any] = {'limit': 1000}
        if after:
            params['after_id'] = after
        page = _get_json(url, headers=headers, params=params)
        for m in page.get('data') or []:
            lifecycle = str(m.get('lifecycle') or 'active').lower()
            retiring = lifecycle != 'active' or m.get('deprecated_at') or m.get('retires_at')
            rows.append({'id': m.get('id'), 'name': m.get('display_name'),
                         'created': m.get('created_at'),
                         'retires': (m.get('retires_at') or m.get('deprecated_at') or '') if retiring else None})
        if not page.get('has_more') or not page.get('last_id'):
            break
        after = page['last_id']
    return _build(rows, complete=True)


def _google() -> ModelList:
    config = _config('google')
    # The native list (the OpenAI-style one has no generation methods).
    url = 'https://generativelanguage.googleapis.com/v1beta/models'
    rows: list[dict[str, Any]] = []
    token = None
    for _ in range(20):
        params: dict[str, Any] = {'pageSize': 1000}
        if token:
            params['pageToken'] = token
        page = _get_json(url, headers={'x-goog-api-key': config['api_key']}, params=params)
        for m in page.get('models') or []:
            if 'generateContent' not in (m.get('supportedGenerationMethods') or []):
                continue
            model_id = str(m.get('name') or '').removeprefix('models/')
            # No dates here: Google lists older families first, so later is newer.
            rows.append({'id': model_id, 'name': m.get('displayName'), 'created': len(rows) + 1})
        token = page.get('nextPageToken')
        if not token:
            break
    return _build(rows, complete=True)


def _openrouter() -> ModelList:
    from cognitrix.config import settings
    from cognitrix.providers.saved_keys import get_saved_key

    key = settings.get_api_key('openrouter') or get_saved_key('openrouter')
    data = _get_json('https://openrouter.ai/api/v1/models',
                     headers={'Authorization': f'Bearer {key}'} if key else None)
    rows = []
    for m in data.get('data') or []:
        arch = m.get('architecture') or {}
        outputs = arch.get('output_modalities') or ['text']
        model_id = str(m.get('id') or '')
        # Batch-only copies and "~" moving aliases only clutter a picker.
        if 'text' not in outputs or model_id.endswith(':batch') or model_id.startswith('~'):
            continue
        expires = m.get('expiration_date')
        # "OpenAI: GPT-6.3 Astra": the maker stays, as OpenRouter has many.
        rows.append({'id': m.get('id'), 'name': m.get('name'),
                     'created': m.get('created'), 'retires': expires if expires else None})
    return _build(rows, complete=False)


def fetch(provider: str) -> ModelList:
    """Ask the provider now. Raises on any failure (no key, network, 4xx)."""
    if provider == 'anthropic':
        return _anthropic()
    if provider == 'google':
        return _google()
    if provider == 'openrouter':
        return _openrouter()
    return _openai(provider)
