"""Per-CLI mid-turn steering policies and Antigravity concurrent-steering detection.

Cognitrix steers coding-agent CLIs mid-turn using different mechanisms depending
on what each CLI safely supports:

* ``antigravity-cli`` (``agy >= 1.5.0``): direct concurrent ``session/prompt``
  without ``session/cancel``, preserving running tools and background subagents.
  Older ``agy`` falls back to ``session/cancel`` between tool calls + re-prompt.
* ``copilot-cli``: ACP ``session/cancel`` drops active background subagents, so
  steering defers to the next turn while subagent calls are active, and uses
  ``session/cancel`` + follow-up ``session/prompt`` only between tool calls.
* ``codex``: native ``turn/steer`` RPC, safe while tools are running.
* ``claude-code``: open bidirectional ``stream-json`` stdin; user-invocable
  ``/skill`` slash commands defer to their own turn, while leading filesystem
  paths like ``/home/user/file.py`` are marked ``client_composed=True`` so
  Claude does not misread them as slash commands.
* ``opencode`` and generic ``acp:*`` agents: native steer RPC when
  ``agentCapabilities`` advertises ``steer`` / ``_session/steer`` / ``_meta``
  steer support, else ``session/cancel`` between tool calls + follow-up prompt.

This module is intentionally zero-dependency (Python standard library only) so
``harness.py``, ``harness_rpc.py``, and tests can import it without circular
dependencies.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

__all__ = [
    'AGY_CONCURRENT_STEER_MIN_VERSION',
    'VERSION_PROBE_TIMEOUT',
    'SteeringStrategy',
    'SteeringDecision',
    'parse_semver_tuple',
    'is_agy_concurrent_steer_supported',
    'detect_cli_version',
    'clear_version_cache',
    'classify_leading_slash',
    'has_active_subagent_calls',
    'acp_supports_native_steer',
    'acp_native_steer_method',
    'resolve_steering_policy',
]


class SteeringStrategy(StrEnum):
    """How a mid-turn user message should be delivered to a coding-agent CLI."""

    CONCURRENT_PROMPT = 'concurrent_prompt'
    CANCEL_AND_REPROMPT = 'cancel_and_reprompt'
    NATIVE_STEER_RPC = 'native_steer_rpc'
    STREAM_STDIN = 'stream_stdin'
    DEFER_TO_NEXT_TURN = 'defer_to_next_turn'


@dataclass(frozen=True)
class SteeringDecision:
    """Resolved steering strategy and metadata for a single steering attempt."""

    strategy: SteeringStrategy
    reason: str = ''
    client_composed: bool = False
    allow_while_tools_running: bool = False


# --- Antigravity CLI version parsing & caching ------------------------------

AGY_CONCURRENT_STEER_MIN_VERSION: tuple[int, int, int] = (1, 5, 0)
VERSION_PROBE_TIMEOUT: float = 5.0

_SEMVER_RE = re.compile(r'(?i)(?<![0-9A-Za-z.])v?(\d+)\.(\d+)\.(\d+)(?![0-9]|\.[0-9])')

# Keyed by (realpath, mtime_ns) so in-place upgrades and repointed symlinks
# automatically invalidate the cache.
_VERSION_CACHE: dict[tuple[str, int], str | None] = {}
_VERSION_CACHE_LOCK = threading.Lock()


def parse_semver_tuple(version_str: str | None) -> tuple[int, int, int] | None:
    """Extract a ``(major, minor, patch)`` semver tuple from ``version_str``.

    Handles plain versions (``'1.5.1'``), ``v``-prefixed or prerelease strings
    (``'v1.5.0-rc1'``), and full ``--version`` lines
    (``'antigravity-cli 1.5.2 (abc)'``). Returns ``None`` when no 3-part semver
    token is found.
    """
    if not version_str or not isinstance(version_str, str):
        return None
    match = _SEMVER_RE.search(version_str)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def is_agy_concurrent_steer_supported(version_str: str | None) -> bool:
    """True when ``version_str`` represents Antigravity CLI ``>= 1.5.0``."""
    parsed = parse_semver_tuple(version_str)
    return parsed is not None and parsed >= AGY_CONCURRENT_STEER_MIN_VERSION


def clear_version_cache() -> None:
    """Clear the cached CLI version lookup table."""
    with _VERSION_CACHE_LOCK:
        _VERSION_CACHE.clear()


def _resolve_program(program: str) -> tuple[str | None, dict[str, str] | None]:
    text = (program or '').strip()
    if not text:
        return None, None
    has_sep = os.path.sep in text or (bool(os.path.altsep) and os.path.altsep in text)
    if has_sep:
        return (text, None) if os.path.isfile(text) else (None, None)
    found = shutil.which(text)
    if found:
        return found, None
    # Desktop launches may enrich PATH via cognitrix.common.shell.child_env().
    try:
        from cognitrix.common.shell import child_env

        enriched_env = child_env()
    except Exception:  # noqa: BLE001
        return None, None
    enriched_path = enriched_env.get('PATH')
    found = shutil.which(text, path=enriched_path) if enriched_path else None
    return (found, enriched_env) if found else (None, None)


def _default_probe_env() -> dict[str, str]:
    """Return a clean host environment for ``<cli> --version`` probes."""
    try:
        from cognitrix.common.shell import child_env

        return child_env()
    except Exception:  # noqa: BLE001
        pass
    try:
        from cognitrix.common.encoding import strip_pyinstaller_env

        return strip_pyinstaller_env(dict(os.environ))
    except Exception:  # noqa: BLE001
        return dict(os.environ)


def _probe_cli_version(
    resolved: str,
    timeout: float,
    env: dict[str, str] | None = None,
) -> tuple[str | None, bool]:
    """Run ``<resolved> --version`` with a bounded timeout.

    Returns ``(normalized_version_or_none, cacheable)``. Transient timeouts and
    spawn errors are not cached so a later probe can succeed.
    """
    kwargs: dict[str, Any] = {'env': _default_probe_env() if env is None else env}
    if os.name == 'nt':
        kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    try:
        got = subprocess.run(  # noqa: S603
            [resolved, '--version'],
            capture_output=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        return None, False
    if got.returncode != 0:
        return None, True
    output = (got.stdout + b'\n' + got.stderr).decode('utf-8', 'replace')
    parsed = parse_semver_tuple(output)
    if parsed is None:
        return None, True
    return f'{parsed[0]}.{parsed[1]}.{parsed[2]}', True


def detect_cli_version(program: str, *, timeout: float = VERSION_PROBE_TIMEOUT) -> str | None:
    """Return the detected ``X.Y.Z`` version string for ``program``, or ``None``.

    Results are cached in memory by ``(realpath, mtime_ns)`` so upgrading the
    binary or repointing a symlink invalidates the cache automatically.
    """
    resolved, env = _resolve_program(program)
    if not resolved:
        return None
    try:
        real = os.path.realpath(resolved)
        mtime_ns = os.stat(real).st_mtime_ns
    except OSError:
        return None
    cache_key = (real, mtime_ns)
    with _VERSION_CACHE_LOCK:
        if cache_key in _VERSION_CACHE:
            return _VERSION_CACHE[cache_key]
    version, cacheable = _probe_cli_version(resolved, timeout, env=env)
    if cacheable:
        with _VERSION_CACHE_LOCK:
            stale = [k for k in _VERSION_CACHE if k[0] == real and k != cache_key]
            for k in stale:
                _VERSION_CACHE.pop(k, None)
            _VERSION_CACHE[cache_key] = version
    return version


# --- Slash-command vs filesystem path disambiguation ------------------------

_COMMON_ROOT_PATHS = frozenset({
    'tmp', 'etc', 'home', 'var', 'usr', 'users', 'opt',
    'bin', 'sbin', 'lib', 'lib64', 'proc', 'sys', 'dev',
    'mnt', 'media', 'srv', 'boot', 'volumes', 'applications', 'private',
})
_SLASH_COMMAND_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_-]*(?::[A-Za-z][A-Za-z0-9_-]*)*$')
_ROOT_FILENAME_RE = re.compile(r'^(?:\.[A-Za-z0-9_.-]+|[A-Za-z0-9_-]+(?:\.[A-Za-z][A-Za-z0-9_-]{0,9})+)$')


def classify_leading_slash(text: str) -> Literal['none', 'slash_command', 'path']:
    """Classify whether ``text`` starts with a slash command, a path, or neither.

    * ``'slash_command'``: leading ``/`` followed by a single command token
      (e.g. ``'/compact'``, ``'/plan fix auth'``, ``'/review'``,
      ``'/plugin:cmd'``) without further ``/`` path segments and not matching a
      common filesystem root path (``/tmp``, ``/etc``, ``/home``, ``/var``,
      ``/usr``, ``/Users``, ``/opt``, ...).
    * ``'path'``: leading filesystem path (e.g. ``'/home/user/file.py'``,
      ``'/tmp/out.log'``, ``'/Users/amos/app.ts'``, ``'/tmp'``, ``'/.env'``).
    * ``'none'``: empty, whitespace, plain text, bare ``'/'``, ``'//'``
      comments, or non-command tokens.
    """
    if not text or not isinstance(text, str):
        return 'none'
    stripped = text.lstrip()
    if not stripped.startswith('/') or stripped.startswith('//'):
        return 'none'
    first_token = stripped.split(None, 1)[0]
    segment = first_token[1:]
    if not segment:
        return 'none'
    if '/' in segment:
        return 'path'
    if segment.lower() in _COMMON_ROOT_PATHS:
        return 'path'
    if _ROOT_FILENAME_RE.match(segment):
        return 'path'
    if _SLASH_COMMAND_RE.match(segment):
        return 'slash_command'
    return 'none'


# --- ACP subagent detection -------------------------------------------------

_TERMINAL_CALL_STATUSES = frozenset({'completed', 'failed', 'done', 'error', 'cancelled', 'canceled'})
_NON_SUBAGENT_KINDS = frozenset({'read', 'edit', 'delete', 'move', 'search', 'execute', 'fetch', 'think'})
_SUBAGENT_KINDS = frozenset({
    'subagent', 'sub_agent', 'sub-agent', 'agent', 'task',
    'delegate', 'delegation', 'collab', 'spawn_agent',
})
_SUBAGENT_EXACT_NAMES = frozenset({
    'task', 'agent', 'subagent', 'sub_agent', 'delegate', 'delegation',
    'spawn_agent', 'invoke_subagent', 'invoke_agent', 'call_agent', 'run_agent',
    'run_subagent', 'launch_agent', 'launch_subagent', 'start_agent', 'start_subagent',
    'create_subagent', 'send_agent', 'message_agent', 'wait_agent', 'wait_for_agent',
    'collab_agent', 'collab_tool_call', 'collab_agent_tool_call',
    'agent_task', 'task_agent', 'background_agent', 'background_task',
    'delegate_task', 'run_task', 'dispatch_agent', 'dispatch_subagent',
})
_SUBAGENT_TITLE_RE = re.compile(
    r'(?i)(?:'
    r'^(?:sub[-_\s]?agent|task|agent|delegat(?:e|ing|ion)|'
    r'(?:spawn|invoke|launch|start|run|dispatch|call)(?:ing)?\s+(?:sub[-_\s]?agent|agent|task)|'
    r'background\s+(?:sub[-_\s]?agent|agent|task))\b(?!\.\w)'
    r'|(?<![/\\])\b(?:sub[-_\s]?agent|delegat(?:e|ing|ion))\b(?!\.\w)'
    r')'
)
_SUBAGENT_RAW_KEYS = frozenset({
    'subagent_type', 'subagenttype', 'subagent', 'sub_agent',
    'agent_type', 'agenttype', 'agent_name', 'agentname',
    'delegate_to', 'delegateto', 'delegated_agent', 'delegatedagent',
    'receiver_thread_ids', 'receiverthreadids',
})
_SUBAGENT_AGENT_CONTEXT_KEYS = frozenset({'prompt', 'task', 'description', 'instructions', 'mode', 'role'})


def _parse_raw_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _is_subagent_name(name: str) -> bool:
    if not name:
        return False
    low = name.strip().lower()
    if not low:
        return False
    # Check both the full identifier and the leaf segment after MCP/namespace delimiters.
    candidates = {low}
    for sep in ('__', ':', '/', '.'):
        if sep in low:
            candidates.add(low.rsplit(sep, 1)[-1])
    for candidate in candidates:
        norm = candidate.replace('-', '_').replace(' ', '_')
        if norm in _SUBAGENT_EXACT_NAMES:
            return True
        if 'subagent' in norm or 'sub_agent' in norm or 'delegate' in norm:
            return True
    return False


def _is_subagent_call(call: Any) -> bool:
    if not isinstance(call, dict):
        return False
    status = str(call.get('status') or '').strip().lower()
    if status in _TERMINAL_CALL_STATUSES:
        return False
    kind = str(call.get('kind') or '').strip().lower()
    if kind in _NON_SUBAGENT_KINDS:
        return False
    if kind in _SUBAGENT_KINDS or any(tok in kind for tok in ('subagent', 'sub_agent', 'sub-agent', 'delegate')):
        return True
    name = str(call.get('name') or '').strip()
    if _is_subagent_name(name):
        return True
    title = str(call.get('title') or '').strip()
    if title and _SUBAGENT_TITLE_RE.search(title):
        return True
    raw = _parse_raw_dict(call.get('raw') if call.get('raw') is not None else call.get('rawInput'))
    if raw:
        low_raw = {str(k).strip().lower(): v for k, v in raw.items()}
        for key in _SUBAGENT_RAW_KEYS:
            if low_raw.get(key):
                return True
        if isinstance(low_raw.get('agent'), str) and low_raw['agent'].strip():
            if any(low_raw.get(k) for k in _SUBAGENT_AGENT_CONTEXT_KEYS):
                return True
        for meta_key in ('tool', 'toolname', 'tool_name', 'type', 'kind'):
            val = low_raw.get(meta_key)
            if isinstance(val, str) and (_is_subagent_name(val) or val.strip().lower() in _SUBAGENT_KINDS):
                return True
    return False


def has_active_subagent_calls(open_calls: dict[str, dict[str, Any]] | None) -> bool:
    """Return True if any active ACP call in ``open_calls`` is a subagent/task/delegate call."""
    if not open_calls or not isinstance(open_calls, dict):
        return False
    return any(_is_subagent_call(call) for call in open_calls.values())


# --- ACP capability inspection ----------------------------------------------

_STEER_CAPABILITY_KEYS = ('steer', '_session/steer', 'session/steer')
_STEER_METHOD_NAMES = frozenset({'_session/steer', 'session/steer'})


def _capability_enabled(value: Any) -> bool:
    if value is None or value is False:
        return False
    if value is True:
        return True
    if isinstance(value, dict):
        # ACP advertises capabilities with empty objects (e.g. ``{"steer": {}}``)
        # as well as ``{"enabled": true}``; honor explicit false opt-outs.
        if value.get('enabled') is False or value.get('supported') is False:
            return False
        return True
    if isinstance(value, str):
        return value.strip().lower() not in ('', 'false', '0', 'no', 'off')
    return bool(value)


def _iter_acp_capability_roots(acp_capabilities: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(acp_capabilities, dict) or not acp_capabilities:
        return []
    roots: list[dict[str, Any]] = [acp_capabilities]
    for top_key in ('agentCapabilities', 'capabilities'):
        top = acp_capabilities.get(top_key)
        if isinstance(top, dict):
            roots.append(top)
    for root in list(roots):
        for sub_key in ('sessionCapabilities', 'session', 'experimental'):
            sub = root.get(sub_key)
            if isinstance(sub, dict):
                roots.append(sub)
    return roots


def _collect_steer_signals(acp_capabilities: dict[str, Any] | None) -> tuple[bool, bool]:
    """Return ``(has_standard_steer, has_underscore_steer)`` from ACP capabilities."""
    has_standard = False
    has_underscore = False
    for root in _iter_acp_capability_roots(acp_capabilities):
        containers: list[Any] = [root]
        meta = root.get('_meta')
        if isinstance(meta, dict):
            containers.append(meta)
            containers.extend(meta.values())
        for mapping in containers:
            if not isinstance(mapping, dict):
                continue
            if ('steer' in mapping and _capability_enabled(mapping['steer'])) or (
                'session/steer' in mapping and _capability_enabled(mapping['session/steer'])
            ):
                has_standard = True
            if '_session/steer' in mapping and _capability_enabled(mapping['_session/steer']):
                has_underscore = True
        for list_key in ('methods', 'extensions'):
            entries = root.get(list_key)
            if isinstance(entries, (list, tuple, set, frozenset)):
                for item in entries:
                    if item == 'session/steer':
                        has_standard = True
                    elif item == '_session/steer':
                        has_underscore = True
    return has_standard, has_underscore


def acp_supports_native_steer(acp_capabilities: dict[str, Any] | None) -> bool:
    """True when ACP ``agentCapabilities`` / ``capabilities`` (or ``initialize`` result) advertises native steer."""
    has_standard, has_underscore = _collect_steer_signals(acp_capabilities)
    return has_standard or has_underscore


def acp_native_steer_method(acp_capabilities: dict[str, Any] | None) -> str:
    """Return the native ACP steer RPC method name advertised by ``acp_capabilities``.

    Returns ``'_session/steer'`` when only ``'_session/steer'`` is advertised,
    otherwise ``'session/steer'``.
    """
    has_standard, has_underscore = _collect_steer_signals(acp_capabilities)
    if has_underscore and not has_standard:
        return '_session/steer'
    return 'session/steer'


# --- Main policy resolver ---------------------------------------------------

_KEY_ALIASES = {
    'agy': 'antigravity-cli',
    'antigravity': 'antigravity-cli',
    'copilot': 'copilot-cli',
}


def _normalize_key(key: str) -> str:
    norm = (key or '').strip().lower()
    return _KEY_ALIASES.get(norm, norm)


def resolve_steering_policy(
    key: str,
    *,
    text: str = '',
    version: str | None = None,
    has_active_tools: bool = False,
    has_active_subagents: bool = False,
    acp_capabilities: dict[str, Any] | None = None,
) -> SteeringDecision:
    """Resolve the mid-turn steering policy for CLI ``key`` given current turn state."""
    norm = _normalize_key(key)

    if norm == 'antigravity-cli':
        if is_agy_concurrent_steer_supported(version):
            return SteeringDecision(
                strategy=SteeringStrategy.CONCURRENT_PROMPT,
                reason='Antigravity CLI >= 1.5.0 supports direct concurrent session/prompt steering',
                allow_while_tools_running=True,
            )
        if has_active_tools or has_active_subagents:
            return SteeringDecision(
                strategy=SteeringStrategy.DEFER_TO_NEXT_TURN,
                reason='Antigravity CLI < 1.5.0 requires waiting for active tools before session/cancel',
                allow_while_tools_running=False,
            )
        return SteeringDecision(
            strategy=SteeringStrategy.CANCEL_AND_REPROMPT,
            reason='Antigravity CLI < 1.5.0 falls back to session/cancel and follow-up session/prompt',
            allow_while_tools_running=False,
        )

    if norm == 'copilot-cli':
        if has_active_subagents:
            return SteeringDecision(
                strategy=SteeringStrategy.DEFER_TO_NEXT_TURN,
                reason='Avoid dropping Copilot CLI background subagents on session/cancel',
                allow_while_tools_running=False,
            )
        if has_active_tools:
            return SteeringDecision(
                strategy=SteeringStrategy.DEFER_TO_NEXT_TURN,
                reason='Copilot CLI ACP waits for active tool calls to finish before session/cancel',
                allow_while_tools_running=False,
            )
        return SteeringDecision(
            strategy=SteeringStrategy.CANCEL_AND_REPROMPT,
            reason='Copilot CLI ACP steers between tool calls via session/cancel and follow-up session/prompt',
            allow_while_tools_running=False,
        )

    if norm == 'codex':
        return SteeringDecision(
            strategy=SteeringStrategy.NATIVE_STEER_RPC,
            reason='Codex supports mid-turn turn/steer RPC while tools are running',
            allow_while_tools_running=True,
        )

    if norm == 'claude-code':
        slash = classify_leading_slash(text)
        if slash == 'slash_command':
            return SteeringDecision(
                strategy=SteeringStrategy.DEFER_TO_NEXT_TURN,
                reason='Claude Code holds user-invocable slash commands for their own turn',
                client_composed=False,
                allow_while_tools_running=False,
            )
        if slash == 'path':
            return SteeringDecision(
                strategy=SteeringStrategy.STREAM_STDIN,
                reason='Leading filesystem path marked client-composed so Claude Code does not read it as a slash command',
                client_composed=True,
                allow_while_tools_running=True,
            )
        return SteeringDecision(
            strategy=SteeringStrategy.STREAM_STDIN,
            reason='Claude Code accepts mid-turn steering over open stream-json stdin',
            client_composed=False,
            allow_while_tools_running=True,
        )

    if norm == 'opencode' or norm == 'acp' or norm.startswith('acp:'):
        if acp_supports_native_steer(acp_capabilities):
            return SteeringDecision(
                strategy=SteeringStrategy.NATIVE_STEER_RPC,
                reason=f'{norm} advertises native ACP steer capability',
                allow_while_tools_running=True,
            )
        if has_active_tools or has_active_subagents:
            return SteeringDecision(
                strategy=SteeringStrategy.DEFER_TO_NEXT_TURN,
                reason=f'{norm} requires waiting for active tools before session/cancel',
                allow_while_tools_running=False,
            )
        return SteeringDecision(
            strategy=SteeringStrategy.CANCEL_AND_REPROMPT,
            reason=f'{norm} falls back to session/cancel and follow-up session/prompt',
            allow_while_tools_running=False,
        )

    return SteeringDecision(
        strategy=SteeringStrategy.DEFER_TO_NEXT_TURN,
        reason=f'Unknown CLI steering policy for {key!r}; deferring until turn finishes',
        allow_while_tools_running=False,
    )
