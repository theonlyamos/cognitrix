"""Each provider's live model list, for the model pickers.

The pickers start from the curated lists in ``frontend/src/lib/providers.ts``
(good defaults, in a useful order). This module adds what the provider itself
lists for the key a chat would use, newest first, and says which models are
retired or on their way out, so the pickers can hide them, curated ones
included.

Where a provider says it:
- OpenAI: ``shutdown_date`` on each model.
- Anthropic (its own API): ``lifecycle`` / ``deprecated_at`` / ``retires_at``.
- OpenRouter: ``expiration_date`` (its list is public: no key needed).
- Google (its own API): no dates, but a shut model leaves the list, so the
  list is ``complete`` and a curated model missing from it is gone.
Others, and Anthropic or Google behind another address, use the OpenAI-style
``/models``. Coding agent CLIs are asked through the CLI itself
(cli_models.py); Claude Code has no list, so the Anthropic list stands in.

Each list belongs to one address and key (or one CLI sign-in): its
``source``, a slow hash of them. Lists are kept 10 minutes in memory and on
disk (one file per provider and source), so a restart or a failed call still
has the last good list for that same source, never another one's. Keys never
leave the engine: only model ids, names and dates go to the browser.
"""
from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from concurrent.futures import Future
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

logger = logging.getLogger(__name__)

TTL = 600
TIMEOUT = 12
# Most a picker shows under "From your account" (OpenRouter lists hundreds).
MAX_SHOWN = 120
# A complete list goes out whole up to this many (OpenCode can list 600+).
MAX_COMPLETE = 400
# Saved lists for a key nobody uses any more go after this long.
KEEP_DAYS = 30

# Words that make a model id something other than a chat model, matched as
# whole parts of the id (split on - / _ . :), so "delivery-assistant" stays.
NOT_CHAT_WORDS = frozenset({
    'embed', 'embedding', 'embeddings', 'whisper', 'tts', 'davinci', 'babbage', 'moderation',
    'transcribe', 'audio', 'realtime', 'image', 'imagen', 'veo', 'sora', 'aqa', 'guard', 'lyria',
    'genie', 'robotics', 'live', 'banana', 'healthcare', 'antigravity', 'orpheus',
})
NOT_CHAT_PARTS = ('dall-e', 'deep-research', 'computer-use', 'search-api')
ANTHROPIC_HOST = 'api.anthropic.com'
GOOGLE_HOST = 'generativelanguage.googleapis.com'
OPENROUTER_URL = 'https://openrouter.ai/api/v1'
# Providers whose own list holds every model the key can use.
COMPLETE = frozenset({'openai', 'anthropic', 'google'})


class BadList(ValueError):
    """The provider answered, but not with a model list."""


@dataclass
class ModelList:
    models: list[str] = field(default_factory=list)
    """Chat model ids the provider offers, newest first, retiring ones left out."""
    names: dict[str, str] = field(default_factory=dict)
    """Display names the provider gives, where it gives one."""
    retired: dict[str, str] = field(default_factory=dict)
    """Model id -> the date it stops working, ISO; '' when that date isn't known."""
    complete: bool = False
    fetched_at: float = 0.0
    source: str = ''
    """Slow hash of the address and key (or CLI sign-in) it was listed with."""
    provider: str = ''
    updating: bool = False
    """An older list, shown while a new one is fetched: ask again shortly."""
    provisional: bool = False
    """It may belong to another sign-in (a CLI's previous account, or a saved
    list whose sign-in can't be told apart): shown, never trusted."""

    def public(self, *, live: bool, reason: str = '') -> dict[str, Any]:
        # A complete list goes out whole, so the picker can tell a missing
        # curated model; a long open list is cut to the newest.
        whole = self.complete and len(self.models) <= MAX_COMPLETE and not self.provisional
        shown = self.models if whole else self.models[:MAX_SHOWN]
        out: dict[str, Any] = {
            'models': shown,
            'names': {m: self.names[m] for m in shown if m in self.names},
            # Another account's list says nothing about what this one lacks.
            'retired': {} if self.provisional else self.retired,
            'complete': whole,
            'live': live,
        }
        if self.fetched_at:
            out['fetched_at'] = datetime.fromtimestamp(self.fetched_at, UTC).isoformat()
        if reason:
            out['reason'] = reason
        if self.updating:
            out['updating'] = True
        if self.provisional:
            out['provisional'] = True
        return out


