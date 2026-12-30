"""Coding in the sandbox: the engine side.

When a chat (or its agent) has **Run in sandbox** on, the shell, the file
tools, Coding Agent and Run Tests work inside the person's sandboxed computer
(``cognitrix/computer/sandbox``) instead of on the machine Cognitrix runs on.
Each agent has its own folder there (``~/work/<agent>``). Nothing done there
reaches the person's computer, so none of it asks for approval.

Folders from the computer come in with Copy Into Sandbox, which copies a
working folder into the agent's sandbox folder. Changes go back only with
Copy Back From Sandbox, which a person approves after seeing the diff, and
which skips files that changed on the computer in the meantime.

The container side is ``cognitrix/computer/sandbox/workspace.py``.
"""
from __future__ import annotations

import base64
import contextvars
import hashlib
import io
import logging
import os
import re
import shutil
import subprocess
import tarfile
import threading
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from cognitrix.app_settings import get as app_setting

logger = logging.getLogger('cognitrix.sandbox')

MAX_COPY_FILES = 50_000
MAX_COPY_BYTES = int(app_setting('COGNITRIX_SANDBOX_MAX_COPY_MB', '400')) * 1024 * 1024
MAX_GIT_DIR_BYTES = 150 * 1024 * 1024
# Left out when a folder without git is copied in (installed or built things
# the sandbox makes again itself).
SKIP_DIRS = frozenset({
    'node_modules', '.venv', 'venv', '__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache', '.tox',
    '.next', '.nuxt', '.turbo', '.parcel-cache', '.gradle', '.cache', '.idea', '.vs',
})
SKIP_FILES = frozenset({'.DS_Store', 'Thumbs.db'})

# API keys the coding agent CLIs read, from the engine's provider keys.
CLI_KEYS = {
    'claude': (('anthropic', 'ANTHROPIC_API_KEY'),),
    'codex': (('openai', 'OPENAI_API_KEY'), ('openai', 'CODEX_API_KEY')),
    'copilot': (('github', 'COPILOT_GITHUB_TOKEN'), ('github', 'GH_TOKEN'), ('github', 'GITHUB_TOKEN')),
    'opencode': (
        ('anthropic', 'ANTHROPIC_API_KEY'),
        ('openai', 'OPENAI_API_KEY'),
        ('google', 'GEMINI_API_KEY'),
        ('google', 'GOOGLE_GENERATIVE_AI_API_KEY'),
        ('openrouter', 'OPENROUTER_API_KEY'),
    ),
    # Antigravity signs in with the OS keyring, which the sandbox doesn't
    # have; with modelProvider "gemini" it uses GEMINI_API_KEY instead.
    'antigravity': (('google', 'GEMINI_API_KEY'),),
}
SANDBOX_CLIS = tuple(CLI_KEYS)
_CLI_ALIASES = {
    'claude-code': 'claude',
    'claude_code': 'claude',
    'codex-cli': 'codex',
    'copilot-cli': 'copilot',
    'copilot_cli': 'copilot',
    'opencode-cli': 'opencode',
    'opencode_cli': 'opencode',
    'opencode-ai': 'opencode',
    'antigravity-cli': 'antigravity',
    'antigravity_cli': 'antigravity',
    'agy': 'antigravity',
}
# The app's own CLI is in the sandbox image too (sandbox/desktop/Dockerfile).
# A command that runs it gets the person's model keys the same way the coding
# CLIs do: as placeholders the key proxy fills in for each provider's API host.
COGNITRIX_CLI_KEYS = (
    ('anthropic', 'ANTHROPIC_API_KEY'),
    ('openai', 'OPENAI_API_KEY'),
    ('google', 'GOOGLE_API_KEY'),
    ('google', 'GEMINI_API_KEY'),
    ('openrouter', 'OPENROUTER_API_KEY'),
)
# `cognitrix` or `cognitrix-python` as a command (at the start, or after ; & | ( $( and
# any VAR=value before it), not a folder or file that happens to be called that.
_COGNITRIX_COMMAND = re.compile(r'(?:^|[;&|(\n]|\$\()\s*(?:[A-Za-z_]\w*=\S*\s+)*(?:/usr/local/bin/)?'
                                r'cognitrix(?:-python)?(?=\s|$|[;&|)])')

# Optional host-to-sandbox MCP bridge settings.
SANDBOX_MCP_BRIDGE_ENV = 'COGNITRIX_SANDBOX_MCP_BRIDGE'
SANDBOX_MCP_BRIDGE_BIND_ENV = 'COGNITRIX_SANDBOX_MCP_BRIDGE_BIND'
SANDBOX_MCP_BRIDGE_HOST_ENV = 'COGNITRIX_SANDBOX_MCP_BRIDGE_HOST'
MCP_BRIDGE_URL_ENV = 'COGNITRIX_MCP_BRIDGE_URL'
MCP_BRIDGE_TOKEN_ENV = 'COGNITRIX_MCP_BRIDGE_TOKEN'
_TRUTHY = frozenset({'1', 'true', 'yes', 'on'})
_FALSY = frozenset({'0', 'false', 'no', 'off'})

# Run before agy in the sandbox: when a Gemini API key is supplied, point agy
# at the Gemini API provider (merging into any settings already in the home
# volume) without clobbering a native sign-in when no API key is passed.
AGY_SANDBOX_SETUP = (
    'if [ -n "${GEMINI_API_KEY:-}" ]; then '
    'f="$HOME/.gemini/antigravity-cli/settings.json"; mkdir -p "${f%/*}" && '
    'if [ -s "$f" ]; then jq \'.modelProvider = "gemini"\' "$f" > "$f.tmp" && mv "$f.tmp" "$f"; '
    'else printf \'{"modelProvider": "gemini"}\\n\' > "$f"; fi; '
    'fi'
)


def _normalize_cli_key(key: str) -> str:
    raw = str(key or '').strip().lower()
    return _CLI_ALIASES.get(raw, raw)


def sandbox_mcp_bridge_enabled(*, host_reachable: bool = False) -> bool:
    """True when host-to-sandbox MCP bridge injection is enabled.

    ``COGNITRIX_SANDBOX_MCP_BRIDGE=1`` enables it explicitly; ``0`` always
    disables it. When unset, ``host_reachable=True`` enables it for callers
    that confirmed the sandbox container can reach the host gateway.
    """
    raw = os.environ.get(SANDBOX_MCP_BRIDGE_ENV)
    if raw is None:
        raw = app_setting(SANDBOX_MCP_BRIDGE_ENV, '')
    cleaned = str(raw or '').strip().lower()
    if cleaned in _FALSY:
        return False
    if cleaned in _TRUTHY:
        return True
    return bool(host_reachable)


def sandbox_mcp_bridge_addresses() -> tuple[str, str]:
    """(bind_host, advertise_host) for an authenticated host-to-sandbox bridge.

    Honors ``COGNITRIX_SANDBOX_MCP_BRIDGE_BIND`` / ``_HOST`` first, otherwise
    reuses the Docker sandbox manager's gateway detection (``127.0.0.1`` +
    ``host.docker.internal`` on Docker Desktop; the Docker bridge gateway IP
    on Linux).
    """
    bind = os.environ.get(SANDBOX_MCP_BRIDGE_BIND_ENV, '').strip()
    host = os.environ.get(SANDBOX_MCP_BRIDGE_HOST_ENV, '').strip()
    if bind and host:
        return bind, host
    try:
        from cognitrix.computer.sandbox.client import get_manager
        mgr = get_manager()
        if hasattr(mgr, '_proxy_addresses'):
            p_bind, p_host = mgr._proxy_addresses()
            return bind or p_bind, host or p_host
    except Exception:
        pass
    return bind or '127.0.0.1', host or 'host.docker.internal'


def create_sandbox_bridge(**kwargs: Any):
    """Build a ``harness_bridge.Bridge`` reachable from a sandbox container,
    always enforcing a per-turn bearer token."""
    from cognitrix.providers.harness_bridge import Bridge

    if 'bind_host' not in kwargs or 'advertise_host' not in kwargs:
        bind_default, host_default = sandbox_mcp_bridge_addresses()
        kwargs.setdefault('bind_host', bind_default)
        kwargs.setdefault('advertise_host', host_default)
    kwargs['require_bearer'] = True
    return Bridge(**kwargs)


def _extract_url_host(url: str) -> str:
    from urllib.parse import urlparse

    try:
        return (urlparse(str(url or '')).hostname or '').strip()
    except ValueError:
        return ''


def _merge_no_proxy(existing: str, extra_host: str) -> str:
    parts: list[str] = []
    seen: set[str] = set()
    for chunk in (existing or '').split(',') + (extra_host or '').split(','):
        item = chunk.strip()
        if not item:
            continue
        low = item.lower()
        if low in seen:
            continue
        seen.add(low)
        parts.append(item)
    return ','.join(parts)


