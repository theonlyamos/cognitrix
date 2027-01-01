"""Isolated, strictly tool-free background summarization policy for CLI harnesses.

Cognitrix only allows a coding-agent CLI to run background history compaction or
other untrusted one-shot background prompts when the CLI has a **verified,
strict, tool-free** flag combination that disables file reads, file writes,
shell execution, web fetch, external plugins/hooks, session persistence, and
user-configured MCP servers.

Audit results against installed CLIs (2026-12-29):

- ``claude-code`` (VERIFIED): ``claude -p --output-format stream-json --verbose
  --permission-mode plan --tools "" --strict-mcp-config --setting-sources ""
  --no-session-persistence --disable-slash-commands`` disables built-in tools
  (``--tools ""`` explicitly documented as none), ignores user/project settings
  and hooks, ignores external MCP configs, disables slash commands/skills, and
  does not persist sessions.
- ``opencode`` (VERIFIED): ``opencode run --format json --pure --dir <tmp>``
  with ``OPENCODE_CONFIG_CONTENT`` denying ``*``, ``edit``, ``bash``,
  ``webfetch``, and ``external_directory`` runs without external plugins
  (``--pure``) and denies every tool permission in an empty throwaway directory.
- ``codex`` (EXCLUDED): ``codex exec --help`` provides no flag disabling
  built-in tools or shell execution; ``--sandbox read-only`` still allows
  running shell commands and reading host files such as ``~/.ssh`` or ``.env``.
- ``copilot-cli`` (EXCLUDED): ``copilot --help`` and ``copilot help
  permissions|mcp|config|hooks|sessions`` provide no documented empty-tool
  sentinel for ``--available-tools``, no ``--strict-mcp-config`` flag to disable
  user MCP servers in ``~/.copilot/mcp-config.json``, no flag to disable user
  hooks (``~/.copilot/hooks/``) or installed plugins, and no
  ``--no-session-persistence`` flag (persists to ``~/.copilot/session-state/``).
- ``antigravity-cli`` (EXCLUDED): ``agy --help`` exposes no ``--tools``,
  ``--disallowed-tools``, ``--strict-mcp-config``, or
  ``--no-session-persistence`` flag, and ``--mode plan`` still allows file
  reads and does not disable user MCP servers or plugins.
"""

from __future__ import annotations

import json
from typing import Any

__all__ = (
    'BACKGROUND_SUMMARY_HARNESSES',
    'STRICT_TOOL_FREE_HARNESSES',
    'HEADLESS_HARNESSES',
    'UNSAFE_SUMMARY_REASONS',
    'can_background_summarize',
    'can_complete_headless',
    'build_background_summary_command',
    'build_headless_command',
    'summary_surface_matrix',
)

BACKGROUND_SUMMARY_HARNESSES: frozenset[str] = frozenset({'claude-code', 'opencode'})
"""CLIs that support a verified strict tool-free headless background summary
for CLI-only users when no separate API key is configured."""

STRICT_TOOL_FREE_HARNESSES: frozenset[str] = BACKGROUND_SUMMARY_HARNESSES
"""Harnesses with CLI-enforced zero-tool, no-MCP, no-persistence isolation flags
(``claude-code`` and ``opencode``). Preferred first when ``strict_tool_free=True``
or when processing untrusted content."""

HEADLESS_HARNESSES: frozenset[str] = frozenset({
    'claude-code',
    'codex',
    'copilot-cli',
    'opencode',
    'antigravity-cli',
})
"""All built-in CLI harnesses supported by ``harness.complete_headless()``."""

UNSAFE_SUMMARY_REASONS: dict[str, str] = {
    'codex': (
        'Codex CLI has no verified tool-free mode for untrusted chat compaction: '
        '`codex exec --sandbox read-only` still permits shell execution and reading '
        'host files (such as ~/.ssh or .env); falling back to the API summarizer.'
    ),
    'copilot-cli': (
        'GitHub Copilot CLI has no verified strict tool-free mode: `--available-tools` '
        'has no documented empty-tool sentinel, there is no `--strict-mcp-config` flag '
        'to block user MCP servers in ~/.copilot/mcp-config.json, no flag to disable '
        'user hooks (~/.copilot/hooks/) or installed plugins, and no '
        '`--no-session-persistence` flag; falling back to the API summarizer.'
    ),
    'antigravity-cli': (
        'Antigravity CLI (`agy`) has no verified strict tool-free mode: `agy --help` '
        'provides no `--tools`, `--disallowed-tools`, `--strict-mcp-config`, or '
        '`--no-session-persistence` flag, and `--mode plan` still allows file reads '
        'and user MCP servers/plugins; falling back to the API summarizer.'
    ),
}
"""Explicit audit reasons for registered CLI harnesses excluded from
``BACKGROUND_SUMMARY_HARNESSES``."""