@dataclass(frozen=True)
class Target:
    """One resolution of where a list comes from. Fetching and saving use
    this same snapshot, so a list is never saved under another key's source."""
    provider: str
    base_url: str = ''
    key: str = ''
    source: str = ''
    verified: bool = True
    """False for a CLI whose sign-in can't be told apart (Antigravity): its
    saved list is only a stand-in after a restart until it's asked again."""


# ── where a list comes from ──────────────────────────────────────────────


def _config(provider: str) -> dict[str, Any]:
    from cognitrix.providers.base import _resolve_runtime_config

    return _resolve_runtime_config(provider)


def _endpoint(provider: str) -> tuple[str, str]:
    """(address, key) the engine would use; OpenRouter's list needs no key."""
    from cognitrix.providers.base import MissingApiKey

    try:
        config = _config(provider)
    except MissingApiKey:
        if provider != 'openrouter':
            raise
        from cognitrix.app_settings import get as app_setting

        return (app_setting('OPENROUTER_BASE_URL') or OPENROUTER_URL), ''
    return str(config['base_url']), str(config['api_key'])


@functools.lru_cache(maxsize=128)
def _fingerprint(provider: str, where: str, key: str) -> str:
    # A slow key-derivation hash, not a plain one: the result is saved on disk.
    digest = hashlib.scrypt(f'{where}\n{key}'.encode(), salt=f'cognitrix-model-list:{provider}'.encode(),
                            n=2 ** 12, r=8, p=1, dklen=12)
    return digest.hex()


def target(provider: str, llm: Any = None) -> Target:
    """Where ``provider``'s list comes from now. ``llm``: an agent's own LLM;
    on its own provider a chat keeps its key and address (base.build_turn_llm),
    so its list comes from there too. Raises when there's no key or no CLI."""
    from cognitrix.providers import harness

    if harness.is_harness(provider):
        from cognitrix.providers import cli_models

        identity, known = cli_models.identity(provider)
        return Target(provider, source=_fingerprint(provider, identity, ''), verified=known)
    base_url, key = _endpoint(provider)
    own_url = str(getattr(llm, 'base_url', '') or '') if llm is not None else ''
    own_key = str(getattr(llm, 'api_key', '') or '') if llm is not None else ''
    if llm is not None and str(getattr(llm, 'provider', '') or '').lower() == provider and (own_url or own_key):
        from cognitrix.providers.base import assert_key_destination_allowed

        base_url, key = own_url or base_url, own_key or key
        # An engine key only goes where the engine would send it.
        assert_key_destination_allowed(base_url, key)
    return Target(provider, base_url, key, _fingerprint(provider, base_url, key))


# ── the cache ────────────────────────────────────────────────────────────

_memory: dict[str, tuple[float, ModelList]] = {}


def _cache_dir() -> Path:
    from cognitrix.config import settings

    return Path(settings.workdir) / 'model-lists'


def _file(provider: str, source: str) -> Path:
    safe = re.sub(r'[^a-z0-9-]', '_', provider.lower())
    return _cache_dir() / f'{safe}-{source}.json'


def _write_disk(provider: str, found: ModelList) -> None:
    """One file per provider and source, replaced whole: two engines sharing
    the folder never write over each other's other lists."""
    folder = _cache_dir()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.list-', suffix='.tmp', dir=folder)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                json.dump(asdict(found), fh)
            os.replace(tmp, _file(provider, found.source))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        cutoff = time.time() - KEEP_DAYS * 86400
        for old in folder.glob(_file(provider, '*').name):
            try:
                if old.stat().st_mtime < cutoff:
                    old.unlink()
            except OSError:
                pass
    except OSError:
        logger.info('Could not save the %s model list', provider, exc_info=True)