def sandbox_mcp_config(key: str, bridge_url: str, bearer_token: str) -> dict[str, Any]:
    """MCP client configuration payload for a sandboxed CLI with bearer auth."""
    from cognitrix.providers.harness_bridge import SERVER_NAME

    canonical = _normalize_cli_key(key)
    url = str(bridge_url or '').strip()
    token = str(bearer_token or '').strip()
    if not url:
        raise ValueError('Sandbox MCP bridge URL is required.')
    if not token:
        raise ValueError('Sandbox MCP bridge requires a per-turn bearer token.')
    auth = {'Authorization': f'Bearer {token}'}
    if canonical == 'claude':
        return {'mcpServers': {SERVER_NAME: {'type': 'http', 'url': url, 'headers': auth}}}
    if canonical == 'copilot':
        return {'mcpServers': {SERVER_NAME: {'type': 'http', 'url': url, 'tools': ['*'], 'headers': auth}}}
    if canonical == 'opencode':
        return {'mcp': {SERVER_NAME: {'type': 'remote', 'url': url, 'enabled': True, 'oauth': False, 'headers': auth}}}
    if canonical == 'antigravity':
        return {'mcpServers': {SERVER_NAME: {'serverUrl': url, 'headers': auth}}}
    if canonical == 'codex':
        return {'mcp_servers': {SERVER_NAME: {'url': url, 'bearer_token_env_var': MCP_BRIDGE_TOKEN_ENV}}}
    raise ValueError(f'Unsupported sandbox CLI for MCP bridge: {key!r}')


def _bridge_url_and_token(bridge: Any = None, bridge_url: str = '', bearer_token: str = '') -> tuple[str, str]:
    url = str(bridge_url or (getattr(bridge, 'url', '') if bridge is not None else '') or '').strip()
    token = str(bearer_token or (getattr(bridge, 'bearer_token', '') if bridge is not None else '') or '').strip()
    return url, token


def _base_sandbox_cli_command(canonical: str, argv: list[str]) -> str:
    import shlex

    command = shlex.join(argv)
    if canonical == 'antigravity':
        missing = ("echo \"Antigravity CLI isn't in this sandbox yet. Update the sandbox (Settings, Computer) "
                   "and try again.\" >&2; exit 127")
        return f'if ! command -v agy >/dev/null; then {missing}; fi; {{ {AGY_SANDBOX_SETUP}; }} && {command}'
    if canonical == 'copilot':
        missing = ("echo \"GitHub Copilot CLI isn't in this sandbox yet. Update the sandbox (Settings, Computer) "
                   "and try again.\" >&2; exit 127")
        return f'if ! command -v copilot >/dev/null; then {missing}; fi; {command}'
    if canonical == 'opencode':
        missing = ("echo \"OpenCode isn't in this sandbox yet. Update the sandbox (Settings, Computer) "
                   "and try again.\" >&2; exit 127")
        return f'if ! command -v opencode >/dev/null; then {missing}; fi; {command}'
    return command


def _wrap_command_with_mcp_bridge(canonical: str, argv: list[str], bridge_url: str) -> str:
    import shlex

    from cognitrix.providers.harness_bridge import SERVER_NAME

    if canonical == 'codex':
        flags = [
            '-c', f'mcp_servers.{SERVER_NAME}.url={bridge_url}',
            '-c', f'mcp_servers.{SERVER_NAME}.bearer_token_env_var={MCP_BRIDGE_TOKEN_ENV}',
            '-c', f'mcp_servers.{SERVER_NAME}.default_tools_approval_mode=approve',
        ]
        if argv and argv[-1] == '-':
            updated = [*argv[:-1], *flags, '-']
        else:
            updated = [*argv, *flags]
        return shlex.join(updated)
    if canonical == 'opencode':
        return _base_sandbox_cli_command(canonical, argv)
    if canonical == 'claude':
        cmd = shlex.join(argv)
        return (
            '__cgx_mcp="$(mktemp "${TMPDIR:-/tmp}/cgx-mcp.XXXXXX.json")" && '
            'trap \'rm -f "$__cgx_mcp"\' EXIT && '
            f'(umask 077 && jq -n --arg url "${MCP_BRIDGE_URL_ENV}" --arg auth "Bearer ${MCP_BRIDGE_TOKEN_ENV}" '
            f'\'{{"mcpServers":{{"{SERVER_NAME}":{{"type":"http","url":$url,"headers":{{"Authorization":$auth}}}}}}}}\' '
            '> "$__cgx_mcp") && '
            f'{cmd} --mcp-config "$__cgx_mcp" --allowedTools mcp__{SERVER_NAME}'
        )
    if canonical == 'copilot':
        missing = ("echo \"GitHub Copilot CLI isn't in this sandbox yet. Update the sandbox (Settings, Computer) "
                   "and try again.\" >&2; exit 127")
        cmd = shlex.join(argv)
        return (
            f'if ! command -v copilot >/dev/null; then {missing}; fi; '
            '__cgx_mcp="$(mktemp "${TMPDIR:-/tmp}/cgx-mcp.XXXXXX.json")" && '
            'trap \'rm -f "$__cgx_mcp"\' EXIT && '
            f'(umask 077 && jq -n --arg url "${MCP_BRIDGE_URL_ENV}" --arg auth "Bearer ${MCP_BRIDGE_TOKEN_ENV}" '
            f'\'{{"mcpServers":{{"{SERVER_NAME}":{{"type":"http","url":$url,"tools":["*"],'
            '"headers":{"Authorization":$auth}}}}}}\' '
            '> "$__cgx_mcp") && '
            f'{cmd} --additional-mcp-config "@$__cgx_mcp" --allow-tool {SERVER_NAME}'
        )
    if canonical == 'antigravity':
        missing = ("echo \"Antigravity CLI isn't in this sandbox yet. Update the sandbox (Settings, Computer) "
                   "and try again.\" >&2; exit 127")
        cmd = shlex.join(argv)
        return (
            f'if ! command -v agy >/dev/null; then {missing}; fi; '
            '__cgx_mcp="$(mktemp -d "${TMPDIR:-/tmp}/cgx-agy-mcp.XXXXXX")" && '
            'trap \'rm -rf "$__cgx_mcp"\' EXIT && '
            f'(umask 077 && mkdir -p "$__cgx_mcp/.agents" && '
            f'jq -n --arg url "${MCP_BRIDGE_URL_ENV}" --arg auth "Bearer ${MCP_BRIDGE_TOKEN_ENV}" '
            f'\'{{"mcpServers":{{"{SERVER_NAME}":{{"serverUrl":$url,"headers":{{"Authorization":$auth}}}}}}}}\' '
            '> "$__cgx_mcp/.agents/mcp_config.json") && '
            f'{{ {AGY_SANDBOX_SETUP}; }} && {cmd} --add-dir "$__cgx_mcp"'
        )
    return _base_sandbox_cli_command(canonical, argv)