_VERIFIED_ISOLATION_FLAGS: dict[str, tuple[str, ...]] = {
    'claude-code': (
        '--permission-mode plan',
        '--tools ""',
        '--strict-mcp-config',
        '--setting-sources ""',
        '--no-session-persistence',
        '--disable-slash-commands',
    ),
    'opencode': (
        'run --format json --pure --dir <tmp>',
        'OPENCODE_CONFIG_CONTENT(permission: *=deny, edit=deny, bash=deny, webfetch=deny, external_directory=deny)',
    ),
}

_HARNESS_TO_CODING_AGENT: dict[str, str] = {
    'claude-code': 'claude',
    'codex': 'codex',
    'copilot-cli': 'copilot',
    'opencode': 'opencode',
    'antigravity-cli': 'antigravity',
}


def _normalize_key(provider: str | None) -> str:
    raw = (provider or '').strip().lower()
    if not raw:
        return ''
    from cognitrix.providers import harness

    return harness.HARNESS_ALIASES.get(raw, raw)


def can_background_summarize(provider: str | None) -> tuple[bool, str]:
    """Return ``(usable, program_or_reason)`` for isolated CLI summarization."""
    key = _normalize_key(provider)
    if key in UNSAFE_SUMMARY_REASONS:
        return False, UNSAFE_SUMMARY_REASONS[key]
    if key not in BACKGROUND_SUMMARY_HARNESSES:
        return False, f'{key or "This provider"} does not support background CLI summarization.'

    from cognitrix.providers import harness
    from cognitrix.tools.utils import (
        HostProcessMode,
        caller_host_process_mode,
        signed_in_host_process_mode,
    )

    label = harness.HARNESSES[key].label
    if signed_in_host_process_mode() == HostProcessMode.DENY:
        return False, f'{label} runs only in the desktop app, not on this server.'
    if caller_host_process_mode() == HostProcessMode.DENY:
        return False, f'{label} is not permitted for this caller.'
    program = harness.find_program(key)
    if not program:
        return False, f'{label} is not installed on this computer.'
    return True, program


def build_background_summary_command(
    key: str,
    program: str,
    *,
    model: str,
    cwd: str,
) -> tuple[list[str], dict[str, str]] | None:
    """Build a strictly isolated, non-interactive, tool-free CLI command for
    background history compaction, or ``None`` when the harness has no verified
    strict tool-free mode (any key in ``UNSAFE_SUMMARY_REASONS``).

    Always reads its prompt from stdin and runs inside an empty throwaway
    ``cwd`` with no MCP bridge, no user/project settings hooks, and no session
    persistence.
    """
    canonical = _normalize_key(key)
    if canonical in UNSAFE_SUMMARY_REASONS:
        return None
    if canonical == 'claude-code':
        argv = [
            program, '-p',
            '--output-format', 'stream-json',
            '--verbose',
            '--permission-mode', 'plan',
            '--tools', '',
            '--strict-mcp-config',
            '--setting-sources', '',
            '--no-session-persistence',
            '--disable-slash-commands',
        ]
        if model:
            argv += ['--model', model]
        return argv, {}
    if canonical == 'opencode':
        config = {
            'permission': {
                '*': 'deny',
                'edit': 'deny',
                'bash': 'deny',
                'webfetch': 'deny',
                'external_directory': 'deny',
            },
        }
        argv = [program, 'run', '--format', 'json', '--pure', '--dir', cwd]
        if model:
            argv += ['-m', model]
        return argv, {'OPENCODE_CONFIG_CONTENT': json.dumps(config)}

    from cognitrix.providers.harness import HarnessError

    raise HarnessError(f'{key!r} does not support isolated background summarization.')


def can_complete_headless(
    provider: str | None,
    *,
    strict_tool_free: bool = False,
) -> tuple[bool, str]:
    """Return ``(usable, program_or_reason)`` for headless one-shot CLI completion.

    When ``strict_tool_free=True``, only harnesses in
    ``STRICT_TOOL_FREE_HARNESSES`` (``claude-code``, ``opencode``) are accepted.
    When ``strict_tool_free=False``, built-in ``HEADLESS_HARNESSES`` and enabled,
    installed custom ``acp:*`` harnesses are accepted.
    """
    key = _normalize_key(provider)
    if strict_tool_free:
        return can_background_summarize(key)

    from cognitrix.providers import acp_registry, harness
    from cognitrix.tools.utils import (
        HostProcessMode,
        caller_host_process_mode,
        signed_in_host_process_mode,
    )

    if key in HEADLESS_HARNESSES:
        label = harness.HARNESSES[key].label
    elif acp_registry.is_custom_acp_provider(key):
        spec = acp_registry.get_custom_harness(key)
        if spec is None or not spec.enabled:
            return False, f'{key} is not registered or is disabled.'
        label = spec.label
    else:
        return False, f'{key or "This provider"} does not support headless CLI completion.'

    if signed_in_host_process_mode() == HostProcessMode.DENY:
        return False, f'{label} runs only on trusted local/single-user hosts, not on this server.'
    if caller_host_process_mode() == HostProcessMode.DENY:
        return False, f'{label} is not permitted for this caller.'
    program = harness.find_program(key)
    if not program:
        return False, f'{label} is not installed on this computer.'
    return True, program


