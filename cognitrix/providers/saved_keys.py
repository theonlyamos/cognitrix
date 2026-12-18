"""Provider API keys saved from Settings, Models and keys.

Keys live in ``<data folder>/provider_keys.json``, each value sealed with
``secret_box`` and the file readable by its owner only. A file (not a DB row)
because the key is needed in sync code (``_resolve_runtime_config``) and in
every process: the web server, the Celery worker and the desktop engine all
share the data folder.

Environment variables are not read: keys are set in Settings only.

Agents keep the key they were resolved with, and ``LLMManager`` caches
resolved LLMs. So when a saved key is replaced or removed, the old one is
kept, sealed like the rest, under ``_retired``; ``refresh_key`` swaps a retired key
for the current one just before a request goes out. Keys someone typed into
an agent themselves are never in that list, so they are left alone.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from pathlib import Path

from cognitrix.common.secret_box import seal, unseal_or_empty

logger = logging.getLogger('cognitrix.log')

# Bedrock's short-term API keys are long signed tokens (well over 512 characters).
MAX_KEY_LENGTH = 4096
MAX_RETIRED = 20
RETIRED = '_retired'

_lock = threading.Lock()
_cache: tuple[int, tuple[dict[str, str], dict[str, set[str]]]] | None = None


def keys_file() -> Path:
    from cognitrix.config import settings

    return Path(settings.workdir) / 'provider_keys.json'


def _read_file() -> dict:
    path = keys_file()
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning("Couldn't read saved provider keys at %s: %s", path, exc)
        return {}
    return data if isinstance(data, dict) else {}


def _load() -> tuple[dict[str, str], dict[str, set[str]]]:
    """(saved keys, retired keys), unsealed. Re-read only when the file changes."""
    global _cache
    path = keys_file()
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        mtime = -1
    with _lock:
        if _cache is not None and _cache[0] == mtime:
            return _cache[1]
        data = _read_file()
        keys = {str(p): unseal_or_empty(v) for p, v in data.items() if isinstance(v, str)}
        keys = {p: v for p, v in keys.items() if v}
        retired_raw = data.get(RETIRED) if isinstance(data.get(RETIRED), dict) else {}
        retired = {
            str(p): {k for k in (unseal_or_empty(v) for v in hs if isinstance(v, str)) if k}
            for p, hs in retired_raw.items() if isinstance(hs, list)
        }
        _cache = (mtime, (keys, retired))
        return keys, retired


def get_saved_key(provider: str) -> str:
    name = provider.strip().lower()
    return _load()[0].get(name, '') or _sandbox_cli_key(name) or _test_env_key(name)


# The engine hands the app's CLI in a sandbox computer its model keys as
# variables (proxy placeholders, see sandbox_work.cognitrix_cli_env) and sets
# this marker; that CLI has no key store of its own. Nothing else reads keys
# from the environment.
SANDBOX_CLI_MARKER = 'COGNITRIX_SANDBOX_CLI'
_SANDBOX_CLI_VARS = {'anthropic': ('ANTHROPIC_API_KEY',), 'openai': ('OPENAI_API_KEY',),
                     'google': ('GOOGLE_API_KEY', 'GEMINI_API_KEY')}


def _sandbox_cli_key(name: str) -> str:
    if os.environ.get(SANDBOX_CLI_MARKER) != '1':
        return ''
    return next((os.environ[v] for v in _SANDBOX_CLI_VARS.get(name, ()) if os.environ.get(v)), '')


_OLD_ENV_NAMES = {'cohere': 'CO_API_KEY', 'huggingface': 'HUGGINGFACE_ACCESS_TOKEN',
                  'clarifai': 'CLARIFAI_ACCESS_TOKEN'}


def _test_env_key(name: str) -> str:
    """Tests only (see app_settings._env_fallback): a key a test set with
    monkeypatch.setenv. The app never reads keys from the environment."""
    from cognitrix import app_settings

    if not app_settings._env_fallback:
        return ''
    if name.startswith('oauth_'):
        _, provider, part = name.split('_', 2)
        return os.environ.get(f'{provider.upper()}_{part.upper()}', '')
    return os.environ.get(_OLD_ENV_NAMES.get(name, f'{name.upper()}_API_KEY'), '')


def saved_providers() -> dict[str, str]:
    return dict(_load()[0])


def refresh_key(provider: str, api_key: str) -> str:
    """The key to send now: the engine's current key if ``api_key`` is a
    saved key that has since been replaced or removed ('' if nothing replaced
    it), else ``api_key`` unchanged."""
    provider = (provider or '').strip().lower()
    if not api_key:
        return api_key
    retired = _load()[1].get(provider)
    if not retired or api_key not in retired:
        return api_key
    # Removed with nothing in its place: stop sending it.
    return env_key(provider) or get_saved_key(provider)


def set_saved_key(provider: str, key: str) -> None:
    """Save ``key`` for ``provider``; an empty key removes it."""
    provider = provider.strip().lower()
    key = key.strip()
    if provider == 'vertex' and key:
        # A service-account key file (JSON), checked and saved compact.
        from cognitrix.providers import vertex

        key = vertex.normalize_credential(key)
    elif len(key) > MAX_KEY_LENGTH or any(c.isspace() for c in key):
        raise ValueError('That API key looks wrong.')
    with _lock:
        raw = _read_file()
        old = unseal_or_empty(raw[provider]) if isinstance(raw.get(provider), str) else ''
        if key:
            raw[provider] = seal(key)
        else:
            raw.pop(provider, None)
        retired = raw.get(RETIRED) if isinstance(raw.get(RETIRED), dict) else {}
        old_keys = [k for k in (unseal_or_empty(v) for v in retired.get(provider, []) if isinstance(v, str)) if k]
        if old and old != key and old not in old_keys:
            old_keys.append(old)
        # A key saved again is current, not retired.
        old_keys = [k for k in old_keys if k != key][-MAX_RETIRED:]
        if old_keys:
            retired[provider] = [seal(k) for k in old_keys]
        else:
            retired.pop(provider, None)
        if retired:
            raw[RETIRED] = retired
        else:
            raw.pop(RETIRED, None)
        _write(raw)
    try:
        from cognitrix.providers import backup

        backup.clear(provider)
    except Exception:
        pass


def _write(raw: dict) -> None:
    """Write the whole file (call with ``_lock`` held)."""
    global _cache
    path = keys_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.provider_keys.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump(raw, fh, indent=2)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _cache = None


# Providers whose key stays on this device: it isn't shared with the person's
# other devices, and theirs doesn't replace it (devices/provider_keys.py).
DEVICE_ONLY = '_device_only'
# provider -> what the key was when this device last agreed with the others.
SHARED = '_shared'


def device_only_providers() -> set[str]:
    raw = _read_file().get(DEVICE_ONLY)
    return {str(p) for p in raw if isinstance(p, str)} if isinstance(raw, list) else set()


def set_device_only(provider: str, on: bool) -> None:
    provider = provider.strip().lower()
    with _lock:
        raw = _read_file()
        names = {str(p) for p in raw.get(DEVICE_ONLY) or [] if isinstance(p, str)}
        names = names | {provider} if on else names - {provider}
        if names:
            raw[DEVICE_ONLY] = sorted(names)
        else:
            raw.pop(DEVICE_ONLY, None)
        _write(raw)


def unreadable_providers() -> set[str]:
    """Providers with a key saved here that this install can't open (the
    data folder came back without its secrets key, say): not the same as
    no key (devices/provider_keys.py never shares that as a removal)."""
    from cognitrix.common.secret_box import SecretBoxError, unseal

    out = set()
    for name, value in _read_file().items():
        if isinstance(value, str) and value and not name.startswith('_'):
            try:
                unseal(value)
            except SecretBoxError:
                out.add(str(name))
    return out


# provider -> the key as it was at a fresh join: it waits for the group's.
HELD = '_held'


def held_marks() -> dict[str, str]:
    raw = _read_file().get(HELD)
    return {str(k): str(v) for k, v in raw.items() if isinstance(v, str)} if isinstance(raw, dict) else {}


def set_held(provider: str, mark: str | None) -> None:
    _set_mark(HELD, provider, mark)


def reset_group_marks(held: dict[str, str] | None = None) -> None:
    """Forget what this device last agreed with a group about; ``held``:
    keys that wait for the group's (a fresh join)."""
    with _lock:
        raw = _read_file()
        raw.pop(SHARED, None)
        raw.pop(HELD, None)
        if held:
            raw[HELD] = dict(held)
        _write(raw)


def shared_marks() -> dict[str, str]:
    raw = _read_file().get(SHARED)
    return {str(k): str(v) for k, v in raw.items() if isinstance(v, str)} if isinstance(raw, dict) else {}


def set_shared_mark(provider: str, mark: str | None) -> None:
    _set_mark(SHARED, provider, mark)


def _set_mark(section: str, provider: str, mark: str | None) -> None:
    provider = provider.strip().lower()
    with _lock:
        raw = _read_file()
        marks = raw.get(section) if isinstance(raw.get(section), dict) else {}
        if mark:
            marks[provider] = mark
        else:
            marks.pop(provider, None)
        if marks:
            raw[section] = marks
        else:
            raw.pop(section, None)
        _write(raw)


def env_key(provider: str) -> str:
    """Kept for callers written when keys could come from the environment.
    Keys are only ever set in Settings now, so this is always ''."""
    return ''