def inject_sandbox_mcp_bridge(
    key: str,
    argv: list[str],
    env: dict[str, Any] | None = None,
    *,
    bridge: Any = None,
    bridge_url: str = '',
    bearer_token: str = '',
    host_reachable: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Inject authenticated host-to-sandbox MCP bridge config + bearer token
    into a sandboxed CLI invocation when enabled.

    Returns ``(shell_command, env_dict)``. Bearer tokens stay in environment
    variables (never on argv). Fails closed if a bridge URL is supplied without
    a bearer token.
    """
    import json

    canonical = _normalize_cli_key(key)
    out_env: dict[str, Any] = dict(env or {})
    url, token = _bridge_url_and_token(bridge, bridge_url, bearer_token)
    if not url or not sandbox_mcp_bridge_enabled(host_reachable=host_reachable):
        return _base_sandbox_cli_command(canonical, argv), out_env
    if not token:
        raise SandboxWorkError('mcp_bridge_auth', 'Sandbox MCP bridge requires a per-turn bearer token.')

    out_env[MCP_BRIDGE_URL_ENV] = url
    out_env[MCP_BRIDGE_TOKEN_ENV] = token
    host = _extract_url_host(url)
    if host:
        out_env['NO_PROXY'] = _merge_no_proxy(str(out_env.get('NO_PROXY') or ''), host)
        out_env['no_proxy'] = _merge_no_proxy(str(out_env.get('no_proxy') or ''), host)
    if canonical == 'opencode':
        raw_cfg = out_env.get('OPENCODE_CONFIG_CONTENT')
        try:
            cfg = json.loads(raw_cfg) if isinstance(raw_cfg, str) and raw_cfg.strip() else {}
        except ValueError:
            cfg = {}
        if not isinstance(cfg, dict):
            cfg = {}
        mcp_block = dict(cfg.get('mcp') or {}) if isinstance(cfg.get('mcp'), dict) else {}
        mcp_block.update(sandbox_mcp_config(canonical, url, token)['mcp'])
        cfg['mcp'] = mcp_block
        out_env['OPENCODE_CONFIG_CONTENT'] = json.dumps(cfg)
    return _wrap_command_with_mcp_bridge(canonical, argv, url), out_env


def sandbox_cli_command(
    key: str,
    argv: list[str],
    *,
    bridge: Any = None,
    bridge_url: str = '',
    bearer_token: str = '',
    host_reachable: bool = False,
) -> str:
    """The shell command that runs a coding agent CLI in the sandbox."""
    canonical = _normalize_cli_key(key)
    url, token = _bridge_url_and_token(bridge, bridge_url, bearer_token)
    if url and sandbox_mcp_bridge_enabled(host_reachable=host_reachable):
        if not token:
            raise SandboxWorkError('mcp_bridge_auth', 'Sandbox MCP bridge requires a per-turn bearer token.')
        return _wrap_command_with_mcp_bridge(canonical, argv, url)
    return _base_sandbox_cli_command(canonical, argv)


PROVIDER_LABELS = {
    'anthropic': 'an Anthropic',
    'openai': 'an OpenAI',
    'google': 'a Google (Gemini)',
    'openrouter': 'an OpenRouter',
    'github': 'a GitHub Copilot',
}
# The only sites each provider's API key goes to from the sandbox: the
# container gets a placeholder, and the key proxy fills the real key in
# requests to these hosts (cognitrix/common/key_proxy.py).
PROVIDER_HOSTS = {
    'anthropic': ('api.anthropic.com',),
    'openai': ('api.openai.com',),
    'google': ('generativelanguage.googleapis.com',),
    'openrouter': ('openrouter.ai',),
    'github': ('api.github.com', 'api.githubcopilot.com', '*.githubcopilot.com', 'github.com'),
}
# Hosts for a sign-in saved only for the sandbox: the .invalid name never
# resolves, so Http Request can't send it anywhere. These values reach
# sandbox commands as they are (they're for things inside the sandbox).
SANDBOX_ONLY_HOST = 'sandbox.invalid'


class SandboxWorkError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# Is this turn in the sandbox?
# ---------------------------------------------------------------------------

def sandbox_available() -> bool:
    try:
        from cognitrix.computer.sandbox.client import sandbox_mode
        return sandbox_mode() is not None
    except Exception:
        return False


def turn_in_sandbox() -> bool:
    """True when this turn's shell and files work in the sandbox."""
    from cognitrix.tools.utils import current_execution_context
    ctx = current_execution_context()
    # Switch Computer For Code moves the rest of the turn to the person's
    # computer: its safety checks and approvals apply again.
    return bool(getattr(ctx, 'sandbox', False)) and chat_switch(getattr(ctx, 'session_id', None)) is not False


def sandbox_choice(session_value: Any, agent: Any) -> tuple[bool, bool]:
    """(on, chosen). The chat's own switch wins, then the agent's setting
    (Run code in the sandbox on, or "on my computer"). With neither, code runs
    in the sandbox whenever the sandboxed computer is on: agents work on their
    own computer unless the person says otherwise. ``chosen`` is False for
    that default."""
    if session_value is not None:
        return bool(session_value), True
    if getattr(agent, 'code_on_my_computer', False):
        return False, True
    if getattr(agent, 'run_in_sandbox', False):
        return True, True
    return sandbox_available(), False


def wants_sandbox(session_value: Any, agent: Any) -> bool:
    return sandbox_choice(session_value, agent)[0]


# Switch Computer For Code: a chat moved to (False) or back from (True) the
# person's computer during a turn. for_turn reads it at once; the chat keeps it
# from its next save (Session._turn_sandbox / take_chat_switch).
_chat_switch: dict[str, bool] = {}
_switch_lock = threading.Lock()


# Chats whose person picked Run in sandbox after the agent's switch: the
# running turn goes on as switched, but the chat keeps the person's pick.
_superseded: set[str] = set()


def set_chat_switch(session_id: Any, on: bool) -> None:
    if session_id:
        with _switch_lock:
            _chat_switch[str(session_id)] = bool(on)
            _superseded.discard(str(session_id))


def chat_switch(session_id: Any) -> bool | None:
    return _chat_switch.get(str(session_id)) if session_id else None


def supersede_chat_switch(session_id: Any) -> None:
    """The person picked Run in sandbox for the chat: an agent's switch from a
    turn still running isn't kept when that turn ends."""
    if session_id:
        with _switch_lock:
            if str(session_id) in _chat_switch:
                _superseded.add(str(session_id))


def take_chat_switch(session_id: Any) -> bool | None:
    """The switch made in the chat's last turn, once, for the chat to keep;
    None when there was none or the person picked since."""
    if not session_id:
        return None
    with _switch_lock:
        value = _chat_switch.pop(str(session_id), None)
        if str(session_id) in _superseded:
            _superseded.discard(str(session_id))
            return None
        return value


def _turn_session() -> str:
    """The chat whose turn is running, so its background commands show in
    that chat's terminal drawer (and only there)."""
    try:
        from cognitrix.tools.utils import current_execution_context
        return str(getattr(current_execution_context(), 'session_id', '') or '')
    except Exception:
        return ''


def for_turn() -> SandboxWork | None:
    """The sandbox to work in for this turn, or None when the turn works on
    this machine. Raises SandboxWorkError when the chat asks for the sandbox
    but it can't be used."""
    from cognitrix.tools.utils import current_execution_context
    ctx = current_execution_context()
    if not getattr(ctx, 'sandbox', False) or chat_switch(ctx.session_id) is False:
        return None
    if not sandbox_available():
        raise SandboxWorkError(
            'sandbox_off', "This chat runs code in the sandbox, but the sandboxed computer is off. Ask the "
            'person to turn it on in Settings, Computer (it needs Docker), or to turn Run in sandbox off.')
    return SandboxWork(ctx.user_id, ctx.agent_id)


# ---------------------------------------------------------------------------
# Environment variables for the sandbox (Settings, Computer)
# ---------------------------------------------------------------------------

MAX_ENV_VARS = 100
MAX_ENV_VALUE = 32_000
_ENV_NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,127}$')
# Set by the sandbox itself; a saved one would break commands.
_RESERVED_ENV = frozenset({'PATH', 'HOME', 'USER', 'SHELL', 'PWD', 'DISPLAY', 'COGNITRIX_SANDBOX_TOKEN'})


def _env_file() -> Path:
    from cognitrix.config import settings
    return Path(settings.workdir) / 'sandbox-env.json'


def _read_env_file() -> dict:
    import json
    try:
        data = json.loads(_env_file().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _env_key(user_id: Any) -> str:
    from cognitrix.computer.sandbox.client import user_key
    return user_key(user_id)


def _unpack(raw: Any) -> tuple[str, list[str]] | None:
    """A saved entry: a sealed string, or {'v': sealed, 'hosts': [...]}."""
    from cognitrix.common.secret_box import unseal_or_empty
    if isinstance(raw, str):
        return unseal_or_empty(raw), []
    if isinstance(raw, dict) and isinstance(raw.get('v'), str):
        hosts = [str(h) for h in (raw.get('hosts') or []) if isinstance(h, str) and h.strip()]
        return unseal_or_empty(raw['v']), hosts
    return None


def sandbox_env_hosts(user_id: Any) -> dict[str, list[str]]:
    """Each saved variable's "Only sent to" sites (empty: a plain variable)."""
    raw = _read_env_file().get(_env_key(user_id)) or {}
    out = {}
    for name, item in raw.items():
        got = _unpack(item) if isinstance(name, str) and _ENV_NAME.match(name) else None
        if got is not None:
            out[name] = got[1]
    return out


def sandbox_env(user_id: Any) -> dict[str, str]:
    """The person's saved variables, unsealed: every command, test run and
    coding agent in their sandbox gets them. A variable with "Only sent to"
    sites comes back as a HiddenValue, which reaches the container as a
    placeholder the key proxy fills in for those sites only."""
    from cognitrix.common.key_proxy import hidden_if_hosts
    raw = _read_env_file().get(_env_key(user_id)) or {}
    out = {}
    for name, item in raw.items():
        got = _unpack(item) if isinstance(name, str) and _ENV_NAME.match(name) else None
        if got is not None:
            out[name] = hidden_if_hosts(got[0], got[1], name)
    return out


def check_env_name(name: str) -> str:
    name = str(name or '').strip()
    if not _ENV_NAME.match(name):
        raise ValueError(f"'{name}' can't be a variable name (letters, numbers and _, not starting with a number).")
    if name.upper() in _RESERVED_ENV:
        raise ValueError(f'{name} is set by the sandbox itself.')
    return name


# One process writes the shared file; the lock stops two saves losing each other.
_ENV_LOCK = threading.Lock()


def save_sandbox_env(user_id: Any, variables: list[dict]) -> dict[str, str]:
    """Replace the person's variables. An entry without a value keeps the
    saved one (the UI never gets values back); names left out are removed.
    ``hosts`` (optional) limits a value to those sites: commands then get a
    placeholder and only requests to those sites carry the real value."""
    with _ENV_LOCK:
        return _save_sandbox_env(user_id, variables)


def _clean_hosts(raw: Any, name: str) -> list[str]:
    from cognitrix.credentials import normalize_host
    if raw in (None, '', []):
        return []
    items = raw if isinstance(raw, list) else str(raw).split(',')
    hosts: list[str] = []
    for item in items:
        if not str(item or '').strip():
            continue
        try:
            host = normalize_host(str(item))
        except ValueError as exc:
            raise ValueError(f'{name}: {exc}') from None
        if host not in hosts:
            hosts.append(host)
    if len(hosts) > 10:
        raise ValueError(f'{name}: at most 10 sites.')
    return hosts


def _save_sandbox_env(user_id: Any, variables: list[dict]) -> dict[str, str]:
    current = sandbox_env(user_id)
    current_hosts = sandbox_env_hosts(user_id)
    new: dict[str, str] = {}
    hosts: dict[str, list[str]] = {}
    for item in variables or []:
        name = check_env_name(item.get('name', ''))
        value = item.get('value')
        if value is None:
            if name not in current:
                raise ValueError(f'Give {name} a value.')
            value = current[name]
        value = str(value)
        if len(value) > MAX_ENV_VALUE:
            raise ValueError(f'{name} is too long ({len(value):,} characters, max {MAX_ENV_VALUE:,}).')
        new[name] = value
        hosts[name] = (_clean_hosts(item['hosts'], name) if 'hosts' in item and item['hosts'] is not None
                       else current_hosts.get(name, []))
    if len(new) > MAX_ENV_VARS:
        raise ValueError(f'At most {MAX_ENV_VARS} variables.')
    _write_env_entry(user_id, new, hosts)
    return sandbox_env(user_id)


def _write_env_entry(user_id: Any, new: dict[str, str], hosts: dict[str, list[str]] | None = None) -> None:
    import json
    import tempfile

    from cognitrix.common.secret_box import seal
    data = _read_env_file()
    key = _env_key(user_id)
    if new:
        data[key] = {k: ({'v': seal(str(v)), 'hosts': (hosts or {})[k]} if (hosts or {}).get(k) else seal(str(v)))
                     for k, v in new.items()}
    else:
        data.pop(key, None)
    path = _env_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.sandbox-env.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, indent=2)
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