def build_headless_command(
    key: str,
    program: str,
    *,
    model: str = '',
    cwd: str = '',
    image_paths: list[str] | tuple[str, ...] = (),
    stream_input: bool = False,
    include_partial: bool = False,
) -> tuple[list[str], dict[str, str]]:
    """Build an isolated, non-interactive, zero-MCP, tool-restricted CLI command
    for one-shot headless completion across all 5 built-in harnesses.

    Always targets the empty throwaway ``cwd`` with no MCP bridge and no
    workspace mount. Harnesses in ``STRICT_TOOL_FREE_HARNESSES`` disable all
    built-in tools and user configs at the CLI layer; the other 3 use their
    strongest verified read-only/sandbox/non-interactive flags.
    """
    canonical = _normalize_key(key)
    images = [str(p) for p in (image_paths or ()) if str(p)]

    if canonical == 'claude-code':
        argv = [
            program, '-p',
            '--output-format', 'stream-json',
            '--verbose',
            '--permission-mode', 'plan',
            '--tools', '',
            '--strict-mcp-config',
            '--setting-sources', '',
            '--no-session-persistence',
            '--disable-slash-commands',
        ]
        if include_partial:
            argv += ['--include-partial-messages']
        if stream_input:
            argv += ['--input-format', 'stream-json']
        if model:
            argv += ['--model', model]
        return argv, {}

    if canonical == 'opencode':
        config = {
            'permission': {
                '*': 'deny',
                'edit': 'deny',
                'bash': 'deny',
                'webfetch': 'deny',
                'external_directory': 'deny',
            },
            'mcp': {},
        }
        argv = [program, 'run', '--format', 'json', '--pure']
        if cwd:
            argv += ['--dir', cwd]
        if model:
            argv += ['-m', model]
        for img in images:
            argv += ['-f', img]
        return argv, {'OPENCODE_CONFIG_CONTENT': json.dumps(config)}

    if canonical == 'codex':
        argv = [
            program, 'exec',
            '--json',
            '--skip-git-repo-check',
            '--sandbox', 'read-only',
            '--ephemeral',
            '--ignore-user-config',
            '--ignore-rules',
            '--color', 'never',
        ]
        if cwd:
            argv += ['-C', cwd]
        if model:
            argv += ['-m', model]
        for img in images:
            argv += ['-i', img]
        argv.append('-')
        return argv, {}

    if canonical == 'copilot-cli':
        argv = [
            program,
            '--output-format', 'json',
            '--no-color',
            '--no-ask-user',
            '--no-auto-update',
            '--no-custom-instructions',
            '--disable-builtin-mcps',
            '--disallow-temp-dir',
            '--mode', 'plan',
            '--deny-tool', 'shell',
            '--deny-tool', 'write',
        ]
        if cwd:
            argv += ['-C', cwd]
        if model:
            argv += ['--model', model]
        for img in images:
            argv += ['--attachment', img]
        return argv, {}

    if canonical == 'antigravity-cli':
        argv = [
            program,
            '--input-format', 'stream-json',
            '--output-format', 'stream-json',
            '--mode', 'plan',
            '--disable-slash-commands',
            '--sandbox',
        ]
        if model:
            argv += ['--model', model]
        return argv, {}

    from cognitrix.providers.harness import HarnessError

    raise HarnessError(f'{key!r} does not support headless CLI completion.')


def summary_surface_matrix() -> dict[str, dict[str, Any]]:
    """Return the per-harness surface coverage matrix across ``HARNESSES``,
    ``coding_agents.CLIS``, and isolated background summarization."""
    from cognitrix.common import coding_agents
    from cognitrix.providers import harness

    matrix: dict[str, dict[str, Any]] = {}
    for key, spec in harness.HARNESSES.items():
        coding_agent_key = _HARNESS_TO_CODING_AGENT.get(key)
        supported = key in BACKGROUND_SUMMARY_HARNESSES
        matrix[key] = {
            'harness': key,
            'label': spec.label,
            'program': spec.program,
            'coding_agent_key': coding_agent_key,
            'in_coding_agent': bool(coding_agent_key and coding_agent_key in coding_agents.CLIS),
            'background_summary_supported': supported,
            'tool_free_verified': supported,
            'isolation_flags': list(_VERIFIED_ISOLATION_FLAGS.get(key, ())),
            'reason': '' if supported else UNSAFE_SUMMARY_REASONS.get(key, ''),
        }
    return matrix