def _from_disk(provider: str, source: str) -> ModelList | None:
    try:
        row = json.loads(_file(provider, source).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(row, dict) or row.get('source') != source:
        return None
    try:
        return ModelList(
            models=[str(m) for m in row.get('models') or []],
            names={str(k): str(v) for k, v in (row.get('names') or {}).items()},
            retired={str(k): str(v) for k, v in (row.get('retired') or {}).items()},
            complete=bool(row.get('complete')),
            fetched_at=float(row.get('fetched_at') or 0),
            source=source,
            provider=provider,
        )
    except (TypeError, ValueError, AttributeError):
        return None


def _cached(t: Target) -> ModelList | None:
    hit = _memory.get(t.source)
    if hit:
        return hit[1]
    return _from_disk(t.provider, t.source)


def forget(provider: str | None = None) -> None:
    """Drop lists held in memory, e.g. after a key change. A saved copy is
    only used again for the very same address and key."""
    if provider is None:
        _memory.clear()
        return
    for source, (_at, found) in list(_memory.items()):
        if found.provider == provider:
            _memory.pop(source, None)


def _remember(provider: str, found: ModelList) -> None:
    found.provider = provider
    _memory[found.source] = (time.monotonic() - max(0.0, time.time() - found.fetched_at), found)


class CoolingDown(RuntimeError):
    """The last try for this list failed a moment ago and there's nothing to show."""


def get(provider: str, *, refresh: bool = False, llm: Any = None) -> tuple[ModelList, bool]:
    """``(list, live)``: a fresh list, or the last good one for the same
    source with live False when the provider can't be reached. Raises when
    there's nothing to fall back on (no key, no CLI, nothing saved).

    Without ``refresh`` a picker never waits on a list it already has: an
    older list for the same source comes back at once with ``updating`` set
    while a new one is fetched in the background, so the picker asks again
    shortly and gets it. A coding agent CLI now on another account (its
    source follows the account, not its files' times) shows its previous
    list the same way, marked ``provisional``, until its own arrives; if that
    fetch fails, nothing of the other account's stays. After a failure an
    ordinary ask waits RETRY_AFTER before trying again; Refresh always tries."""
    if provider == 'claude-code':
        return _claude_code(refresh)
    t = target(provider, llm)
    if not refresh:
        hit = _memory.get(t.source)
        if hit and time.monotonic() - hit[0] < TTL:
            return hit[1], True
        disk = None if hit else _from_disk(provider, t.source)
        # A saved list whose sign-in can't be told apart is only a stand-in.
        unsure = hit is None and not t.verified
        if disk and time.time() - disk.fetched_at < TTL and not unsure:
            _remember(provider, disk)
            return disk, True
        older = hit[1] if hit else disk
        if older is not None:
            if _recently_failed(t.source):
                return replace(older, provisional=unsure), False
            _fetch_shared(t, llm)
            return replace(older, updating=True, provisional=unsure), True
        if _recently_failed(t.source):
            raise CoolingDown(f'listing {provider} models failed a moment ago')
        if _is_cli(provider):
            last = _latest(provider, besides=t.source)
            if last is not None:
                _fetch_shared(t, llm)
                return replace(last, updating=True, provisional=True), True
    try:
        found = _fetch_shared(t, llm).result()
    except Exception:
        stale = _cached(t)
        if stale is not None:
            logger.info('Listing %s models failed; using the list from before', provider, exc_info=True)
            return replace(stale, provisional=t.source not in _memory and not t.verified), False
        raise
    return found, True


def _is_cli(provider: str) -> bool:
    from cognitrix.providers import harness

    return harness.is_harness(provider)


# One fetch per source at a time: pickers asking together (or a Refresh
# while the background fetch runs) share it, so a CLI is never started twice.
_inflight: dict[str, Future] = {}
_inflight_lock = threading.Lock()
_failed: dict[str, float] = {}
# After a failed fetch, older lists are shown as they are for this long
# before the background tries again.
RETRY_AFTER = 60


def _recently_failed(source: str) -> bool:
    at = _failed.get(source)
    return at is not None and time.monotonic() - at < RETRY_AFTER


def _fetch_shared(t: Target, llm: Any = None) -> Future:
    """Start (or join) the fetch for ``t``; it keeps what it finds."""
    with _inflight_lock:
        running = _inflight.get(t.source)
        if running is not None:
            return running
        future: Future = Future()
        _inflight[t.source] = future

    def run() -> None:
        try:
            found = fetch(t)
            _keep(t, found, llm)
        except BaseException as exc:  # noqa: BLE001 - handed to whoever waits
            _failed[t.source] = time.monotonic()
            future.set_exception(exc)
        else:
            _failed.pop(t.source, None)
            future.set_result(found)
        finally:
            with _inflight_lock:
                if _inflight.get(t.source) is future:
                    _inflight.pop(t.source, None)

    try:
        threading.Thread(target=run, name=f'model-list-{t.provider}', daemon=True).start()
    except BaseException as exc:
        # No worker: release anyone already waiting and let the next ask start one.
        with _inflight_lock:
            if _inflight.get(t.source) is future:
                _inflight.pop(t.source, None)
        future.set_exception(exc)
    return future


def _keep(t: Target, found: ModelList, llm: Any = None) -> None:
    found.fetched_at = time.time()
    found.source = t.source
    found.provider = t.provider
    # An agent's own key fixes its source; otherwise the settings (or a
    # CLI's account) must still be the ones it was asked with. If they
    # changed meanwhile, whose list this is can't be told: answer, don't keep.
    if llm is None or _is_cli(t.provider):
        try:
            if target(t.provider).source != t.source:
                return
        except Exception:
            return
    _remember(t.provider, found)
    _write_disk(t.provider, found)


def _latest(provider: str, besides: str = '') -> ModelList | None:
    """The newest list this provider has from another source (memory, then disk)."""
    best: ModelList | None = None
    for _at, found in _memory.values():
        if found.source == besides:
            continue
        if found.provider == provider and (best is None or found.fetched_at > best.fetched_at):
            best = found
    if best is not None:
        return best
    try:
        files = sorted(_cache_dir().glob(_file(provider, '*').name), key=lambda f: f.stat().st_mtime, reverse=True)
    except OSError:
        return None
    for path in files[:5]:
        source = path.stem.rsplit('-', 1)[-1]
        found = None if source == besides else _from_disk(provider, source)
        if found is not None:
            return found
    return None


def _claude_code(refresh: bool) -> tuple[ModelList, bool]:
    """Claude Code has no list of its own: the Anthropic list, as is (its
    freshness, date and retirements). Partial: the CLI also takes aliases.
    Falls back to the static Claude Code model list when no Anthropic API key
    is saved."""
    from cognitrix.providers import harness
    from cognitrix.providers.base import MissingApiKey

    try:
        found, live = get('anthropic', refresh=refresh)
    except MissingApiKey:
        spec = harness.get_harness('claude-code')
        models = list(spec.models) if spec else []
        return ModelList(models=models, complete=False, provider='claude-code'), False
    view = ModelList(
        models=[m for m in found.models if m.startswith('claude-')],
        names={m: n for m, n in found.names.items() if m.startswith('claude-')},
        retired={m: d for m, d in found.retired.items() if m.startswith('claude-')},
        complete=False, fetched_at=found.fetched_at, source=found.source, updating=found.updating,
        provisional=found.provisional)
    return view, live


def _current(provider: str) -> ModelList | None:
    """The last list for the engine's own source, however old. No network call."""
    try:
        if provider == 'claude-code':
            return _claude_code_cached()
        t = target(provider)
        hit = _memory.get(t.source)
        if hit:
            return hit[1]
        disk = _from_disk(t.provider, t.source)
        if disk is None:
            return None
        return replace(disk, provisional=not t.verified)
    except Exception:
        return None


def _claude_code_cached() -> ModelList | None:
    found = _current('anthropic')
    if found is None:
        return None
    return ModelList(
        models=[m for m in found.models if m.startswith('claude-')],
        names={m: n for m, n in found.names.items() if m.startswith('claude-')},
        retired={m: d for m, d in found.retired.items() if m.startswith('claude-')},
        complete=False,
        fetched_at=found.fetched_at,
        source=found.source,
        provider='claude-code',
        provisional=found.provisional,
    )


def retired_ids(provider: str) -> set[str]:
    """Models the last list for the current key says are retired or retiring."""
    found = _current(provider)
    return set(found.retired) if found and not found.provisional else set()


def unavailable(provider: str, model: str) -> bool:
    """True when the last list for the current key rules ``model`` out:
    retired, or missing from a list that holds everything the key can use."""
    found = _current(provider)
    if found is None or found.provisional:
        return False
    if model in found.retired:
        return True
    return found.complete and provider in COMPLETE and model not in found.models


# ── fetching ─────────────────────────────────────────────────────────────


def _is_chat(model_id: str) -> bool:
    low = model_id.lower()
    if not low:
        return False
    if any(part in low for part in NOT_CHAT_PARTS):
        return False
    return not any(word in NOT_CHAT_WORDS for word in re.split(r'[-/_.:]+', low))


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


def _build(rows: list[dict[str, Any]], *, complete: bool, chat_only: bool = True) -> ModelList:
    """rows: {id, name, created, retires} with ``retires`` None (current),
    '' (retiring, date unknown) or an ISO date. ``chat_only``: drop ids that
    name a non-chat model (off for a CLI's own list, which is all chat)."""
    rows = sorted(rows, key=lambda r: _stamp(r.get('created')), reverse=True)
    out = ModelList(complete=complete)
    for row in rows:
        model_id = str(row.get('id') or '').strip()
        if not model_id or (chat_only and not _is_chat(model_id)):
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


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urlparse(url)
    return parts.scheme, (parts.hostname or '').lower(), parts.port


def _get_json(url: str, items: str, *, headers: dict[str, str] | None = None,
              params: dict[str, Any] | None = None) -> dict[str, Any]:
    """GET a model list page. Follows up to 3 redirects on the same origin
    only (the key never goes elsewhere), and checks the page holds a list
    under ``items``."""
    for _ in range(4):
        response = httpx.get(url, headers=headers, params=params, timeout=TIMEOUT, follow_redirects=False)
        if response.is_redirect:
            nxt = urljoin(url, response.headers.get('location', ''))
            if _origin(nxt) != _origin(url):
                raise BadList(f'the model list moved to another address ({urlparse(nxt).hostname})')
            url, params = nxt, (None if '?' in nxt else params)
            continue
        response.raise_for_status()
        data = response.json()
        # Google leaves "models" out of an empty page; the others always send "data".
        if not isinstance(data, dict) or not isinstance(data.get(items, [] if items == 'models' else None), list):
            raise BadList('the answer was not a model list')
        return data
    raise BadList('too many redirects')


def _root(base_url: str, suffix: str) -> str:
    """https://api.openai.com/v1 -> https://api.openai.com/v1/models."""
    return base_url.rstrip('/') + suffix


def _openai(t: Target, *, complete: bool | None = None, headers: dict[str, str] | None = None) -> ModelList:
    data = _get_json(_root(t.base_url, '/models'), 'data',
                     headers={'Authorization': f'Bearer {t.key}', **(headers or {})})
    rows = []
    for m in data.get('data') or []:
        if not isinstance(m, dict):
            continue
        model_id = str(m.get('id') or '')
        if t.provider == 'google':
            # Only Google's ids are resource names; others are opaque.
            model_id = model_id.removeprefix('models/')
        shutdown = m.get('shutdown_date')
        rows.append({'id': model_id, 'created': m.get('created'),
                     # A dated shutdown means it's on its way out: hide it now.
                     'retires': shutdown if shutdown else None})
    return _build(rows, complete=(t.provider == 'openai') if complete is None else complete)


def _anthropic(t: Target) -> ModelList:
    headers = {'x-api-key': t.key, 'anthropic-version': '2023-06-01'}
    if urlparse(t.base_url).hostname != ANTHROPIC_HOST:
        # Somebody's gateway, often OpenAI-shaped: the headers the key test
        # and chats send there (bearer and Anthropic's own).
        return _openai(t, complete=False, headers=headers)
    url = _root(t.base_url, '/models')
    rows: list[dict[str, Any]] = []
    after = None
    for _ in range(20):
        params: dict[str, Any] = {'limit': 1000}
        if after:
            params['after_id'] = after
        page = _get_json(url, 'data', headers=headers, params=params)
        for m in page.get('data') or []:
            if not isinstance(m, dict):
                continue
            lifecycle = str(m.get('lifecycle') or 'active').lower()
            retiring = lifecycle != 'active' or m.get('deprecated_at') or m.get('retires_at')
            # Deprecated still works for now: hidden, but its stop date is
            # retires_at only ('' when Anthropic hasn't set one).
            rows.append({'id': m.get('id'), 'name': m.get('display_name'), 'created': m.get('created_at'),
                         'retires': (m.get('retires_at') or '') if retiring else None})
        if not page.get('has_more') or not page.get('last_id'):
            break
        after = page['last_id']
    return _build(rows, complete=True)


def _google(t: Target) -> ModelList:
    if urlparse(t.base_url).hostname != GOOGLE_HOST:
        # A proxy or other address set in Settings: ask it, the way chats go.
        return _openai(t, complete=False)
    # Google's native list (its OpenAI-style one has no generation methods).
    url = f'https://{GOOGLE_HOST}/v1beta/models'
    rows: list[dict[str, Any]] = []
    token = None
    for _ in range(20):
        params: dict[str, Any] = {'pageSize': 1000}
        if token:
            params['pageToken'] = token
        page = _get_json(url, 'models', headers={'x-goog-api-key': t.key}, params=params)
        for m in page.get('models') or []:
            if not isinstance(m, dict) or 'generateContent' not in (m.get('supportedGenerationMethods') or []):
                continue
            model_id = str(m.get('name') or '').removeprefix('models/')
            # No dates here: Google lists older families first, so later is newer.
            rows.append({'id': model_id, 'name': m.get('displayName'), 'created': len(rows) + 1})
        token = page.get('nextPageToken')
        if not token:
            break
    return _build(rows, complete=True)


def _openrouter(t: Target) -> ModelList:
    data = _get_json(_root(t.base_url, '/models'), 'data',
                     headers={'Authorization': f'Bearer {t.key}'} if t.key else None)
    rows = []
    for m in data.get('data') or []:
        if not isinstance(m, dict):
            continue
        arch = m.get('architecture') or {}
        outputs = arch.get('output_modalities') or ['text']
        model_id = str(m.get('id') or '')
        # Batch-only copies and "~" moving aliases only clutter a picker.
        if 'text' not in outputs or model_id.endswith(':batch') or model_id.startswith('~'):
            continue
        expires = m.get('expiration_date')
        # "OpenAI: GPT-6.3 Astra": the maker stays, as OpenRouter has many.
        rows.append({'id': model_id, 'name': m.get('name'),
                     'created': m.get('created'), 'retires': expires if expires else None})
    return _build(rows, complete=False)


def fetch(t: Target) -> ModelList:
    """Ask the provider (or coding agent CLI) now, at ``t``. Raises on any
    failure (network, 4xx, not a list, CLI missing or signed out)."""
    from cognitrix.providers import harness

    if harness.is_harness(t.provider):
        from cognitrix.providers import cli_models

        return cli_models.fetch(t.provider)
    if t.provider == 'anthropic':
        return _anthropic(t)
    if t.provider == 'google':
        return _google(t)
    if t.provider == 'openrouter':
        return _openrouter(t)
    if t.provider == 'vertex':
        # Vertex's OpenAI-compatible endpoint has no model list, and its
        # token isn't the placeholder key: the picker keeps its own list.
        raise LookupError('Vertex AI lists no models on its OpenAI-compatible endpoint')
    return _openai(t)