def env_preview(value: str) -> str:
    """What the UI shows instead of a value."""
    if len(value) <= 4:
        return '•' * len(value)
    return value[:2] + '•' * min(8, len(value) - 4) + value[-2:]


# ---------------------------------------------------------------------------
# Saved sign-ins for one command
# ---------------------------------------------------------------------------

MAX_CREDENTIALS = 10


def credential_names(raw: Any) -> list[str]:
    from cognitrix.credentials import normalize_name
    if raw in (None, '', []):
        return []
    items = raw if isinstance(raw, list) else [raw]
    names: list[str] = []
    for item in items:
        for part in str(item or '').split(','):
            if part.strip():
                name = normalize_name(part.strip())
                if name not in names:
                    names.append(name)
    if len(names) > MAX_CREDENTIALS:
        raise SandboxWorkError('too_many', f'Pass at most {MAX_CREDENTIALS} saved sign-ins to one command.')
    return names


def credential_vars(name: str, kind: str, values: dict[str, str], hosts: list[str] | None = None) -> dict[str, str]:
    """Environment variables for one saved sign-in: NAME for a token (or an
    app sign-in's access token), NAME_USERNAME and NAME_PASSWORD for a
    username and password. With allowed ``hosts`` the values are hidden: the
    command gets placeholders the key proxy fills in for those sites only. A
    sandbox-only sign-in (or one without sites) arrives as it is."""
    from cognitrix.common.key_proxy import hidden_if_hosts
    sites = [h for h in (hosts or []) if h and h != SANDBOX_ONLY_HOST]
    if kind == 'basic':
        out = {}
        if values.get('username'):
            # A username isn't secret, and tools often print it.
            out[f'{name}_USERNAME'] = values['username']
        if values.get('password'):
            out[f'{name}_PASSWORD'] = hidden_if_hosts(values['password'], sites, name)
        return out
    value = values.get('access_token') if kind == 'oauth' else values.get('value')
    return {name: hidden_if_hosts(value, sites, name)} if value else {}


# credential_env without the running agent: read its sign-in list as stored.
_STORED = object()


async def _load_credentials(owner: Any, agent_id: Any, names: list[str], allowed: Any = _STORED) -> dict[str, str]:
    from cognitrix.credentials import agent_allowed_credentials, load_rows, only_allowed, open_secret
    if allowed is not _STORED:
        pass  # the running agent's own list, with what this chat allowed it
    elif not agent_id:
        allowed = None
    else:
        try:
            from cognitrix.agents import Agent
            agent = await Agent.find_one({'id': str(agent_id)})
            allowed = agent_allowed_credentials(agent)
        except Exception:
            allowed = None
    rows = {row.name: row for row in only_allowed(await load_rows(str(owner) if owner else None), allowed)}
    env: dict[str, str] = {}
    missing = []
    for name in names:
        row = rows.get(name)
        if row is None:
            missing.append(name)
            continue
        env.update(credential_vars(name, row.kind, open_secret(row), list(getattr(row, 'allowed_hosts', None) or [])))
    if missing:
        raise SandboxWorkError('unknown_credential', f"No saved sign-in this agent may use is called {', '.join(missing)}. "
                               'Use List Credentials to see the names.')
    return env


def credential_env(names: list[str], agent: Any = None) -> dict[str, str]:
    """The values of saved sign-ins (Settings, Saved sign-ins) as variables for
    one sandbox command. The model never sees them, and they're hidden in the
    command's output.

    ``agent`` is the running agent (the tool's ``parent``): its sign-in list
    includes the ones shared with it in this chat (Ask For Sign-in), like Http
    Request uses. Without it, the agent's list as stored."""
    if not names:
        return {}
    from cognitrix.tools.tool import run_on_calling_loop
    from cognitrix.tools.utils import current_execution_context
    ctx = current_execution_context()
    if not ctx.user_id:
        raise SandboxWorkError('no_owner', 'Saved sign-ins need a signed-in person.')
    if agent is not None:
        from cognitrix.credentials import agent_allowed_credentials
        return run_on_calling_loop(_load_credentials(ctx.user_id, ctx.agent_id, names,
                                                     agent_allowed_credentials(agent)))
    return run_on_calling_loop(_load_credentials(ctx.user_id, ctx.agent_id, names))


# ---------------------------------------------------------------------------
# Talking to the container
# ---------------------------------------------------------------------------

# The agent whose sandbox work folder this turn uses, when it isn't the turn's
# own: a helper (Call Agent, Delegate, Start Chat, a swarm worker) works in the
# folder of the chat that started it, as the same Linux user, so both see the
# same copy of the project and nothing has to be copied between them. The
# helper keeps its own desktop. Set for the turn from the chat's ``started_by``.
_work_as: contextvars.ContextVar[str] = contextvars.ContextVar('sandbox_work_as', default='')


def set_work_as(agent_id: Any):
    return _work_as.set(str(agent_id or ''))


def reset_work_as(token) -> None:
    _work_as.reset(token)


def work_agent(agent_id: Any) -> Any:
    """The agent whose work folder a turn of ``agent_id`` uses (itself,
    unless the turn is a helper of another chat)."""
    return _work_as.get() or agent_id


def work_agent_of(session: Any) -> Any:
    """The same, for a saved chat outside any turn (the changes panel)."""
    started = getattr(session, 'started_by', None) or {}
    return (started.get('work_as') if isinstance(started, dict) else '') or getattr(session, 'agent_id', None)


def work_identity(agent_id: Any) -> Any:
    """Whose ~/work folder and Linux user: the project's in a project set to
    the shared sandbox, else the starting chat's agent for a helper, else the
    agent's own."""
    from cognitrix.projects.context import sandbox_identity
    shared = sandbox_identity(agent_id)
    return shared if str(shared) != str(agent_id) else work_agent(agent_id)


