"""Generic local and ACP Registry harness provider support.

Modeled on t3code's ``@t3tools/provider-acp-registry``, this module lets users
discover Agent Client Protocol (ACP) agents from the official ACP Registry or
register any local ACP-speaking CLI binary under provider keys ``acp:<id>``.

Custom harness definitions are stored in ``app_settings.json`` under
``SETTINGS_KEY`` with every environment-variable value sealed via
``cognitrix.common.secret_box``. Public API summaries expose only ``env_keys``
and never secret values.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import platform
import posixpath
import re
import shlex
import shutil
import tempfile
import threading
import time
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import urlsplit

from cognitrix import app_settings
from cognitrix.common.secret_box import seal, unseal_or_empty

logger = logging.getLogger('cognitrix.log')

ACP_PREFIX = 'acp:'
REGISTRY_URL = 'https://cdn.agentclientprotocol.com/registry/v1/latest/registry.json'
REGISTRY_CACHE_TTL = 3600
"""Keep successful registry fetches cached for 1 hour."""
REGISTRY_FAILED_TTL = 60
"""Retry failed registry fetches after 60 seconds."""
MAX_REGISTRY_AGENTS = 512
SETTINGS_KEY = 'custom_acp_harnesses'

MAX_CUSTOM_HARNESSES = 128
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_COMMAND_LEN = 512
MAX_LABEL_LEN = 120
MAX_ARGS_COUNT = 64
MAX_ARG_LEN = 1024
MAX_ENV_COUNT = 64
MAX_ENV_NAME_LEN = 128
MAX_ENV_VALUE_LEN = 8192
MAX_MODELS_COUNT = 128
MAX_MODEL_LEN = 200
MAX_REGISTRY_ID_LEN = 128
MAX_AUTH_METHOD_LEN = 64

_SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,63}$')
_REGISTRY_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
_ENV_NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
_DRIVE_LETTER_RE = re.compile(r'^[A-Za-z]:')
# Shell operators, expansion, quoting, redirection, globbing, and line breaks.
_SHELL_META_RE = re.compile(r'[;&|`$()<>\{\}\*\?\[\]!\'"\r\n\t\x00]')


# --- Validation & ID helpers ------------------------------------------------------

def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def is_custom_acp_provider(provider: str | None) -> bool:
    """True when ``provider`` is a valid ``acp:<slug>`` provider key."""
    return bool(custom_acp_id(provider))


def custom_acp_id(provider: str | None) -> str:
    """Strip the ``acp:`` prefix and return the validated slug, else ``''``."""
    if not isinstance(provider, str):
        return ''
    text = provider.strip().lower()
    if not text.startswith(ACP_PREFIX):
        return ''
    slug = text[len(ACP_PREFIX):]
    return slug if _SLUG_RE.fullmatch(slug) else ''


def _normalize_harness_id(provider_or_id: str | None) -> str:
    """Normalize either ``acp:<id>`` or bare ``<id>`` to a valid slug, else ``''``."""
    if not isinstance(provider_or_id, str):
        return ''
    text = provider_or_id.strip().lower()
    if text.startswith(ACP_PREFIX):
        text = text[len(ACP_PREFIX):]
    return text if _SLUG_RE.fullmatch(text) else ''


def validate_command(command: Any) -> str:
    """Validate an executable name or path (rejects shell metacharacters,
    control characters, NUL bytes, empty values, and leading dashes)."""
    if not isinstance(command, str):
        raise ValueError('command must be a string.')
    if '\x00' in command:
        raise ValueError('command must not contain NUL bytes.')
    cleaned = command.strip()
    if not cleaned:
        raise ValueError('command must not be empty.')
    if len(cleaned) > MAX_COMMAND_LEN:
        raise ValueError(f'command must be at most {MAX_COMMAND_LEN} characters.')
    if cleaned.startswith('-'):
        raise ValueError('command must not start with "-".')
    if _has_control_chars(cleaned) or _SHELL_META_RE.search(cleaned):
        raise ValueError('command contains disallowed shell metacharacters or control characters.')
    return cleaned


def validate_env(env: Any) -> dict[str, str]:
    """Validate custom environment variable names and values."""
    if not isinstance(env, dict):
        raise ValueError('env must be a mapping of variable names to string values.')
    if len(env) > MAX_ENV_COUNT:
        raise ValueError(f'env may contain at most {MAX_ENV_COUNT} entries.')
    out: dict[str, str] = {}
    for raw_key, raw_val in env.items():
        if not isinstance(raw_key, str) or not raw_key:
            raise ValueError('Environment variable names must be non-empty strings.')
        if '\x00' in raw_key or len(raw_key) > MAX_ENV_NAME_LEN or not _ENV_NAME_RE.fullmatch(raw_key):
            raise ValueError(f'Invalid environment variable name: {raw_key!r}.')
        if not isinstance(raw_val, str):
            raise ValueError(f'Environment variable {raw_key!r} value must be a string.')
        if '\x00' in raw_val:
            raise ValueError(f'Environment variable {raw_key!r} value must not contain NUL bytes.')
        if len(raw_val) > MAX_ENV_VALUE_LEN:
            raise ValueError(f'Environment variable {raw_key!r} value is too long.')
        out[raw_key] = raw_val
    return out


def _validate_args(args: Any) -> tuple[str, ...]:
    if args is None:
        return ()
    if not isinstance(args, (list, tuple)):
        raise ValueError('args must be a list of strings.')
    if len(args) > MAX_ARGS_COUNT:
        raise ValueError(f'args may contain at most {MAX_ARGS_COUNT} entries.')
    cleaned: list[str] = []
    for item in args:
        if not isinstance(item, str):
            raise ValueError('Each entry in args must be a string.')
        if '\x00' in item or '\r' in item or '\n' in item:
            raise ValueError('args entries must not contain NUL bytes or newlines.')
        if len(item) > MAX_ARG_LEN:
            raise ValueError(f'Each arg must be at most {MAX_ARG_LEN} characters.')
        cleaned.append(item)
    return tuple(cleaned)


def _validate_models(models: Any) -> tuple[str, ...]:
    if models is None:
        return ()
    if not isinstance(models, (list, tuple)):
        raise ValueError('models must be a list of strings.')
    if len(models) > MAX_MODELS_COUNT:
        raise ValueError(f'models may contain at most {MAX_MODELS_COUNT} entries.')
    out: list[str] = []
    seen: set[str] = set()
    for item in models:
        if not isinstance(item, str):
            raise ValueError('Each entry in models must be a string.')
        if '\x00' in item or _has_control_chars(item):
            raise ValueError('Model names must not contain control characters or NUL bytes.')
        name = item.strip()
        if not name:
            continue
        if len(name) > MAX_MODEL_LEN:
            raise ValueError(f'Model name must be at most {MAX_MODEL_LEN} characters.')
        if name not in seen:
            seen.add(name)
            out.append(name)
    return tuple(out)


def _validate_text(value: Any, field_name: str, max_len: int) -> str:
    if value is None:
        return ''
    if not isinstance(value, str):
        raise ValueError(f'{field_name} must be a string.')
    if '\x00' in value or _has_control_chars(value):
        raise ValueError(f'{field_name} must not contain control characters or NUL bytes.')
    cleaned = value.strip()
    if len(cleaned) > max_len:
        raise ValueError(f'{field_name} must be at most {max_len} characters.')
    return cleaned


# --- Security verification helpers ------------------------------------------------

def verify_sha256(payload: bytes, expected_hex: str) -> bool:
    """Constant-time SHA-256 verification for downloaded registry payloads."""
    if not isinstance(payload, (bytes, bytearray, memoryview)) or not isinstance(expected_hex, str):
        return False
    expected = expected_hex.strip().lower()
    if not _SHA256_RE.fullmatch(expected):
        return False
    digest = hashlib.sha256(payload).hexdigest()
    return hmac.compare_digest(digest, expected)


def _validate_single_archive_path(name: Any, *, kind: str = 'Archive member') -> str:
    if not isinstance(name, str):
        raise ValueError(f'{kind} name must be a string.')
    if '\x00' in name or _has_control_chars(name):
        raise ValueError(f'{kind} name contains NUL or control characters: {name!r}')
    if not name.strip():
        raise ValueError(f'{kind} name must not be empty.')
    if name.startswith('/') or name.startswith('\\'):
        raise ValueError(f'{kind} path must be relative: {name!r}')
    if _DRIVE_LETTER_RE.match(name) or PureWindowsPath(name).drive or PureWindowsPath(name).is_absolute():
        raise ValueError(f'{kind} path must not contain a drive letter or absolute root: {name!r}')
    if PurePosixPath(name).is_absolute():
        raise ValueError(f'{kind} path must be relative: {name!r}')
    if name == '~' or name.startswith('~/') or name.startswith('~\\'):
        raise ValueError(f'{kind} path must not start with "~": {name!r}')

    normalized = name.replace('\\', '/')
    parts = normalized.split('/')
    for part in parts:
        if part == '..':
            raise ValueError(f'{kind} path escapes extraction root via "..": {name!r}')
        if ':' in part:
            raise ValueError(f'{kind} path contains disallowed colon segment: {name!r}')
    collapsed = posixpath.normpath(normalized)
    if collapsed.startswith('/') or collapsed == '..' or collapsed.startswith('../'):
        raise ValueError(f'{kind} path escapes extraction root: {name!r}')
    return collapsed


def validate_archive_members(
    names: list[str],
    *,
    linknames: dict[str, str] | None = None,
) -> None:
    """Validate archive member names (and optional symlink/hardlink targets)
    against path traversal, absolute paths, drive letters, and symlink escapes.

    Raises ``ValueError`` if any entry is unsafe.
    """
    if not isinstance(names, (list, tuple)):
        raise ValueError('Archive member names must be a list of strings.')
    for name in names:
        _validate_single_archive_path(name, kind='Archive member')
        if ' -> ' in name:
            # Guard callers passing formatted "member -> target" strings too.
            left, right = name.split(' -> ', 1)
            _validate_single_archive_path(left.strip(), kind='Archive member')
            _validate_link_target(left.strip(), right.strip())
    if linknames:
        for member, target in linknames.items():
            _validate_single_archive_path(member, kind='Archive link member')
            _validate_link_target(member, target)


def _validate_link_target(member: str, target: Any) -> None:
    if not isinstance(target, str) or not target.strip():
        raise ValueError(f'Symlink target for {member!r} must be a non-empty string.')
    if '\x00' in target or _has_control_chars(target):
        raise ValueError(f'Symlink target for {member!r} contains control characters.')
    if target.startswith('/') or target.startswith('\\'):
        raise ValueError(f'Symlink target for {member!r} must not be absolute: {target!r}')
    if _DRIVE_LETTER_RE.match(target) or PureWindowsPath(target).drive or PureWindowsPath(target).is_absolute():
        raise ValueError(f'Symlink target for {member!r} must not contain a drive letter: {target!r}')
    member_dir = posixpath.dirname(member.replace('\\', '/'))
    joined = posixpath.normpath(posixpath.join(member_dir, target.replace('\\', '/')))
    if joined.startswith('/') or joined == '..' or joined.startswith('../'):
        raise ValueError(f'Symlink target for {member!r} escapes archive root: {target!r}')


# --- Data models ------------------------------------------------------------------

@dataclass(frozen=True)
class CustomAcpHarness:
    id: str
    label: str
    command: str
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    models: tuple[str, ...] = ()
    enabled: bool = True
    registry_id: str = ''
    auth_method: str = ''

    @property
    def provider_key(self) -> str:
        return f'{ACP_PREFIX}{self.id}'


@dataclass(frozen=True)
class RegistryAgent:
    id: str
    name: str
    description: str = ''
    version: str = ''
    homepage: str = ''
    distribution: dict[str, Any] = field(default_factory=dict)
    command: str = ''
    args: tuple[str, ...] = ()
    sha256: str | None = None
    installed: bool = False


# --- Bundled offline fallback catalog ---------------------------------------------

BUNDLED_REGISTRY_AGENTS: tuple[dict[str, Any], ...] = (
    {
        'id': 'kiro',
        'name': 'Kiro',
        'description': 'AWS Kiro CLI agent over ACP.',
        'version': '',
        'homepage': 'https://kiro.dev',
        'distribution': {'binary': {'cmd': 'kiro-cli', 'args': ['acp']}},
        'command': 'kiro-cli',
        'args': ['acp'],
        'sha256': None,
    },
    {
        'id': 'fx',
        'name': 'fx',
        'description': 'Local ACP coding agent CLI.',
        'version': '',
        'homepage': 'https://agentclientprotocol.com',
        'distribution': {'binary': {'cmd': 'fx', 'args': ['acp']}},
        'command': 'fx',
        'args': ['acp'],
        'sha256': None,
    },
    {
        'id': 'mistral-vibe',
        'name': 'Mistral Vibe',
        'description': 'Mistral Vibe CLI coding agent over ACP.',
        'version': '',
        'homepage': 'https://github.com/mistralai/mistral-vibe',
        'distribution': {'uvx': {'package': 'mistral-vibe', 'args': ['acp']}},
        'command': 'vibe-acp',
        'args': [],
        'sha256': None,
    },
    {
        'id': 'devin',
        'name': 'Devin',
        'description': 'Cognition Devin CLI agent over ACP.',
        'version': '',
        'homepage': 'https://devin.ai',
        'distribution': {'binary': {'cmd': 'devin', 'args': ['acp']}},
        'command': 'devin',
        'args': ['acp'],
        'sha256': None,
    },
    {
        'id': 'claude-acp',
        'name': 'Claude ACP',
        'description': 'ACP adapter for Claude Code.',
        'version': '',
        'homepage': 'https://github.com/zed-industries/claude-code-acp',
        'distribution': {'npx': {'package': '@zed-industries/claude-code-acp'}},
        'command': 'npx',
        'args': ['-y', '@zed-industries/claude-code-acp'],
        'sha256': None,
    },
    {
        'id': 'opencode-acp',
        'name': 'OpenCode ACP',
        'description': 'OpenCode CLI running in ACP mode.',
        'version': '',
        'homepage': 'https://opencode.ai',
        'distribution': {'binary': {'cmd': 'opencode', 'args': ['acp']}},
        'command': 'opencode',
        'args': ['acp'],
        'sha256': None,
    },
)


# --- Binary resolution ------------------------------------------------------------

def _which(name: str) -> str | None:
    from cognitrix.common.shell import child_env

    return shutil.which(name, path=child_env().get('PATH'))


def resolve_program_command(command: str) -> str | None:
    """Resolve a validated command name or executable path on this machine."""
    try:
        cleaned = validate_command(command)
    except ValueError:
        return None
    has_sep = '/' in cleaned or '\\' in cleaned or os.sep in cleaned
    if has_sep or cleaned.startswith('~'):
        candidate = Path(cleaned).expanduser()
        if candidate.is_file() and (os.name == 'nt' or os.access(candidate, os.X_OK)):
            return str(candidate if candidate.is_absolute() else candidate.resolve())
        return None
    return _which(cleaned)


def _is_plain_binary_installed(command: str) -> bool:
    """True when ``command`` names a plain binary (no arguments/spaces) found on PATH."""
    if not isinstance(command, str):
        return False
    cleaned = command.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return False
    return bool(resolve_program_command(cleaned))


# --- Registry fetcher & cache -----------------------------------------------------

_registry_lock = threading.Lock()
# (cached_at, expires_at, source, list[RegistryAgent])
_registry_cache: tuple[float, float, str, list[RegistryAgent]] | None = None


def registry_cache_file() -> Path:
    from cognitrix.config import settings

    return Path(settings.workdir) / 'acp_registry_cache.json'


def reset_registry_cache() -> None:
    """Clear the in-memory ACP registry cache (primarily for tests)."""
    global _registry_cache
    with _registry_lock:
        _registry_cache = None


def _platform_keys() -> tuple[str, ...]:
    system = platform.system().lower()
    machine = platform.machine().lower()
    is_arm = machine in ('arm64', 'aarch64')
    if system == 'darwin':
        arches = ('aarch64', 'arm64') if is_arm else ('x86_64', 'amd64', 'x64')
        return tuple(f'{os_name}-{arch}' for os_name in ('darwin', 'macos') for arch in arches)
    if system == 'windows':
        arches = ('aarch64', 'arm64') if is_arm else ('x86_64', 'amd64', 'x64')
        return tuple(f'{os_name}-{arch}' for os_name in ('windows', 'win32') for arch in arches)
    arches = ('aarch64', 'arm64') if is_arm else ('x86_64', 'amd64', 'x64')
    return tuple(f'linux-{arch}' for arch in arches) + tuple(f'linux_{arch}' for arch in arches)


def _cmd_basename(raw_cmd: str) -> str:
    stripped = raw_cmd.strip()
    base = stripped.replace('\\', '/').rsplit('/', 1)[-1]
    return base or stripped


def _extract_args_list(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    out: list[str] = []
    for item in value:
        if len(out) >= MAX_ARGS_COUNT:
            break
        if isinstance(item, str):
            cleaned = item.strip()
            if (
                cleaned
                and len(cleaned) <= MAX_ARG_LEN
                and '\x00' not in cleaned
                and '\r' not in cleaned
                and '\n' not in cleaned
            ):
                out.append(cleaned)
    return tuple(out)


def _extract_from_distribution(distribution: dict[str, Any]) -> tuple[str, tuple[str, ...], str | None]:
    binary = distribution.get('binary')
    if isinstance(binary, dict):
        # Direct shape: {"cmd": "kiro-cli", "args": ["acp"], "sha256": ...}
        if isinstance(binary.get('cmd'), str) and binary['cmd'].strip():
            cmd = _cmd_basename(binary['cmd'])
            args = _extract_args_list(binary.get('args'))
            b_sha = binary.get('sha256')
            sha = b_sha.strip().lower() if isinstance(b_sha, str) and b_sha.strip() else None
            return cmd, args, sha
        # Platform-keyed map: {"linux-x86_64": {"cmd": "./agent", "args": ["acp"], "sha256": ...}}
        for key in _platform_keys():
            plat = binary.get(key)
            if isinstance(plat, dict) and isinstance(plat.get('cmd'), str) and plat['cmd'].strip():
                cmd = _cmd_basename(plat['cmd'])
                args = _extract_args_list(plat.get('args'))
                p_sha = plat.get('sha256')
                sha = p_sha.strip().lower() if isinstance(p_sha, str) and p_sha.strip() else None
                return cmd, args, sha
        for plat in binary.values():
            if isinstance(plat, dict) and isinstance(plat.get('cmd'), str) and plat['cmd'].strip():
                cmd = _cmd_basename(plat['cmd'])
                args = _extract_args_list(plat.get('args'))
                return cmd, args, None

    npx = distribution.get('npx')
    if isinstance(npx, dict) and isinstance(npx.get('package'), str) and npx['package'].strip():
        args = ('-y', npx['package'].strip(), *_extract_args_list(npx.get('args')))
        return 'npx', args[:MAX_ARGS_COUNT], None

    uvx = distribution.get('uvx')
    if isinstance(uvx, dict) and isinstance(uvx.get('package'), str) and uvx['package'].strip():
        args = (uvx['package'].strip(), *_extract_args_list(uvx.get('args')))
        return 'uvx', args[:MAX_ARGS_COUNT], None

    return '', (), None


def _split_runner_command(explicit_cmd: str) -> tuple[str, tuple[str, ...]] | None:
    """Split legacy space-joined package-runner commands (``npx ...`` / ``uvx ...``)."""
    lower = explicit_cmd.lower()
    if not (lower.startswith('npx ') or lower.startswith('uvx ')):
        return None
    try:
        tokens = shlex.split(explicit_cmd)
    except ValueError:
        return None
    if len(tokens) < 2:
        return None
    return tokens[0], _extract_args_list(tokens[1:])


def _extract_command_args_and_sha(
    raw: dict[str, Any],
    distribution: dict[str, Any],
) -> tuple[str, tuple[str, ...], str | None]:
    explicit_cmd = str(raw.get('command') or '').strip()
    has_explicit_args = 'args' in raw and isinstance(raw.get('args'), (list, tuple))
    explicit_args = _extract_args_list(raw.get('args')) if has_explicit_args else ()
    explicit_sha = raw.get('sha256')
    sha256 = str(explicit_sha).strip().lower() if isinstance(explicit_sha, str) and explicit_sha.strip() else None

    dist_cmd, dist_args, dist_sha = _extract_from_distribution(distribution)
    if not sha256 and dist_sha:
        sha256 = dist_sha

    if explicit_cmd:
        # Normalize legacy cached/bundled space-joined runner commands back into executable + args.
        if dist_cmd and dist_args and explicit_cmd == ' '.join((dist_cmd, *dist_args)):
            return dist_cmd, dist_args, sha256
        split_runner = _split_runner_command(explicit_cmd)
        if split_runner is not None and not has_explicit_args:
            return split_runner[0], split_runner[1], sha256
        # When explicit command matches distribution binary and no explicit args were given,
        # preserve the distribution's executable arguments (e.g. ["acp"]).
        if not has_explicit_args and dist_cmd and explicit_cmd == dist_cmd and dist_args:
            return explicit_cmd, dist_args, sha256
        return explicit_cmd, explicit_args, sha256

    return dist_cmd, (explicit_args if has_explicit_args else dist_args), sha256


def _parse_registry_entry(raw: Any, *, fallback_id: str = '') -> RegistryAgent | None:
    if not isinstance(raw, dict):
        return None
    raw_id = str(raw.get('id') or fallback_id or '').strip()
    if not raw_id or len(raw_id) > MAX_REGISTRY_ID_LEN or _has_control_chars(raw_id):
        return None
    name = str(raw.get('name') or raw_id).strip()
    description = str(raw.get('description') or '').strip()
    version = str(raw.get('version') or '').strip()
    homepage = str(raw.get('homepage') or raw.get('repository') or '').strip()
    distribution = raw.get('distribution') if isinstance(raw.get('distribution'), dict) else {}
    command, args, sha256 = _extract_command_args_and_sha(raw, distribution)
    return RegistryAgent(
        id=raw_id,
        name=name,
        description=description,
        version=version,
        homepage=homepage,
        distribution=dict(distribution),
        command=command,
        args=args,
        sha256=sha256,
        installed=_is_plain_binary_installed(command),
    )


def _parse_registry_payload(payload: Any) -> list[RegistryAgent]:
    entries: list[tuple[str, Any]] = []
    if isinstance(payload, dict):
        raw_agents = payload.get('agents')
        if isinstance(raw_agents, list):
            entries = [('', item) for item in raw_agents]
        elif isinstance(raw_agents, dict):
            entries = [(str(k), v) for k, v in raw_agents.items()]
    elif isinstance(payload, list):
        entries = [('', item) for item in payload]

    agents: list[RegistryAgent] = []
    seen: set[str] = set()
    for fallback_id, item in entries:
        if len(agents) >= MAX_REGISTRY_AGENTS:
            break
        agent = _parse_registry_entry(item, fallback_id=fallback_id)
        if agent is None or agent.id in seen:
            continue
        seen.add(agent.id)
        agents.append(agent)
    return agents


def _refresh_installed(agents: list[RegistryAgent]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for agent in agents:
        row = asdict(agent)
        row['args'] = list(agent.args)
        row['installed'] = _is_plain_binary_installed(agent.command)
        out.append(row)
    return out


def _read_disk_cache() -> tuple[float, list[RegistryAgent]] | None:
    path = registry_cache_file()
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("Couldn't read ACP registry cache at %s: %s", path, exc)
        return None
    if not isinstance(data, dict):
        return None
    cached_at = data.get('cached_at')
    if not isinstance(cached_at, (int, float)):
        return None
    agents = _parse_registry_payload(data)
    if not agents:
        return None
    return float(cached_at), agents


def _write_disk_cache(cached_at: float, agents: list[RegistryAgent]) -> None:
    path = registry_cache_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            'cached_at': cached_at,
            'agents': [asdict(a) for a in agents],
        }
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.acp_registry.', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                json.dump(payload, fh, indent=2)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError as exc:
        logger.warning("Couldn't write ACP registry cache at %s: %s", path, exc)


def _fetch_registry_bytes(url: str, timeout: float) -> bytes:
    parsed = urlsplit(url)
    if parsed.scheme not in ('https', 'http'):
        raise ValueError(f'Unsupported registry URL scheme: {parsed.scheme!r}')
    request = urllib.request.Request(
        url,
        headers={'User-Agent': 'cognitrix', 'Accept': 'application/json'},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - validated http(s) URL
        data = response.read(MAX_RESPONSE_BYTES + 1)
        if len(data) > MAX_RESPONSE_BYTES:
            raise ValueError('ACP registry response exceeded maximum size.')
        return data


def _bundled_agents() -> list[RegistryAgent]:
    return _parse_registry_payload(list(BUNDLED_REGISTRY_AGENTS))


def fetch_registry(*, fresh: bool = False, timeout: float = 15.0) -> dict[str, Any]:
    """Fetch the official ACP Registry catalog with memory + disk caching and
    clean offline fallback to the disk cache or bundled curated list.

    Returns ``{'agents': [...], 'cached_at': float, 'source': 'remote'|'cache'|'bundled'}``.
    """
    global _registry_cache
    now = time.time()

    if not fresh:
        with _registry_lock:
            hit = _registry_cache
        if hit is not None and hit[1] > now:
            return {
                'agents': _refresh_installed(hit[3]),
                'cached_at': hit[0],
                'source': hit[2],
            }
        disk = _read_disk_cache()
        if disk is not None and (now - disk[0]) < REGISTRY_CACHE_TTL:
            with _registry_lock:
                _registry_cache = (disk[0], disk[0] + REGISTRY_CACHE_TTL, 'cache', disk[1])
            return {
                'agents': _refresh_installed(disk[1]),
                'cached_at': disk[0],
                'source': 'cache',
            }

    try:
        raw_bytes = _fetch_registry_bytes(REGISTRY_URL, timeout=timeout)
        parsed = json.loads(raw_bytes.decode('utf-8'))
        agents = _parse_registry_payload(parsed)
        if not agents:
            raise ValueError('ACP registry contained no valid agents.')
        _write_disk_cache(now, agents)
        with _registry_lock:
            _registry_cache = (now, now + REGISTRY_CACHE_TTL, 'cache', agents)
        return {
            'agents': _refresh_installed(agents),
            'cached_at': now,
            'source': 'remote',
        }
    except Exception as exc:  # noqa: BLE001 - network/parse failures fall back cleanly
        logger.warning('Could not fetch ACP registry from %s: %s', REGISTRY_URL, exc)

    disk = _read_disk_cache()
    if disk is not None:
        with _registry_lock:
            _registry_cache = (disk[0], now + REGISTRY_FAILED_TTL, 'cache', disk[1])
        return {
            'agents': _refresh_installed(disk[1]),
            'cached_at': disk[0],
            'source': 'cache',
        }

    bundled = _bundled_agents()
    with _registry_lock:
        _registry_cache = (now, now + REGISTRY_FAILED_TTL, 'bundled', bundled)
    return {
        'agents': _refresh_installed(bundled),
        'cached_at': now,
        'source': 'bundled',
    }


# --- Custom ACP harness CRUD over app_settings ------------------------------------

def _serialize_harness(spec: CustomAcpHarness) -> dict[str, Any]:
    return {
        'id': spec.id,
        'label': spec.label,
        'command': spec.command,
        'args': list(spec.args),
        'env': {k: seal(v) for k, v in spec.env.items()},
        'models': list(spec.models),
        'enabled': bool(spec.enabled),
        'registry_id': spec.registry_id,
        'auth_method': spec.auth_method,
    }


def _deserialize_harness(raw: Any) -> CustomAcpHarness | None:
    if not isinstance(raw, dict):
        return None
    try:
        harness_id = _normalize_harness_id(raw.get('id'))
        if not harness_id:
            return None
        command = validate_command(raw.get('command'))
        label = _validate_text(raw.get('label'), 'label', MAX_LABEL_LEN) or harness_id
        args = _validate_args(raw.get('args'))
        models = _validate_models(raw.get('models'))
        enabled = bool(raw.get('enabled', True))
        registry_id = _validate_text(raw.get('registry_id'), 'registry_id', MAX_REGISTRY_ID_LEN)
        if registry_id and not _REGISTRY_ID_RE.fullmatch(registry_id):
            registry_id = ''
        auth_method = _validate_text(raw.get('auth_method'), 'auth_method', MAX_AUTH_METHOD_LEN)

        raw_env = raw.get('env')
        unsealed_env: dict[str, str] = {}
        if isinstance(raw_env, dict):
            for k, v in raw_env.items():
                if isinstance(k, str) and _ENV_NAME_RE.fullmatch(k) and isinstance(v, str):
                    plain = unseal_or_empty(v) if v else ''
                    if '\x00' not in plain:
                        unsealed_env[k] = plain
        return CustomAcpHarness(
            id=harness_id,
            label=label,
            command=command,
            args=args,
            env=unsealed_env,
            models=models,
            enabled=enabled,
            registry_id=registry_id,
            auth_method=auth_method,
        )
    except ValueError as exc:
        logger.warning('Skipping malformed custom ACP harness entry: %s', exc)
        return None


def _read_custom_entries_unlocked() -> list[CustomAcpHarness]:
    raw = app_settings._read_file()
    stored = raw.get(SETTINGS_KEY)
    if not isinstance(stored, list):
        return []
    out: list[CustomAcpHarness] = []
    seen: set[str] = set()
    for item in stored:
        parsed = _deserialize_harness(item)
        if parsed is None or parsed.id in seen:
            continue
        seen.add(parsed.id)
        out.append(parsed)
    return out


def list_custom_harnesses() -> list[CustomAcpHarness]:
    """Return all saved custom ACP harnesses."""
    with app_settings._lock:
        return _read_custom_entries_unlocked()


def get_custom_harness(provider_or_id: str) -> CustomAcpHarness | None:
    """Look up a saved custom ACP harness by ``acp:<id>`` or bare ``<id>``."""
    target = _normalize_harness_id(provider_or_id)
    if not target:
        return None
    for spec in list_custom_harnesses():
        if spec.id == target:
            return spec
    return None


def save_custom_harness(data: dict[str, Any]) -> CustomAcpHarness:
    """Validate and upsert a custom ACP harness into ``app_settings``.

    Environment variable values are encrypted with ``secret_box.seal`` on disk.
    When updating an existing harness and ``env`` is omitted or ``None``, the
    existing encrypted environment variables are preserved.
    """
    if not isinstance(data, dict):
        raise ValueError('Custom ACP harness payload must be a JSON object.')

    raw_id = data.get('id')
    if not isinstance(raw_id, str) or '\x00' in raw_id or _has_control_chars(raw_id):
        raise ValueError('id must be a valid slug string.')
    cleaned_id = raw_id.strip().lower()
    if not _SLUG_RE.fullmatch(cleaned_id):
        raise ValueError('id must match ^[a-z0-9][a-z0-9_-]{0,63}$.')

    command = validate_command(data.get('command'))
    label = _validate_text(data.get('label'), 'label', MAX_LABEL_LEN) or cleaned_id
    args = _validate_args(data.get('args'))
    models = _validate_models(data.get('models'))

    raw_enabled = data.get('enabled', True)
    if not isinstance(raw_enabled, bool):
        raise ValueError('enabled must be a boolean.')
    enabled = raw_enabled

    registry_id = _validate_text(data.get('registry_id'), 'registry_id', MAX_REGISTRY_ID_LEN)
    if registry_id and not _REGISTRY_ID_RE.fullmatch(registry_id):
        raise ValueError('registry_id contains invalid characters.')
    auth_method = _validate_text(data.get('auth_method'), 'auth_method', MAX_AUTH_METHOD_LEN)

    has_env = 'env' in data and data.get('env') is not None
    validated_env = validate_env(data['env']) if has_env else None

    with app_settings._lock:
        raw_file = app_settings._read_file()
        existing_list = _read_custom_entries_unlocked()
        existing_by_id = {item.id: item for item in existing_list}
        prev = existing_by_id.get(cleaned_id)
        if prev is None and len(existing_list) >= MAX_CUSTOM_HARNESSES:
            raise ValueError(f'At most {MAX_CUSTOM_HARNESSES} custom ACP harnesses may be configured.')

        final_env = validated_env if validated_env is not None else (dict(prev.env) if prev is not None else {})
        spec = CustomAcpHarness(
            id=cleaned_id,
            label=label,
            command=command,
            args=args,
            env=final_env,
            models=models,
            enabled=enabled,
            registry_id=registry_id,
            auth_method=auth_method,
        )

        updated: list[CustomAcpHarness] = []
        replaced = False
        for item in existing_list:
            if item.id == cleaned_id:
                updated.append(spec)
                replaced = True
            else:
                updated.append(item)
        if not replaced:
            updated.append(spec)

        raw_file[SETTINGS_KEY] = [_serialize_harness(item) for item in updated]
        app_settings._write_file(raw_file)
        return spec


def delete_custom_harness(harness_id: str) -> bool:
    """Delete a custom ACP harness by ``<id>`` or ``acp:<id>``. Returns True if deleted."""
    target = _normalize_harness_id(harness_id)
    if not target:
        return False
    with app_settings._lock:
        raw_file = app_settings._read_file()
        existing_list = _read_custom_entries_unlocked()
        kept = [item for item in existing_list if item.id != target]
        if len(kept) == len(existing_list):
            return False
        raw_file[SETTINGS_KEY] = [_serialize_harness(item) for item in kept]
        app_settings._write_file(raw_file)
        return True


def public_harness_dict(spec: CustomAcpHarness) -> dict[str, Any]:
    """Public summary of a custom ACP harness for API responses.

    Secret ``env`` values are omitted; only sorted ``env_keys`` are exposed.
    """
    path = resolve_program_command(spec.command)
    return {
        'id': spec.id,
        'provider_key': spec.provider_key,
        'label': spec.label,
        'command': spec.command,
        'args': list(spec.args),
        'env_keys': sorted(spec.env.keys()),
        'models': list(spec.models),
        'enabled': spec.enabled,
        'registry_id': spec.registry_id,
        'auth_method': spec.auth_method,
        'installed': bool(path),
        'path': path,
    }


def resolve_custom_acp_program(provider_or_id: str) -> str | None:
    """Resolve the executable path for an enabled custom ACP harness, or ``None``."""
    spec = get_custom_harness(provider_or_id)
    if spec is None or not spec.enabled:
        return None
    return resolve_program_command(spec.command)


def build_custom_acp_argv(
    spec: CustomAcpHarness,
    *,
    program: str,
    extra_dirs: list[str] | tuple[str, ...] = (),
    model: str = '',
    effort: str = '',
) -> list[str]:
    """Build the subprocess argv ``[program, *spec.args]`` without shell interpolation.

    ``extra_dirs``, ``model``, and ``effort`` are accepted for interface parity
    with ``harness_rpc.acp_argv``; ACP session configuration is negotiated over
    JSON-RPC rather than guessing CLI-specific flags for arbitrary binaries.
    """
    _ = (extra_dirs, model, effort)
    if not isinstance(program, str) or not program.strip():
        raise ValueError('program must be a non-empty string.')
    if '\x00' in program or _has_control_chars(program):
        raise ValueError('program must not contain NUL bytes or control characters.')
    cleaned_args = _validate_args(spec.args)
    return [program, *cleaned_args]