class SandboxWork:
    """One agent's folder, shell and projects in the user's sandbox."""

    def __init__(self, user_id: Any, agent_id: Any, *, box: Any = None, quiet: bool = False):
        """``box``: a computer already found running, used as it is (never
        started or woken). ``quiet``: these calls aren't activity, so they don't
        keep the computer from going idle (a meter reading, not work)."""
        from cognitrix.computer.sandbox import desktop_name
        self.user_id = user_id
        # In a project with the shared sandbox, every agent uses the project's
        # desktop, Linux user and ~/work folder; a helper uses the work
        # folder of the chat that started it.
        self.agent = desktop_name(work_identity(agent_id))
        self._box = box
        self.quiet = quiet

    @property
    def box(self):
        if self._box is None:
            from cognitrix.computer import DriverError, Unsupported
            from cognitrix.computer.sandbox.client import get_manager
            try:
                self._box = get_manager().sandbox(self.user_id)
            except (DriverError, Unsupported) as exc:
                raise SandboxWorkError('no_sandbox', str(exc)) from None
        return self._box

    def _call(self, method: str, path: str, body: dict | None = None, *, timeout: float = 130,
              content: bytes | None = None, params: dict | None = None) -> dict:
        from cognitrix.computer import DriverError
        try:
            out = self.box.call(method, f'/work/{self.agent}{path}', body, content=content, params=params,
                                timeout=timeout, quiet=self.quiet)
        except DriverError as exc:
            raise SandboxWorkError('no_sandbox', str(exc)) from None
        if not out.get('ok'):
            raise SandboxWorkError(str(out.get('error') or 'failed'), str(out.get('message') or 'It failed.'))
        return out

    @staticmethod
    def _q(name: str) -> str:
        from urllib.parse import quote
        return quote(name, safe='')

    # -- shell ---------------------------------------------------------------
    def run(self, command: str, cwd: str | None = None, timeout: float = 120, background: bool = False,
            env: dict | None = None, stdin: str | None = None, label: str | None = None,
            mcp_bridge: Any = None) -> dict:
        # The person's saved variables (Settings, Computer), then the call's own.
        import shlex

        from cognitrix.common.sandbox_plans import competing_for, files_script, without_competing
        base = {**_call_cognitrix_cli_env(self.user_id), **self._main_assistant_env()} if runs_cognitrix(command) else {}
        bridge_env: dict[str, Any] = {}
        if mcp_bridge is not None and sandbox_mcp_bridge_enabled(host_reachable=True):
            b_url, b_tok = _bridge_url_and_token(mcp_bridge)
            if b_url:
                if not b_tok:
                    raise SandboxWorkError('mcp_bridge_auth', 'Sandbox MCP bridge requires a per-turn bearer token.')
                bridge_env[MCP_BRIDGE_URL_ENV] = b_url
                bridge_env[MCP_BRIDGE_TOKEN_ENV] = b_tok
                b_host = _extract_url_host(b_url)
                if b_host:
                    bridge_env['NO_PROXY'] = b_host
                    bridge_env['no_proxy'] = b_host
        call_env = {**bridge_env, **(env or {})}
        for np_key in ('NO_PROXY', 'no_proxy'):
            if bridge_env.get(np_key) and (env or {}).get(np_key):
                call_env[np_key] = _merge_no_proxy(str((env or {})[np_key]), str(bridge_env[np_key]))
        # A plan sign-in in the call's env (or cognitrix_cli_env): nothing the
        # person saved, nor the computer's own environment, may win over it.
        # A project with GitHub repositories: git and gh are signed in (projects/repos.py).
        try:
            from cognitrix.projects.repos import sandbox_env as _repo_env
            repo = _repo_env(self.user_id)
        except Exception:
            repo = {}
        saved_env = sandbox_env(self.user_id)

        def _combine_env(*sources: dict[str, Any]) -> dict[str, Any]:
            combined: dict[str, Any] = {}
            for src in sources:
                combined.update(src)
            for np_key in ('NO_PROXY', 'no_proxy'):
                merged_np = ''
                for src in sources:
                    val = src.get(np_key)
                    if val:
                        merged_np = _merge_no_proxy(merged_np, str(val))
                if merged_np:
                    combined[np_key] = merged_np
            return combined

        try:
            merged = self.hide_keys(without_competing(_combine_env(base, saved_env, repo, call_env)))
        except SandboxWorkError as exc:
            if exc.code != 'key_proxy' or not repo:
                raise
            # Only the project's GitHub sign-in needed the proxy: run the
            # command without it rather than not at all (or in plain text).
            merged = self.hide_keys(without_competing(_combine_env(base, saved_env, call_env)))
        plan_source = {**base, **call_env}
        drop = competing_for(plan_source)
        # Codex's sign-in file: there only while the command runs.
        before, after = files_script(plan_source)
        if before:
            command = f'{before}trap {shlex.quote(after)} EXIT\ntrap "exit 143" TERM HUP INT\n{command}'
        if drop:
            command = f"unset {' '.join(drop)}\n{command}"
        # A work folder can be shared (a lead and its helpers, a project's
        # agents), so "where your last cd went" is kept per chat here, not
        # per folder in the sandbox: one worker's cd never moves another's.
        session = _turn_session()
        mine = (str(self.user_id), self.agent, session)
        remembered = _chat_cwd.get(mine) if cwd is None and session else None
        if cwd is None and session:
            cwd = remembered or self.root
        body = {'command': command, 'cwd': cwd, 'timeout': timeout, 'background': background,
                'env': merged, 'stdin': stdin, 'label': label, 'session': session}
        wait = 15 if background else float(timeout) + 30
        try:
            out = self._call('POST', '/run', body, timeout=wait)
        except SandboxWorkError as exc:
            if not remembered or exc.code != 'not_found':
                raise
            # The folder this chat was last in is gone: start from the work folder.
            _chat_cwd.pop(mine, None)
            out = self._call('POST', '/run', {**body, 'cwd': self.root}, timeout=wait)
        if session and not background and out.get('cwd_after'):
            if len(_chat_cwd) > 2000:
                _chat_cwd.clear()
            _chat_cwd[mine] = str(out['cwd_after'])
        return out

    def _main_assistant_env(self) -> dict[str, str]:
        """The person's main assistant for the CLI in the sandbox, which has
        no account of its own (cognitrix/cli/main_assistant.py). Run from a
        tool's worker thread; nothing when there is no loop to ask on."""
        import asyncio

        from cognitrix.tools.tool import calling_loop
        loop = calling_loop.get()
        if loop is None or loop.is_closed():
            return {}
        try:
            if asyncio.get_running_loop() is loop:
                return {}  # on the loop itself: waiting here would hang it
        except RuntimeError:
            pass
        from cognitrix.cli.main_assistant import profile_env
        try:
            return asyncio.run_coroutine_threadsafe(profile_env(self.user_id), loop).result(10)
        except Exception:
            logger.debug("Could not pass the main assistant to the sandbox CLI", exc_info=True)
            return {}

    def hide_keys(self, env: dict[str, str]) -> dict[str, str]:
        """Swap every hidden value for its placeholder and send the command's
        HTTPS through the key proxy, which fills the real values in for their
        own sites only. The real values never reach the container."""
        from cognitrix.common.key_proxy import HiddenValue, PlanValue, ProxyOnlyValue, hiding_enabled
        if not hiding_enabled():
            # Hiding is off: values go in as they are, except plan sign-ins
            # and other proxy-only values, which only ever reach the sandbox
            # as placeholders.
            env = {k: (v if isinstance(v, PlanValue | ProxyOnlyValue) else str(v) if isinstance(v, HiddenValue)
                       else v) for k, v in env.items()}
        hidden = {k: v for k, v in env.items() if isinstance(v, HiddenValue)}
        if not hidden:
            return env
        from cognitrix.common.key_proxy import get_proxy
        from cognitrix.computer import DriverError, Unsupported
        from cognitrix.computer.sandbox.client import get_manager, user_key
        try:
            mgr = get_manager()
            # A computer handed in as running is used as it is, never woken.
            extra = mgr.key_proxy_env(self.user_id, box=self._box) if self.quiet and self._box is not None \
                else mgr.key_proxy_env(self.user_id)
        except (DriverError, Unsupported) as exc:
            raise SandboxWorkError('no_sandbox', str(exc)) from None
        except Exception as exc:
            logger.warning("The sandbox key proxy didn't start", exc_info=True)
            if any(isinstance(v, PlanValue) for v in hidden.values()):
                raise SandboxWorkError('key_proxy', 'Claude Code in the sandbox runs on your plan, and the plan '
                                       "sign-in only reaches the sandbox through Cognitrix's key proxy, which didn't "
                                       f'start ({exc}). Ask the person to check Docker.') from None
            if any(isinstance(v, ProxyOnlyValue) for v in hidden.values()):
                raise SandboxWorkError('key_proxy', "The GitHub sign-in only reaches the sandbox through Cognitrix's "
                                       f"key proxy, which didn't start ({exc}). Ask the person to check Docker.") \
                    from None
            raise SandboxWorkError('key_proxy', "This command needs keys the sandbox only gets through Cognitrix's key "
                                   f"proxy, and the proxy didn't start ({exc}). Ask the person to check Docker, or "
                                   'to turn off "Hide keys from the computer" in Settings, Computers.') from None
        proxy, person = get_proxy(), user_key(self.user_id)
        out = {k: (proxy.placeholder(person, k, v) if isinstance(v, HiddenValue) else v) for k, v in env.items()}
        for k, v in extra.items():
            if k in ('NO_PROXY', 'no_proxy') and out.get(k):
                out[k] = _merge_no_proxy(str(v), str(out[k]))
            else:
                out[k] = v
        return out

    def read_job(self, job_id: str, filter_re: str | None = None) -> dict:
        return self._call('POST', f'/jobs/{self._q(job_id)}/read', {'filter': filter_re})

    def wait_job(self, job_id: str, seconds: float) -> dict:
        return self._call('POST', f'/jobs/{self._q(job_id)}/wait', {'seconds': seconds}, timeout=float(seconds) + 30)

    def stop_job(self, job_id: str) -> dict:
        return self._call('POST', f'/jobs/{self._q(job_id)}/stop', {})

    def full_output(self, job_id: str) -> str:
        return str(self._call('POST', f'/jobs/{self._q(job_id)}/full', {}).get('output') or '')

    def output_since(self, job_id: str, offset: int) -> dict | None:
        """{output, offset, more, done, ...status} from ``offset`` on, or None
        when the computer's image is too old to read output in pieces."""
        out = self._call('POST', f'/jobs/{self._q(job_id)}/full', {'offset': int(offset)})
        return out if 'offset' in out else None

    def jobs(self) -> list[dict]:
        return list(self._call('GET', '/jobs').get('jobs') or [])

    # -- files ---------------------------------------------------------------
    def _chat_base(self) -> str | None:
        """Where this chat's relative paths start: where its last command
        ended (see ``run``), else the work folder. None outside a chat, where
        the sandbox's own remembered folder applies."""
        session = _turn_session()
        if not session:
            return None
        return _chat_cwd.get((str(self.user_id), self.agent, session)) or self.root

    def files(self, op: str, **body: Any) -> dict:
        base = self._chat_base()
        if base is not None and op != 'where':
            # Relative paths start where this chat's commands start, not where
            # another chat sharing the work folder last went.
            path = str(body.get('path') or '')
            if not path or path == '.':
                if op in ('glob', 'grep', 'find'):
                    body['path'] = base
            elif not path.startswith(('/', '~')):
                body['path'] = f'{base}/{path}'
        return self._call('POST', f'/files/{op}', body, timeout=180)

    def where(self) -> dict:
        out = self.files('where')
        base = self._chat_base()
        return out if base is None else {**out, 'cwd': base}

    # -- projects -------------------------------------------------------------
    def import_folder(self, folder: Path, name: str, replace: bool = False) -> dict:
        archive, count, notes = pack_folder(folder)
        out = self._call('PUT', f'/projects/{self._q(name)}', content=archive, timeout=900,
                         params={'replace': '1' if replace else '0', 'source': str(folder)})
        out['packed'] = count
        out['notes'] = notes
        return out

    def changes(self, name: str, patch: bool = True) -> dict:
        return self._call('POST', f'/projects/{self._q(name)}/changes', {'patch': patch}, timeout=300)

    def export(self, name: str, paths: list[str] | None = None) -> dict:
        return self._call('POST', f'/projects/{self._q(name)}/export', {'paths': paths or []}, timeout=300)

    def synced(self, name: str, paths: list[str]) -> dict:
        return self._call('POST', f'/projects/{self._q(name)}/synced', {'paths': paths}, timeout=300)

    def projects(self) -> list[dict]:
        return list(self._call('GET', '/projects').get('projects') or [])

    # -- the chat's folders, copied in the first time they're used ------------
    @property
    def root(self) -> str:
        return f'{SANDBOX_WORK_ROOT}/{self.agent}'

    def project_for(self, folder: Any, *, copy: bool = True) -> str | None:
        """The project that holds a copy of one of the chat's folders. The
        first time, the folder is copied in (Copy Into Sandbox without being
        asked). None when it isn't there and ``copy`` is False."""
        source = os.path.normcase(os.path.abspath(str(folder.path)))
        key = (str(self.user_id), self.agent, source)
        if key in _copied:
            return _copied[key]
        # One at a time: a lead and its helpers share this folder, and two
        # turns that first use it at the same moment must not copy it twice.
        with _copy_locks.setdefault(key, threading.Lock()):
            return self._project_for(folder, key, source, copy)

    def _project_for(self, folder: Any, key: tuple[str, str, str], source: str, copy: bool) -> str | None:
        if key in _copied:
            return _copied[key]
        projects = self.projects()
        for p in projects:
            if p.get('source') and os.path.normcase(os.path.abspath(str(p['source']))) == source:
                _copied[key] = str(p['name'])
                return _copied[key]
        if not copy:
            return None
        base = default_project_name(folder)
        taken = {str(p.get('name')) for p in projects}
        name, n = base, 2
        while name in taken:
            name, n = f'{base}-{n}', n + 1
        self.import_folder(Path(str(folder.path)), name)
        _copied[key] = name
        return name


# (user, agent, folder on the computer) -> its project in the sandbox.
_copied: dict[tuple[str, str, str], str] = {}
_copy_locks: dict[tuple[str, str, str], threading.Lock] = {}
# (user, work folder, chat) -> the folder that chat's last command ended in.
_chat_cwd: dict[tuple[str, str, str], str] = {}
SANDBOX_WORK_ROOT = '/home/agent/work'


# (chat, project) -> the changes the person last saw on a card, so the
# end-of-turn review shows each set of changes once.
_reviewed: dict[tuple[str, str], Any] = {}


def _changes_key(out: dict) -> Any:
    """What identifies a set of changes: the content of the sandbox copy (its
    git tree) when the sandbox reports it, else the changed files."""
    files = out.get('files') or []
    return out.get('tree') or hash(tuple((f.get('path'), f.get('status'), f.get('added'), f.get('removed'))
                                         for f in files))


def note_reviewed(session_id: Any, project: str, out: dict) -> None:
    if session_id:
        _reviewed[(str(session_id), str(project))] = _changes_key(out)


def changes_to_review(ws: SandboxWork, session_id: Any, folders: list[Any]) -> list[str]:
    """Projects copied in from these folders whose changes the person hasn't
    seen on a card yet (nothing copied back)."""
    out = []
    for folder in folders:
        name = ws.project_for(folder, copy=False)
        if not name:
            continue
        got = ws.changes(name, patch=False)
        if got.get('files') and _reviewed.get((str(session_id), name)) != _changes_key(got):
            out.append(name)
    return out


def default_project_name(folder: Any) -> str:
    from cognitrix.computer.sandbox.workspace import WorkspaceError, project_name
    raw = getattr(folder, 'name', '') or Path(str(folder.path)).name or 'project'
    try:
        return project_name(raw)
    except WorkspaceError:
        return project_name('project')


def chat_folders() -> list[Any]:
    """This turn's folders on the person's computer that can be copied in."""
    from cognitrix.tools.utils import current_execution_context
    return [f for f in (current_execution_context().folders or ()) if getattr(f, 'name', '') != 'scratch']


def _host_inside(path: str, folder: Any) -> str | None:
    """``path`` relative to the folder (posix), when it's inside it."""
    try:
        rel = Path(os.path.abspath(os.path.expanduser(path))).relative_to(Path(os.path.abspath(str(folder.path))))
    except (ValueError, OSError):
        return None
    return rel.as_posix()


def to_sandbox_path(ws: SandboxWork, path: str | None) -> str | None:
    """A path the agent gave, in the sandbox. A path inside one of the chat's
    folders on the person's computer points at that folder's copy, which is
    made the first time; so does the copy's own sandbox path."""
    if not path:
        return path
    folders = chat_folders()
    if not folders:
        return path
    raw = str(path)
    for folder in sorted(folders, key=lambda f: len(str(f.path)), reverse=True):
        rel = _host_inside(raw, folder) if not raw.startswith(SANDBOX_WORK_ROOT + '/') else None
        if rel is not None:
            name = ws.project_for(folder)
            return f'{ws.root}/{name}' + ('' if rel in ('', '.') else f'/{rel}')
    return _copy_named(ws, raw, folders)


def _copy_named(ws: SandboxWork, text: str, folders: list[Any]) -> str:
    """Copy in a chat folder whose sandbox path (as the prompt gives it) is
    used, and point that path at the folder's actual copy (which can have
    another name when the folder was copied in under one, or the name was
    taken)."""
    for folder in folders:
        guess = f'{ws.root}/{default_project_name(folder)}'
        pattern = re.escape(guess) + r'(?![A-Za-z0-9._-])'
        if re.search(pattern, text):
            actual = f'{ws.root}/{ws.project_for(folder)}'
            if actual != guess:
                text = re.sub(pattern, lambda _m, to=actual: to, text)
    return text


def map_command(ws: SandboxWork, command: str) -> str:
    """A shell command, with paths to the chat's folders on the person's
    computer pointed at their copies in the sandbox (copied in first)."""
    folders = chat_folders()
    if not folders or not command:
        return command
    for folder in sorted(folders, key=lambda f: len(str(f.path)), reverse=True):
        host = os.path.abspath(str(folder.path))
        spellings = {host, host.replace('\\', '/')}
        hit = [sp for sp in spellings if sp and sp in command]
        if hit:
            name = ws.project_for(folder)
            for sp in sorted(hit, key=len, reverse=True):
                command = command.replace(sp, f'{ws.root}/{name}')
    return _copy_named(ws, command, folders)


# ---------------------------------------------------------------------------
# Copying a folder in
# ---------------------------------------------------------------------------

def _git_files(folder: Path) -> list[str] | None:
    """Files git would keep (tracked plus new, not ignored), or None when the
    folder isn't in a git repository."""
    git = shutil.which('git')
    if not git:
        return None
    try:
        got = subprocess.run(  # noqa: S603
            [git, '-C', str(folder), 'ls-files', '-co', '--exclude-standard', '-z'],
            capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if got.returncode != 0:
        return None
    return [p for p in got.stdout.decode('utf-8', 'replace').split('\0') if p]


def _walk_files(folder: Path) -> list[str]:
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and d != '.git']
        for name in filenames:
            if name in SKIP_FILES:
                continue
            out.append(os.path.relpath(os.path.join(dirpath, name), folder).replace(os.sep, '/'))
            if len(out) > MAX_COPY_FILES:
                return out
    return out


def _dir_size(path: Path, stop_at: int) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:
                continue
            if total > stop_at:
                return total
    return total


def pack_folder(folder: Path) -> tuple[bytes, int, list[str]]:
    """A tar.gz of the folder for the sandbox: (archive, files, notes).

    In a git repository only the files git keeps go (so ignored ones such as
    .env, node_modules and build output stay on the computer), plus .git
    itself when it isn't huge, so git works in the sandbox. Otherwise
    everything except installed packages and caches. Links are skipped.
    """
    folder = Path(folder)
    notes: list[str] = []
    listed = _git_files(folder)
    git_dir = folder / '.git'
    if listed is None:
        names = _walk_files(folder)
        notes.append('No git here, so every file was copied except installed packages and caches.')
    else:
        names = listed
        notes.append('Files git ignores (like .env and installed packages) stayed on the computer.')
    if len(names) > MAX_COPY_FILES:
        raise SandboxWorkError('too_big', f'The folder has more than {MAX_COPY_FILES:,} files. Copy a smaller '
                               'subfolder in instead.')
    include_git = git_dir.is_dir() and _dir_size(git_dir, MAX_GIT_DIR_BYTES) <= MAX_GIT_DIR_BYTES
    if git_dir.is_dir() and not include_git:
        notes.append('The .git folder is too big to copy, so git history is not in the sandbox.')
    buf = io.BytesIO()
    total = 0
    count = 0
    with tarfile.open(fileobj=buf, mode='w:gz', compresslevel=5) as tar:
        def add(rel: str) -> None:
            nonlocal total, count
            full = folder / rel
            try:
                if full.is_symlink() or not full.is_file():
                    return
                size = full.stat().st_size
            except OSError:
                return
            total += size
            if total > MAX_COPY_BYTES:
                raise SandboxWorkError('too_big', f'The folder is bigger than {MAX_COPY_BYTES // (1024 * 1024)} MB. '
                                       'Copy a smaller subfolder in instead.')
            info = tarfile.TarInfo(rel)
            info.size = size
            try:
                info.mode = 0o755 if os.access(full, os.X_OK) and os.name != 'nt' else 0o644
                info.mtime = int(full.stat().st_mtime)
                with open(full, 'rb') as fh:
                    tar.addfile(info, fh)
            except OSError:
                return
            count += 1

        for rel in names:
            if '..' in PurePosixPath(rel).parts:
                continue
            add(rel)
        project_files = count
        if include_git:
            for dirpath, _dirs, files in os.walk(git_dir):
                for name in files:
                    add(os.path.relpath(os.path.join(dirpath, name), folder).replace(os.sep, '/'))
    return buf.getvalue(), project_files, notes


# ---------------------------------------------------------------------------
# Copying changes back
# ---------------------------------------------------------------------------

def git_blob_id(data: bytes) -> str:
    """The id git gives a file's content (to compare with the baseline)."""
    return hashlib.sha1(b'blob %d\0' % len(data) + data, usedforsecurity=False).hexdigest()


def _clean_rel(raw: str) -> str | None:
    rel = PurePosixPath(str(raw).replace('\\', '/'))
    if rel.is_absolute() or not rel.parts or '..' in rel.parts or rel.parts[0] == '.git':
        return None
    return rel.as_posix()


@dataclass
class CopyBackReport:
    written: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)

    @property
    def applied(self) -> list[str]:
        return self.written + self.deleted


def apply_export(folder: Path, export: dict, overwrite: bool = False) -> CopyBackReport:
    """Write the sandbox's changed files into ``folder`` on this computer.

    A file that changed on the computer since it was copied in is a conflict
    and is left alone unless ``overwrite``. Paths go through the working
    folder rules, so a read only folder (or a path outside) is refused.
    """
    from cognitrix.common import folders as folder_paths
    from cognitrix.common.safe_exec import PathEscapesRoot

    report = CopyBackReport()
    for item in export.get('files') or []:
        rel = _clean_rel(item.get('path', ''))
        if rel is None:
            report.refused.append(str(item.get('path')))
            continue
        try:
            target = folder_paths.resolve_path(str(Path(folder) / rel), write=True)
        except PathEscapesRoot:
            report.refused.append(rel)
            continue
        status = item.get('status')
        base = item.get('base')
        try:
            current = target.read_bytes() if target.is_file() else None
        except OSError:
            current = None
        if status == 'deleted':
            if current is None:
                continue
            if base and git_blob_id(current) != base and not overwrite:
                report.conflicts.append(rel)
                continue
            try:
                target.unlink()
                report.deleted.append(rel)
            except OSError:
                report.refused.append(rel)
            continue
        try:
            data = base64.b64decode(item.get('data') or '')
        except ValueError:
            report.refused.append(rel)
            continue
        if current is not None and current == data:
            report.written.append(rel)  # already the same: counts as synced
            continue
        if not overwrite:
            moved_on = (status == 'added' and current is not None) or (
                status == 'modified' and (current is None or (base and git_blob_id(current) != base)))
            if moved_on:
                report.conflicts.append(rel)
                continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f'.{target.name}.cognitrix-tmp')
            tmp.write_bytes(data)
            if os.name != 'nt' and item.get('executable'):
                os.chmod(tmp, 0o755)
            elif os.name != 'nt' and current is not None:
                try:
                    os.chmod(tmp, target.stat().st_mode & 0o7777)
                except OSError:
                    pass
            os.replace(tmp, target)
            report.written.append(rel)
        except OSError:
            report.refused.append(rel)
    return report


def describe_changes(files: list[dict], limit: int = 40) -> str:
    lines = []
    for f in files[:limit]:
        mark = {'added': 'A', 'deleted': 'D'}.get(f.get('status'), 'M')
        size = 'binary' if f.get('binary') else f"+{f.get('added', 0)} -{f.get('removed', 0)}"
        lines.append(f"{mark} {f.get('path')} ({size})")
    if len(files) > limit:
        lines.append(f'... and {len(files) - limit} more')
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# Coding agent CLIs in the sandbox
# ---------------------------------------------------------------------------

def _call_cognitrix_cli_env(user_id: Any) -> dict[str, str]:
    """Call ``cognitrix_cli_env`` with ``user_id`` while tolerating zero-arg test stubs."""
    try:
        return cognitrix_cli_env(user_id)
    except TypeError:
        return cognitrix_cli_env()


def cli_env(key: str, user_id: Any = None) -> dict[str, str]:
    """The sign-in for a coding agent CLI run in the sandbox: the person's
    plan sign-in when they saved one (common/sandbox_plans.py), else the API
    key variables. Never both: an API key would win over the plan."""
    from cognitrix.common import sandbox_plans

    canonical = _normalize_cli_key(key)
    plan = sandbox_plans.env(user_id, canonical)
    if plan:
        return plan
    from cognitrix.common.key_proxy import HiddenValue
    from cognitrix.providers.saved_keys import env_key, get_saved_key
    env: dict[str, str] = {}
    for provider, var in CLI_KEYS.get(canonical, ()):
        value = env_key(provider) or get_saved_key(provider)
        if not value and provider == 'github':
            value = env_key('copilot') or get_saved_key('copilot')
        if value:
            # The CLI gets a placeholder; the key proxy fills the real key in
            # only for the provider's own API host.
            env[var] = HiddenValue(value, PROVIDER_HOSTS[provider], var)
    if not env and canonical == 'copilot':
        saved = sandbox_env(user_id) if user_id is not None else {}
        for var in ('COPILOT_GITHUB_TOKEN', 'GH_TOKEN', 'GITHUB_TOKEN'):
            val = saved.get(var)
            if val:
                env[var] = val if isinstance(val, HiddenValue) else HiddenValue(str(val), PROVIDER_HOSTS['github'], var)
                break
        if not env:
            direct = os.environ.get('COPILOT_GITHUB_TOKEN', '').strip()
            if direct:
                env['COPILOT_GITHUB_TOKEN'] = HiddenValue(direct, PROVIDER_HOSTS['github'], 'COPILOT_GITHUB_TOKEN')
    if not env and canonical == 'antigravity' and user_id is not None:
        saved = sandbox_env(user_id)
        for var in ('GEMINI_API_KEY', 'GOOGLE_API_KEY'):
            val = saved.get(var)
            if val:
                env['GEMINI_API_KEY'] = (
                    val if isinstance(val, HiddenValue)
                    else HiddenValue(str(val), PROVIDER_HOSTS['google'], 'GEMINI_API_KEY')
                )
                break
    return env


def plan_in_use(key: str, user_id: Any) -> bool:
    """True when ``key`` runs on the person's plan sign-in in the sandbox
    (a saved one that can't be read counts: it never falls back to a key)."""
    from cognitrix.common import sandbox_plans
    return sandbox_plans.has(user_id, _normalize_cli_key(key))


def runs_cognitrix(command: str) -> bool:
    """True when a shell command runs the app's own CLI."""
    return bool(_COGNITRIX_COMMAND.search(command or ''))


def cognitrix_cli_env(user_id: Any = None) -> dict[str, str]:
    """Model keys and saved plan sign-ins for the app's CLI run in the sandbox,
    as hidden values (placeholders there; the key proxy fills the real values
    in only for each provider's approved hosts). Nothing is baked into the image."""
    from cognitrix.common import sandbox_plans
    from cognitrix.common.key_proxy import HiddenValue
    from cognitrix.providers.saved_keys import env_key, get_saved_key

    env: dict[str, str] = {}
    plan_providers: set[str] = set()
    if user_id is not None:
        for cli_key, provider in (('claude', 'anthropic'), ('codex', 'openai')):
            try:
                plan = sandbox_plans.env(user_id, cli_key)
            except sandbox_plans.UnreadableSignIn:
                plan = {}
            if plan:
                env.update(plan)
                plan_providers.add(provider)
    for provider, var in COGNITRIX_CLI_KEYS:
        if provider in plan_providers:
            continue
        try:
            value = env_key(provider) or get_saved_key(provider)
        except Exception:
            value = ''
        if value:
            env[var] = HiddenValue(value, PROVIDER_HOSTS[provider], var)
    if env:
        from cognitrix.providers.saved_keys import SANDBOX_CLI_MARKER
        env[SANDBOX_CLI_MARKER] = '1'  # tells that CLI to take its keys from these
    return env


def pick_cli(which: str, user_id: Any = None) -> str:
    """The CLI to run in the sandbox for 'auto', 'auto:<keys>' or a key:
    the first one the person has a plan sign-in or this engine an API key for."""
    from cognitrix.common import sandbox_plans
    from cognitrix.common.coding_agents import CodingAgentError
    try:
        return _pick_cli(which, user_id)
    except sandbox_plans.UnreadableSignIn as exc:
        # Never fall back to the API key: the person chose their plan.
        raise CodingAgentError(str(exc)) from None


def _pick_cli(which: str, user_id: Any) -> str:
    from cognitrix.common.coding_agents import CLIS, CodingAgentError
    if which == 'auto' or which.startswith('auto:'):
        allowed = (
            [_normalize_cli_key(k) for k in which[5:].split(',') if k.strip()]
            if which.startswith('auto:')
            else list(SANDBOX_CLIS)
        )
        for key in SANDBOX_CLIS:
            if key in allowed and cli_env(key, user_id):
                return key
        names = ', '.join(CLIS[k].label for k in SANDBOX_CLIS if k in allowed)
        raise CodingAgentError(f'No API key or plan sign-in is saved for the coding agents in the sandbox ({names}). '
                               'Add an Anthropic, OpenAI, Google, OpenRouter or GitHub Copilot credential, or sign in '
                               'with your plan, in Settings, Models and keys.')
    canonical = _normalize_cli_key(which)
    if canonical not in SANDBOX_CLIS:
        label = CLIS[canonical].label if canonical in CLIS else which
        raise CodingAgentError(f'{label} is not in the sandbox. Use one of: {", ".join(SANDBOX_CLIS)}.')
    if not cli_env(canonical, user_id):
        if canonical == 'opencode':
            raise CodingAgentError(
                f'{CLIS[canonical].label} in the sandbox needs an Anthropic, OpenAI, Google or OpenRouter API key. '
                'Add one in Settings, Models and keys.'
            )
        if canonical == 'copilot':
            raise CodingAgentError(
                f'{CLIS[canonical].label} in the sandbox needs a GitHub Copilot token (COPILOT_GITHUB_TOKEN). '
                'Add a GitHub key or sandbox environment variable in Settings.'
            )
        provider = PROVIDER_LABELS[CLI_KEYS[canonical][0][0]]
        from cognitrix.common.sandbox_plans import PLAN_SIGNINS
        plan = (f' or a {PLAN_SIGNINS[canonical].label} plan sign-in for the sandbox (Settings, Models and keys, Coding '
                'agent CLIs)' if canonical in PLAN_SIGNINS else '')
        raise CodingAgentError(f'{CLIS[canonical].label} in the sandbox needs {provider} API key{plan}. Add one in '
                               'Settings, Models and keys.')
    return canonical


# ---------------------------------------------------------------------------
# What the agent is told
# ---------------------------------------------------------------------------

def sandbox_prompt(folders: Any, agent_id: Any, user_id: Any = None) -> str:
    from cognitrix.computer.sandbox import desktop_name
    root = f'/home/agent/work/{desktop_name(work_identity(agent_id))}'
    lines = [
        '## Coding in the sandbox',
        "Your shell and file tools (Bash, Read, Write, Edit, Glob, Grep, Coding Agent, Run Tests) work in the "
        "person's sandboxed computer: a Debian Linux container that is yours to use. Nothing you run there can "
        "touch the person's own computer, so commands and file changes there don't ask for approval.",
        f'- Your folder is {root}; commands start there (or where your last cd went). Use Linux paths.',
        *(['- You share this folder with the agent that gave you this job: its files and its copies of the '
           "chat's folders are already there, and it sees what you change. Leave copying changes back to the "
           "person's computer to that agent."]
          if str(work_agent(agent_id)) != str(agent_id) else []),
        '- Installed: Python 3 (pip, venv, uv), Node 22 (npm, pnpm, yarn), git, gcc/make, ripgrep, jq, sqlite3, '
        'Chromium and Firefox. Install more without root: pip install --user, npm install -g, or Go, Rust '
        'and Java into your home folder; installs stay between chats.',
        "- `cognitrix` is this app's own command-line tool (same code as the image; long-term vector memory is "
        "left out). Use it to check a skill (`cognitrix skills --validate SKILL.md`), run a one-off headless agent "
        "(`cognitrix --provider anthropic --model <model> -p \"...\" --no-stream`; add "
        "--dangerously-skip-permissions only for work that should stay inside this sandbox), or run Python "
        "that imports the cognitrix package with `cognitrix-python`. It has its own data in your home folder, "
        "not the person's agents, chats or memories. A command that runs it gets the person's model keys as "
        'placeholders (see below).',
        '- Long or never-ending commands (dev servers, watchers) go in the background: Bash with '
        'run_in_background=true, then Bash Output / Kill Shell.',
        '- Use Run Tests for test suites: it reports passed and failed tests to the person as a card.',
        '- A server you start there is at http://localhost:<port> inside the sandbox; open it in the '
        "sandbox's browser with open_app to check it.",
    ]
    try:
        from cognitrix.tools.utils import current_execution_context
        names = sorted(sandbox_env(user_id if user_id is not None else current_execution_context().user_id))
    except Exception:
        names = []
    if names:
        lines.append('- Environment variables the person set for the sandbox (every command gets them; '
                     "don't print their values): " + ', '.join(names[:60]))
    lines.append('- API keys and tokens with approved sites (coding agent keys, saved sign-ins, some variables) '
                 'arrive as placeholders containing "cgxph". They work as they are: HTTPS requests to the approved '
                 'sites carry the real value, filled in outside the sandbox. Use them normally; don\'t try to '
                 'decode them, and keep the proxy variables (HTTPS_PROXY, SSL_CERT_FILE) as they are.')
    lines.append('- To use a saved sign-in (List Credentials) in a command, pass its name in Bash or Run Tests '
                 '`credentials`: a token arrives as the variable NAME, a username and password as NAME_USERNAME '
                 'and NAME_PASSWORD, only for that command, and the person approves it. Never print them.')
    listed = [f for f in (folders or []) if getattr(f, 'name', '') != 'scratch']
    if listed:
        lines.append("The chat's folders on the person's computer, and where their copies are in the sandbox. A "
                     'folder is copied in automatically the first time you use it (a path on the computer or the '
                     'sandbox path, in a file tool, a working_dir or a command):')
        for f in listed:
            access = '' if getattr(f, 'writable', False) else ' (look only in this turn)'
            lines.append(f'- {f.label}: {f.path}{access} -> {root}/{default_project_name(f)}')
        lines.append(
            'When you finish a task that changed a copied folder, end with Copy Back From Sandbox: the person '
            'reviews the changed files on its approval card before they land on their computer. '
            'Sandbox Changes shows the diff first if you need it.')
    else:
        lines.append('No folders from the person\'s computer are attached to this chat; work in your folder, '
                     'or git clone a repository there.')
    lines.append('If the person explicitly asks you to run code or change files on their own computer ("my '
                 "computer\", \"my laptop\"), call Switch Computer For Code with computer='person' first. Otherwise "
                 'always work in the sandbox.')
    return '\n'.join(lines)
