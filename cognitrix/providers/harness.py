"""Run an agent on a coding agent CLI that is already signed in on this computer.

Claude Code, Codex, Gemini CLI, GitHub Copilot CLI, OpenCode and the
Antigravity CLI (``agy``) each come with their maker's sign-in, so they run on
the person's own plan (Claude Pro/Max, ChatGPT Plus/Pro, Google AI, Copilot)
or key. Tools like T3 Code,
Enjoy and Happy work this way: they start the vendor's own, unmodified CLI
and read its machine-readable output. Anthropic's terms say so in as many
words: a person signing in to the unmodified Claude Code binary with their
own subscription is allowed, while handing that sign-in to another app is
not. So Cognitrix never touches these logins; it only starts the CLI.

An agent whose provider is one of ``HARNESSES`` sends each chat turn to the
CLI instead of a model API:

* The CLI runs in the chat's primary working folder, with the agent's
  permission level (read only, edit files, or full) mapped to the CLI's own
  permission flags. It does its own tool work (reading, editing, commands).
* The first turn starts a CLI session with the chat so far; later turns
  resume that session and send only the new message. The mapping lives in
  ``<data folder>/harness_sessions.json``.
* The agent's instructions go into the CLI's own system prompt where it
  adds to its own headlessly (``SYSTEM_PROMPT_HARNESSES``); the other CLIs
  get them in the first message of their session. The CLIs keep the prompt a
  session started with when it resumes, so an edited prompt starts a new CLI
  session that gets the chat so far (``prompt_digest`` in the mapping).
* Text streams into the chat; what the CLI does (commands, edits) shows as
  the reply's reasoning, so the answer stays clean.

The CLIs start other programs on this computer, so this only works where
the shell does: the desktop app and the command line, not a shared server.

Everything the person types goes in on stdin, never on the command line
(npm installs these CLIs as ``.cmd`` files on Windows, run through cmd.exe).
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cognitrix.errors import ExecutionControlError
from cognitrix.providers import harness_rpc, harness_tools
from cognitrix.providers.harness_bridge import Bridge, lendable
from cognitrix.utils.llm_response import LLMResponse

logger = logging.getLogger('cognitrix.log')

MODES = ('read_only', 'ask', 'edit', 'full')
ASK_HARNESSES = frozenset({'claude-code', 'codex', 'gemini-cli', 'copilot-cli', 'opencode', 'antigravity-cli'})
"""CLIs that can hand their permission prompts to Cognitrix ('ask' mode).
Claude Code through --permission-prompt-tool; the others run in their protocol
mode for an 'ask' turn (harness_rpc.py: Codex app-server, the rest ACP)."""
PROMPT_TOOL_HARNESSES = frozenset({'claude-code'})
"""'ask' mode through the lent MCP server's approve tool."""
DEFAULT_MODE = 'edit'
TURN_TIMEOUT = 60 * 60
MAX_TRANSCRIPT_CHARS = 60_000
PLACEHOLDER_KEY = 'signed-in-cli'
"""Stands in for an API key in agent configs: the CLI signs itself in."""
WHOLE_MESSAGES = frozenset({'codex', 'opencode'})
"""CLIs that send whole messages, not deltas: the last one is the answer."""
SYSTEM_PROMPT_HARNESSES = frozenset({'claude-code', 'opencode'})
"""CLIs that add the agent's instructions to their own system prompt, from a
file: Claude Code (--append-system-prompt-file) and OpenCode (an
``instructions`` file in its config). Codex's developer_instructions would
replace the person's own, and has to go on the command line; Gemini CLI can
only replace its whole prompt; Copilot CLI and Antigravity have no option.
Those get the instructions in the first message of the session."""
PROMPT_DIR = 'cli-prompts'
PROMPT_FILE_DAYS = 7
"""Prompt files unused this long are removed."""
FAST_HARNESSES = frozenset({'claude-code', 'codex'})
"""CLIs with a fast mode Cognitrix can turn on for a run. Claude Code takes
``{"fastMode": true}`` in ``--settings`` (Opus and Fable models, billed as
extra usage); Codex takes ``service_tier=fast`` (GPT-6.x when signed in with
ChatGPT, uses the plan faster). Gemini CLI, Copilot CLI and OpenCode have
none, and the Antigravity CLI removed its /fast in 1.1.0."""
FAST_SETTINGS_NAME = 'claude-code-fast.json'
"""Claude Code's --settings file for fast mode, in the data folder. A file,
not inline JSON: quotes don't survive the .cmd wrappers on Windows."""
NO_TOOL_HARNESSES: frozenset[str] = frozenset()
"""CLIs that can't be handed the agent's Cognitrix tools for one run."""
AGY_TOOLS_DIR_PREFIX = '.agy-tools-'
"""Antigravity CLI reads MCP servers only from ~/.gemini/config/mcp_config.json
or <workspace>/.agents/mcp_config.json, with no flag or variable for another
file. Rather than touch the person's own config or project, each turn gets a
private folder in the data folder holding just .agents/mcp_config.json, added
to agy's workspace with --add-dir and deleted after the turn."""


@dataclass
class TurnInfo:
    """What the chat turn knows that a model call doesn't: set by the session."""
    session_id: str | None
    folders: tuple[Any, ...]
    host_process_mode: Any
    tools: tuple[dict[str, Any], ...] = ()
    """The agent's own tools (model-call format) to lend the CLI over MCP."""
    call_tool: Any = None
    """async (tool name, arguments) -> (text, worked?), run through the agent's usual checks."""
    approve: Any = None
    """async (the CLI's tool name, its input) -> (allowed?, why not): asks the person."""
    show_tool: Any = None
    """async (card update) -> None: shows a call the CLI made itself as a tool card
    (harness_tools.call's shape, with a chat-wide id). None: no cards here."""


turn: contextvars.ContextVar[TurnInfo | None] = contextvars.ContextVar('harness_turn', default=None)


class HarnessError(RuntimeError):
    pass


@dataclass(frozen=True)
class Harness:
    key: str
    label: str
    program: str
    install_hint: str
    models: tuple[str, ...]
    """Suggestions for the model picker; '' (the CLI's own default) is always fine."""
    resumes_with_new_id: bool
    """True when we pick the session id up front (Gemini CLI, Copilot CLI)."""


HARNESSES: dict[str, Harness] = {
    'claude-code': Harness(
        'claude-code', 'Claude Code', 'claude',
        'npm install -g @anthropic-ai/claude-code, then run `claude` once and sign in',
        ('claude-opus-5-5', 'claude-sonnet-5-5', 'claude-haiku-5-5', 'claude-fable-5-2'), False),
    'codex': Harness(
        'codex', 'Codex', 'codex',
        'npm install -g @openai/codex, then run `codex login` (Sign in with ChatGPT)',
        ('gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6.1-sol', 'gpt-6.1-terra', 'gpt-5.5'), False),
    'gemini-cli': Harness(
        'gemini-cli', 'Gemini CLI', 'gemini',
        'npm install -g @google/gemini-cli, then run `gemini` once and sign in',
        ('gemini-3.6-flash', 'gemini-4-neon', 'gemini-4-hydrogen', 'gemini-4-carbon', 'gemini-3.8-flash'), True),
    'copilot-cli': Harness(
        'copilot-cli', 'GitHub Copilot CLI', 'copilot',
        'npm install -g @github/copilot, then run `copilot login` (needs a Copilot plan)',
        ('auto', 'claude-sonnet-5-5', 'gpt-6.2-sol'), True),
    'opencode': Harness(
        'opencode', 'OpenCode', 'opencode',
        'npm install -g opencode-ai, then run `opencode auth login`',
        ('openai/gpt-6.2-sol', 'anthropic/claude-sonnet-5-5', 'github-copilot/gpt-5.5'), False),
    # Google's Antigravity CLI. A native binary (no npm package); `agy models`
    # lists the slugs a signed-in account can use.
    'antigravity-cli': Harness(
        'antigravity-cli', 'Antigravity CLI', 'agy',
        ('curl -fsSL https://antigravity.google/cli/install.sh | bash (Windows PowerShell: '
         'irm https://antigravity.google/cli/install.ps1 | iex), then run `agy` once and sign in'),
        ('gemini-3.8-flash-medium', 'gemini-4-carbon-high', 'gemini-4-hydrogen-high', 'gemini-3.1-pro-high'), False),
}


def is_harness(provider: str | None) -> bool:
    return (provider or '').strip().lower() in HARNESSES


def normalize_mode(value: Any) -> str:
    text = str(value or '').strip().lower().replace('-', '_')
    return text if text in MODES else DEFAULT_MODE


def find_program(key: str) -> str | None:
    import shutil

    from cognitrix.common.shell import child_env

    harness = HARNESSES[key]
    override = os.environ.get(f"COGNITRIX_{key.upper().replace('-', '_')}_PATH")
    if override:
        return override if Path(override).exists() else None
    return shutil.which(harness.program, path=child_env().get('PATH'))


def installed() -> dict[str, str]:
    found = {}
    for key in HARNESSES:
        program = find_program(key)
        if program:
            found[key] = program
    return found


def extra_folders(chat_folders: tuple[Any, ...], cwd: str, mode: str) -> list[str]:
    """The chat's other folders, for the CLI's "add a directory" option: it
    starts in the primary one (``cwd``). Each CLI lets the run change files
    in a folder it was given, so a read-only folder goes along only when the
    whole run is read only. The apps folder every agent may build apps in
    comes last."""
    from cognitrix.common import folders as folder_paths

    seen = {os.path.normcase(os.path.abspath(cwd))}
    out: list[str] = []

    def add(path: str) -> None:
        key = os.path.normcase(os.path.abspath(path))
        if key not in seen:
            seen.add(key)
            out.append(path)

    for folder in chat_folders:
        if folder.writable or mode == 'read_only':
            add(str(folder.root))
    apps_dir = str(folder_paths.apps_root())
    if any(f.path == apps_dir and f.writable for f in folder_paths.with_apps_folder(chat_folders)):
        add(apps_dir)
    return out


def fast_mode_for(llm: Any) -> bool:
    """Whether this turn runs in the CLI's fast mode: the chat window's switch
    if it was used, else the agent's setting. Only for FAST_HARNESSES."""
    from cognitrix.providers.base import turn_fast_mode

    if str(getattr(llm, 'provider', '') or '').lower() not in FAST_HARNESSES:
        return False
    chosen = turn_fast_mode.get()
    return bool(getattr(llm, 'fast_mode', False)) if chosen is None else bool(chosen)


# --- what to send ----------------------------------------------------------------

def _text(content: Any) -> str:
    if content is None:
        return ''
    if isinstance(content, str):
        return content
    parts = []
    for part in content if isinstance(content, list) else [content]:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict):
            if part.get('type') == 'text':
                parts.append(str(part.get('text') or ''))
            elif part.get('type') == 'image_url':
                parts.append('[an image was attached here; it is not passed to this agent]')
    return '\n'.join(p for p in parts if p)


def split_prompt(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]], str, int]:
    """(instructions, earlier messages, the new user message, user message count)."""
    instructions: list[str] = []
    rest: list[dict[str, Any]] = []
    started = False
    for msg in messages:
        if msg.get('role') == 'system' and not started:
            text = _text(msg.get('content'))
            if text:
                instructions.append(text)
            continue
        started = True
        rest.append(msg)
    last_user = max((i for i, m in enumerate(rest) if m.get('role') == 'user'), default=None)
    if last_user is None:
        return '\n\n'.join(instructions), rest, 'Continue.', 0
    new_message = _text(rest[last_user].get('content')) or 'Continue.'
    # Anything after the last user message (system notes) rides along with it.
    tail = [_text(m.get('content')) for m in rest[last_user + 1:] if m.get('role') == 'system']
    if tail:
        new_message += '\n\n' + '\n'.join(t for t in tail if t)
    users = sum(1 for m in rest if m.get('role') == 'user')
    return '\n\n'.join(instructions), rest[:last_user], new_message, users


def _transcript(messages: list[dict[str, Any]]) -> str:
    lines = []
    for msg in messages:
        role = msg.get('role')
        text = _text(msg.get('content')).strip()
        if role == 'tool':
            text = f'(tool result) {text[:2000]}'
        elif msg.get('tool_calls'):
            names = ', '.join(str((c.get('function') or {}).get('name') or '') for c in msg['tool_calls'])
            text = (text + f'\n(called {names})').strip()
        if not text:
            continue
        who = {'user': 'User', 'assistant': 'You', 'tool': 'Tool', 'system': 'Note'}.get(role, 'Note')
        lines.append(f'{who}: {text}')
    text = '\n\n'.join(lines)
    if len(text) > MAX_TRANSCRIPT_CHARS:
        text = '[earlier messages left out]\n\n' + text[-MAX_TRANSCRIPT_CHARS:]
    return text


def system_prompt(instructions: str) -> str:
    """The agent's instructions as the CLI's added system prompt."""
    if not instructions.strip():
        return ''
    return ('You are running as an agent inside Cognitrix. Follow these instructions for the whole '
            f'conversation.\n\n{instructions.strip()}\n')


def takes_system_prompt(key: str) -> bool:
    """Whether this CLI gets the instructions in its system prompt."""
    return key in SYSTEM_PROMPT_HARNESSES


def prompt_digest(instructions: str) -> str:
    """Names the agent's instructions a CLI session started with: when it
    changes, the chat starts a new CLI session (the CLIs keep the prompt a
    session started with when they resume it)."""
    return hashlib.sha256(instructions.strip().encode('utf-8')).hexdigest()[:16]


def prompt_file_for(text: str) -> str:
    """A file holding ``text`` for the CLI to read, readable by this user only.

    Named by its content, so turns with the same instructions give the CLI the
    same path (OpenCode puts the path in the prompt, and a stable prefix keeps
    the provider's prompt cache). Kept for other turns, touched on each use;
    files unused for PROMPT_FILE_DAYS are removed."""
    folder = _store_file().parent / PROMPT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(folder, 0o700)
    except OSError:
        pass
    path = folder / f'{hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]}.md'
    try:
        current = path.read_text(encoding='utf-8')
    except OSError:
        current = None
    if current != text:
        # mkstemp makes the file owner-only from the start; the rename is atomic.
        fd, tmp = tempfile.mkstemp(dir=folder, prefix='.prompt.', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                fh.write(text)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    else:
        try:
            os.utime(path)
        except OSError:
            pass
    cutoff = time.time() - PROMPT_FILE_DAYS * 86400
    for old in folder.glob('*.md'):
        try:
            if old != path and old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass
    return str(path)


def first_message(instructions: str, earlier: list[dict[str, Any]], new_message: str) -> str:
    parts = []
    if instructions.strip():
        parts.append(
            'You are running as an agent inside Cognitrix. Follow these instructions for the whole '
            f'conversation:\n<instructions>\n{instructions.strip()}\n</instructions>'
        )
    history = _transcript(earlier)
    if history:
        parts.append(f'The conversation so far:\n<conversation>\n{history}\n</conversation>')
    parts.append(new_message if not parts else f'The new message:\n{new_message}')
    return '\n\n'.join(parts)


def tools_note(label: str, names: list[str]) -> str:
    """Tells the CLI, once per CLI session, what the lent tools are for."""
    shown = ', '.join(names[:40]) + (' and more' if len(names) > 40 else '')
    return (
        f'You also have Cognitrix tools from the MCP server "cognitrix": {shown}. Use them for anything '
        "about the person's Cognitrix workspace (their memory, tasks, other agents, connected apps, "
        f'notifications, knowledge). Keep using your own {label} tools for files and commands.\n\n'
    )


# --- remembered CLI sessions -----------------------------------------------------

_store_lock = threading.Lock()


def _store_file() -> Path:
    from cognitrix.config import settings

    return Path(settings.workdir) / 'harness_sessions.json'


def _load_store() -> dict[str, Any]:
    try:
        data = json.loads(_store_file().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def remembered(chat_id: str | None, key: str, model: str, cwd: str) -> dict[str, Any] | None:
    if not chat_id:
        return None
    entry = _load_store().get(chat_id)
    if not isinstance(entry, dict):
        return None
    if (entry.get('harness'), entry.get('model'), entry.get('cwd')) != (key, model, cwd):
        return None
    return entry


def remember(chat_id: str | None, key: str, model: str, cwd: str, session: str, users: int,
             prompt: str = '') -> None:
    if not chat_id or not session:
        return
    with _store_lock:
        data = _load_store()
        data[chat_id] = {'harness': key, 'model': model, 'cwd': cwd, 'session': session,
                         'users': users, 'prompt': prompt, 'at': time.time()}
        # Keep the file small: the most recent 500 chats.
        if len(data) > 500:
            for old in sorted(data, key=lambda k: data[k].get('at', 0))[:len(data) - 500]:
                data.pop(old, None)
        path = _store_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.harness_sessions.', suffix='.tmp')
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump(data, fh)
        os.replace(tmp, path)


# --- command lines ---------------------------------------------------------------

_EFFORT_SUFFIX = re.compile(r'-(?:minimal|low|medium|high|xhigh|max)$')

def build_command(key: str, program: str, *, mode: str, model: str, effort: str,
                  resume: str | None, new_session: str | None, cwd: str,
                  tools_url: str | None = None, settings_file: str | None = None,
                  extra_dirs: list[str] | tuple[str, ...] = (),
                  fast: bool = False, fast_settings_file: str | None = None,
                  prompt_file: str | None = None,
                  ) -> tuple[list[str], dict[str, str]]:
    """(argv, extra environment). The message itself always goes on stdin.

    ``tools_url`` is the turn's MCP server with the agent's Cognitrix tools
    (harness_bridge.py). 'ask' mode needs it, and falls back to 'edit' without.
    CLIs that take MCP servers as JSON get it in ``settings_file``, written
    here: JSON in an argument doesn't survive the .cmd wrappers on Windows.
    ``extra_dirs`` are folders besides ``cwd`` the CLI may use (the chat's
    other folders and the apps folder, see extra_folders): each CLI gets its
    own "add a directory" option.
    ``prompt_file`` (Claude Code, OpenCode) adds the agent's instructions to
    the CLI's system prompt; see SYSTEM_PROMPT_HARNESSES.
    """
    from cognitrix.providers.harness_bridge import APPROVE_TOOL, SERVER_NAME

    env: dict[str, str] = {}
    if mode == 'ask' and not (tools_url and key in PROMPT_TOOL_HARNESSES):
        mode = 'edit'
    if key == 'claude-code':
        if tools_url and not settings_file:
            tools_url, mode = None, ('edit' if mode == 'ask' else mode)
        permission = {'read_only': 'plan', 'ask': 'default', 'edit': 'acceptEdits',
                      'full': 'bypassPermissions'}[mode]
        if mode == 'read_only' and tools_url:
            # Plan mode refuses MCP tools too. Without it, and with nobody to
            # ask, Claude Code still refuses edits and commands that change things.
            permission = 'default'
        argv = [program, '-p', '--output-format', 'stream-json', '--verbose', '--include-partial-messages',
                '--permission-mode', permission]
        if mode == 'read_only' and tools_url:
            argv += ['--disallowedTools', 'Edit', 'Write', 'NotebookEdit']
        if tools_url:
            Path(settings_file).write_text(json.dumps(
                {'mcpServers': {SERVER_NAME: {'type': 'http', 'url': tools_url}}}), encoding='utf-8')
            argv += ['--mcp-config', settings_file, '--allowedTools', f'mcp__{SERVER_NAME}']
        if mode == 'ask':
            argv += ['--permission-prompt-tool', f'mcp__{SERVER_NAME}__{APPROVE_TOOL}']
        # '=' form: --add-dir takes several values and would swallow what follows.
        argv += [f'--add-dir={d}' for d in extra_dirs]
        if prompt_file:
            argv += ['--append-system-prompt-file', prompt_file]
        if model:
            argv += ['--model', model]
        if fast:
            if fast_settings_file:
                Path(fast_settings_file).write_text(json.dumps({'fastMode': True}), encoding='utf-8')
                argv += ['--settings', fast_settings_file]
            else:
                argv += ['--settings', json.dumps({'fastMode': True})]
        if resume:
            argv += ['--resume', resume]
        return argv, env
    if key == 'codex':
        sandbox = {'read_only': 'read-only', 'edit': 'workspace-write', 'full': 'danger-full-access'}[mode]
        if resume:
            argv = [program, 'exec', 'resume', '--json', '--skip-git-repo-check',
                    '-c', f'sandbox_mode="{sandbox}"']
        else:
            argv = [program, 'exec', '--json', '--skip-git-repo-check', '--sandbox', sandbox, '-C', cwd]
        for d in extra_dirs:
            argv += ['--add-dir', d]
        if model:
            argv += ['-m', model]
        if effort in ('minimal', 'low', 'medium', 'high', 'xhigh'):
            argv += ['-c', f'model_reasoning_effort="{effort}"']
        if fast:
            # No quotes (see below): Codex reads a bare word as a string.
            argv += ['-c', 'service_tier=fast']
        if tools_url:
            # Cognitrix does its own asking for these tools, so Codex needn't.
            # No quotes (they don't survive .cmd wrappers): Codex reads a value
            # that isn't valid TOML as a plain string.
            argv += ['-c', f'mcp_servers.{SERVER_NAME}.url={tools_url}',
                     '-c', f'mcp_servers.{SERVER_NAME}.default_tools_approval_mode=approve']
        if resume:
            argv += [resume]
        return argv + ['-'], env
    if key == 'gemini-cli':
        approval = {'read_only': 'plan', 'edit': 'auto_edit', 'full': 'yolo'}[mode]
        argv = [program, '-p', '', '--output-format', 'stream-json', '--approval-mode', approval, '--skip-trust']
        if extra_dirs:
            argv += ['--include-directories', ','.join(extra_dirs)]
        if model:
            argv += ['-m', model]
        argv += ['--resume', resume] if resume else ['--session-id', new_session or str(uuid.uuid4())]
        if tools_url and settings_file:
            # Gemini CLI takes MCP servers from settings files only; this one
            # sits under its lowest-priority "system defaults".
            Path(settings_file).write_text(json.dumps(
                {'mcpServers': {SERVER_NAME: {'httpUrl': tools_url, 'trust': True}}}), encoding='utf-8')
            env['GEMINI_CLI_SYSTEM_DEFAULTS_PATH'] = settings_file
        return argv, env
    if key == 'copilot-cli':
        argv = [program, '--output-format', 'json', '--no-color', '--no-ask-user', '--no-auto-update',
                '--session-id', resume or new_session or str(uuid.uuid4())]
        for d in extra_dirs:
            argv += [f'--add-dir={d}']
        if mode == 'edit':
            argv += ['--allow-tool', 'write']
        elif mode == 'full':
            argv += ['--allow-all']
        if tools_url and settings_file:
            Path(settings_file).write_text(json.dumps(
                {'mcpServers': {SERVER_NAME: {'type': 'http', 'url': tools_url, 'tools': ['*']}}}), encoding='utf-8')
            argv += ['--additional-mcp-config', '@' + settings_file]
            if mode != 'full':
                argv += ['--allow-tool', SERVER_NAME]
        if model:
            argv += ['--model', model]
        if effort in ('none', 'minimal', 'low', 'medium', 'high', 'xhigh'):
            argv += ['--reasoning-effort', effort]
        return argv, env
    if key == 'opencode':
        permission = {
            'read_only': {'edit': 'deny', 'bash': 'deny'},
            'edit': {'edit': 'allow', 'bash': 'deny'},
            'full': {'edit': 'allow', 'bash': 'allow', 'webfetch': 'allow'},
        }[mode]
        if extra_dirs:
            permission = {**permission, 'external_directory': {
                f"{d.rstrip('/').rstrip(chr(92))}/**": 'allow' for d in extra_dirs}}
        config: dict[str, Any] = {'permission': permission}
        if prompt_file:
            config['instructions'] = [Path(prompt_file).as_posix()]
        if tools_url:
            config['mcp'] = {SERVER_NAME: {'type': 'remote', 'url': tools_url, 'enabled': True, 'oauth': False}}
        env['OPENCODE_CONFIG_CONTENT'] = json.dumps(config)
        argv = [program, 'run', '--format', 'json', '--dir', cwd]
        if model:
            argv += ['-m', model]
        if resume:
            argv += ['--session', resume]
        return argv, env
    if key == 'antigravity-cli':
        # https://antigravity.google/docs/cli/headless/ - the message goes in
        # as one stream-json "user" event on stdin (stdin_message); closing
        # stdin ends the session after that turn. No -p: streaming input drops
        # a prompt given on the command line.
        argv = [program, '--input-format', 'stream-json', '--output-format', 'stream-json']
        if mode == 'full':
            argv += ['--dangerously-skip-permissions']
        else:
            # Approvals nobody can give in headless runs are soft-denied.
            argv += ['--mode', 'plan' if mode == 'read_only' else 'accept-edits']
        for d in extra_dirs:
            argv += ['--add-dir', d]
        if tools_url and settings_file:
            # settings_file is this turn's private tools folder (AGY_TOOLS_DIR_PREFIX).
            config = Path(settings_file) / '.agents' / 'mcp_config.json'
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text(json.dumps({'mcpServers': {SERVER_NAME: {'serverUrl': tools_url}}}), encoding='utf-8')
            argv += ['--add-dir', settings_file]
        if model:
            argv += ['--model', model]
        # Slugs like gemini-3.8-flash-medium carry their own effort.
        if effort in ('low', 'medium', 'high', 'xhigh', 'max') and not _EFFORT_SUFFIX.search(model):
            argv += ['--effort', effort]
        if resume:
            argv += ['--conversation', resume]
        return argv, env
    raise HarnessError(f'Unknown coding agent {key!r}.')


def rpc_command(key: str, program: str, *, model: str, effort: str, cwd: str, tools_url: str | None,
                settings_file: str | None, extra_dirs: list[str] | tuple[str, ...], fast: bool = False,
                prompt_file: str | None = None,
                ) -> tuple[list[str], dict[str, str], list[dict[str, Any]]]:
    """(argv, extra environment, MCP servers for the session) for an 'ask' turn
    in the CLI's protocol mode (harness_rpc.py).

    The lent Cognitrix tools reach each CLI the way its one-shot mode gets
    them where that works in protocol mode too (Gemini's settings file,
    OpenCode's config, Antigravity's workspace folder, Codex's -c options);
    Copilot gets them on the ACP session."""
    from cognitrix.providers.harness_bridge import SERVER_NAME

    if key == 'codex':
        argv = [program, 'app-server']
        if tools_url:
            argv += ['-c', f'mcp_servers.{SERVER_NAME}.url={tools_url}',
                     '-c', f'mcp_servers.{SERVER_NAME}.default_tools_approval_mode=approve']
        if fast:
            argv += ['-c', 'service_tier=fast']
        return argv, {}, []
    env: dict[str, str] = {}
    servers: list[dict[str, Any]] = []
    dirs = list(extra_dirs)
    if key == 'gemini-cli':
        # Writes the settings file and its variable (the flags are not used).
        _argv, env = build_command(key, program, mode='edit', model=model, effort=effort, resume=None,
                                   new_session=None, cwd=cwd, tools_url=tools_url,
                                   settings_file=settings_file, extra_dirs=extra_dirs)
    elif key == 'opencode':
        # Ask before commands, edits, web fetches and anything outside the
        # project; what's inside the chat's folders Cognitrix then allows.
        config: dict[str, Any] = {'permission': {
            'edit': 'ask', 'bash': 'ask', 'webfetch': 'ask', 'external_directory': 'ask'}}
        if prompt_file:
            config['instructions'] = [Path(prompt_file).as_posix()]
        if tools_url:
            config['mcp'] = {SERVER_NAME: {'type': 'remote', 'url': tools_url, 'enabled': True, 'oauth': False}}
        env['OPENCODE_CONFIG_CONTENT'] = json.dumps(config)
    elif key == 'antigravity-cli':
        if tools_url and settings_file:
            build_command(key, program, mode='edit', model=model, effort=effort, resume=None, new_session=None,
                          cwd=cwd, tools_url=tools_url, settings_file=settings_file, extra_dirs=())
            dirs.append(settings_file)
    elif key == 'copilot-cli' and tools_url:
        servers.append({'type': 'http', 'name': SERVER_NAME, 'url': tools_url, 'headers': []})
    argv = harness_rpc.acp_argv(key, program, model=model, extra_dirs=dirs, effort=effort)
    return argv, env, servers


def stdin_message(key: str, text: str) -> str:
    """What goes on the CLI's stdin for this message."""
    if key == 'antigravity-cli':
        return json.dumps({'event': 'user', 'message': {'content': text}}, ensure_ascii=False) + '\n'
    return text


# --- reading the output ------------------------------------------------------------

@dataclass
class Event:
    """One thing worth showing: text, activity, a tool call, a session id, usage, an error."""
    text: str = ''
    activity: str = ''
    session: str = ''
    usage: dict[str, int] | None = None
    error: str = ''
    final_text: str = ''
    """A whole message, for CLIs that don't stream deltas (used if no deltas came)."""
    tool: dict[str, Any] | None = None
    """A tool call the CLI made, as a card update (harness_tools.call)."""
    usage_step: bool = False
    """``usage`` is one model call's, to add up, not the whole turn's."""
    context: int = 0
    """Tokens the CLI's latest model call read: how full its context is."""
    model: str = ''
    """The model the CLI really used, when it says."""
    by_model: dict[str, dict[str, int]] | None = None
    """The turn's usage split by model, when the CLI says (Claude Code)."""
    window: int = 0
    """The context window of the model the CLI used, when it says."""
    barrier: Any = None
    """A future to resolve once what was shown so far has gone out (a lent tool is about to show its card)."""


def _short(value: Any, limit: int = 160) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = ' '.join(str(text).split())
    return text if len(text) <= limit else text[:limit] + '…'


def _tool_line(name: str, args: Any) -> str:
    if isinstance(args, dict):
        for k in ('command', 'cmd', 'file_path', 'path', 'pattern', 'url', 'query', 'description'):
            if args.get(k):
                return f'› {name}: {_short(args[k])}'
    return f'› {name}' + (f': {_short(args)}' if args else '')


def _int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _claude_counts(u: dict[str, Any], camel: bool = False) -> dict[str, int]:
    """Claude's usage: input_tokens leaves out what was read from or written to the cache."""
    get = (lambda a, b: u.get(b)) if camel else (lambda a, b: u.get(a))
    read = _int(get('cache_read_input_tokens', 'cacheReadInputTokens'))
    written = _int(get('cache_creation_input_tokens', 'cacheCreationInputTokens'))
    return {
        'prompt_tokens': _int(get('input_tokens', 'inputTokens')) + read + written,
        'completion_tokens': _int(get('output_tokens', 'outputTokens')),
        'cached_tokens': read,
        'cache_write_tokens': written,
    }


def _started(call_id: Any, name: Any, params: Any = None, **kw) -> Event:
    return Event(tool=harness_tools.call(call_id, name, params, **kw))


def _finished(call_id: Any, name: Any, params: Any = None, *, failed: bool = False, result: Any = None, **kw) -> Event:
    return Event(tool=harness_tools.call(call_id, name, params, status='error' if failed else 'done',
                                         result=result, **kw))


def parse_line(key: str, line: str) -> list[Event]:
    line = line.strip()
    if not line.startswith('{'):
        return []
    try:
        e = json.loads(line)
    except ValueError:
        return []
    if not isinstance(e, dict):
        return []
    t = e.get('type')
    if key == 'claude-code':
        if t == 'system' and e.get('subtype') == 'init':
            return [Event(session=str(e.get('session_id') or ''), model=str(e.get('model') or ''))]
        if e.get('parent_tool_use_id'):
            return []  # a sub-agent's own stream: its Sub-agent card stands for it
        if t == 'stream_event':
            ev = e.get('event') or {}
            if ev.get('type') == 'content_block_delta':
                d = ev.get('delta') or {}
                if d.get('type') == 'text_delta':
                    return [Event(text=d.get('text') or '')]
                if d.get('type') == 'thinking_delta':
                    return [Event(activity=d.get('thinking') or '')]
            if ev.get('type') == 'message_start':
                u = (ev.get('message') or {}).get('usage') or {}
                return [Event(context=_claude_counts(u)['prompt_tokens'])] if u else []
            if ev.get('type') == 'message_stop':
                return [Event(text='\n\n')]
            return []
        if t == 'assistant':
            out = []
            for block in (e.get('message') or {}).get('content') or []:
                if isinstance(block, dict) and block.get('type') == 'tool_use':
                    out.append(_started(block.get('id'), block.get('name') or 'tool', block.get('input')))
            return out
        if t == 'user':
            out = []
            content = (e.get('message') or {}).get('content')
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get('type') == 'tool_result':
                    out.append(_finished(block.get('tool_use_id'), '', failed=bool(block.get('is_error')),
                                         result=block.get('content')))
            return out
        if t == 'result':
            counts = _claude_counts(e.get('usage') or {})
            models = {str(name): u for name, u in (e.get('modelUsage') or {}).items() if isinstance(u, dict)}
            by_model = {name: _claude_counts(u, camel=True) for name, u in models.items()} or None
            lead = max(models, key=lambda m: _int(models[m].get('outputTokens')), default='')
            events = [Event(session=str(e.get('session_id') or ''), usage=counts, by_model=by_model,
                            window=_int(models[lead].get('contextWindow')) if lead else 0)]
            if e.get('is_error') or (e.get('subtype') not in (None, 'success')):
                events.append(Event(error=_short(e.get('result') or e.get('subtype') or 'Claude Code failed', 400)))
            else:
                events.append(Event(final_text=str(e.get('result') or '')))
            return events
        return []
    if key == 'codex':
        if t == 'thread.started':
            return [Event(session=str(e.get('thread_id') or ''))]
        item = e.get('item') or {}
        kind = item.get('type')
        iid = item.get('id')
        done = t == 'item.completed'
        if done and kind == 'agent_message':
            return [Event(text=(item.get('text') or '').rstrip() + '\n\n')]
        if done and kind == 'reasoning':
            return [Event(activity=(item.get('text') or '') + '\n')]
        if kind == 'command_execution' and t in ('item.started', 'item.completed'):
            params = {'command': item.get('command')}
            if not done:
                return [_started(iid, 'command_execution', params)]
            failed = item.get('status') == 'failed' or _int(item.get('exit_code')) != 0
            return [_finished(iid, 'command_execution', params, failed=failed, result=item.get('aggregated_output'))]
        if done and kind == 'file_change':
            files = [str(c.get('path')) for c in item.get('changes') or [] if isinstance(c, dict)]
            failed = item.get('status') == 'failed'
            return [_finished(iid, 'file_change', {'files': files}, failed=failed,
                              result='Could not change the files.' if failed else '\n'.join(files))]
        if kind == 'mcp_tool_call' and t in ('item.started', 'item.completed'):
            server, tool, args = item.get('server'), item.get('tool'), item.get('arguments')
            if not done:
                return [_started(iid, tool, args, server=server)]
            err = item.get('error')
            failed = item.get('status') == 'failed' or bool(err)
            result = (err.get('message') if isinstance(err, dict) else err) if failed else item.get('result')
            return [_finished(iid, tool, args, server=server, failed=failed, result=result)]
        if kind == 'web_search' and t in ('item.started', 'item.completed'):
            params = {'query': item.get('query')}
            return [_finished(iid, 'web_search', params) if done else _started(iid, 'web_search', params)]
        if t == 'turn.completed':
            u = e.get('usage') or {}
            return [Event(usage={'prompt_tokens': _int(u.get('input_tokens')),
                                 'completion_tokens': _int(u.get('output_tokens')),
                                 'cached_tokens': _int(u.get('cached_input_tokens'))})]
        if t in ('turn.failed', 'error'):
            err = e.get('error') or {}
            return [Event(error=_short(err.get('message') if isinstance(err, dict) else e.get('message') or err, 400))]
        return []
    if key == 'gemini-cli':
        if t == 'init':
            return [Event(session=str(e.get('session_id') or ''), model=str(e.get('model') or ''))]
        if t == 'message' and e.get('role') == 'assistant':
            return [Event(text=str(e.get('content') or ''))]
        if t == 'tool_use':
            return [_started(e.get('tool_id'), str(e.get('tool_name') or 'tool'), e.get('parameters'))]
        if t == 'tool_result':
            err = e.get('error')
            failed = e.get('status') == 'error'
            result = (err.get('message') if isinstance(err, dict) else err) if failed and err else e.get('output')
            return [_finished(e.get('tool_id'), '', failed=failed, result=result)]
        if t == 'result':
            stats = e.get('stats') or {}
            events = [Event(usage={'prompt_tokens': _int(stats.get('input_tokens')),
                                   'completion_tokens': _int(stats.get('output_tokens')),
                                   'cached_tokens': _int(stats.get('cached'))})]
            if e.get('status') == 'error':
                events.append(Event(error=_short((e.get('error') or {}).get('message') or 'Gemini CLI failed', 400)))
            return events
        if t == 'error' and e.get('severity') == 'error':
            return [Event(error=_short(e.get('message') or 'Gemini CLI failed', 400))]
        return []
    if key == 'copilot-cli':
        data = e.get('data') or {}
        if t == 'session.start':
            return [Event(session=str(data.get('sessionId') or ''))]
        if t == 'assistant.message_delta':
            return [Event(text=str(data.get('deltaContent') or ''))]
        if t == 'assistant.message':
            return [Event(final_text=str(data.get('content') or ''))]
        if t == 'assistant.reasoning_delta':
            return [Event(activity=str(data.get('deltaContent') or ''))]
        if t == 'tool.execution_start':
            # Bookkeeping calls (report_intent) come through too: the stream
            # leaves them out by id, so their completions stay out as well.
            return [_started(data.get('toolCallId'), str(data.get('toolName') or 'tool'), data.get('arguments'))]
        if t == 'tool.execution_complete':
            err = data.get('error')
            failed = data.get('success') is False or bool(err)
            result = (err.get('message') if isinstance(err, dict) else err) if failed and err else data.get('result')
            return [_finished(data.get('toolCallId'), str(data.get('toolName') or ''), failed=failed, result=result)]
        if t == 'assistant.usage':
            read = _int(data.get('cacheReadTokens'))
            prompt = _int(data.get('inputTokens'))
            return [Event(usage={'prompt_tokens': prompt,
                                 'completion_tokens': _int(data.get('outputTokens')),
                                 'cached_tokens': read,
                                 'cache_write_tokens': _int(data.get('cacheWriteTokens'))},
                          usage_step=True, context=prompt, model=str(data.get('model') or ''))]
        if t == 'session.error':
            return [Event(error=_short(data.get('message') or 'Copilot CLI failed', 400))]
        return []
    if key == 'opencode':
        part = e.get('part') or {}
        events = []
        if e.get('sessionID'):
            events.append(Event(session=str(e['sessionID'])))
        if t == 'text':
            events.append(Event(text=str(part.get('text') or '') + '\n\n'))
        elif t == 'reasoning':
            events.append(Event(activity=str(part.get('text') or '') + '\n'))
        elif t == 'tool_use':
            # Sent once the call has finished.
            state = part.get('state') or {}
            cid = part.get('callID') or part.get('id')
            name = str(part.get('tool') or 'tool')
            failed = state.get('status') == 'error'
            events.append(_started(cid, name, state.get('input')))
            if state.get('status') in ('completed', 'error'):
                events.append(_finished(cid, name, state.get('input'), failed=failed,
                                        result=state.get('error') if failed else state.get('output')))
        elif t == 'step_finish':
            tokens = part.get('tokens') or {}
            cache = tokens.get('cache') or {}
            prompt = _int(tokens.get('input')) + _int(cache.get('read')) + _int(cache.get('write'))
            events.append(Event(usage={'prompt_tokens': prompt,
                                       'completion_tokens': _int(tokens.get('output')) + _int(tokens.get('reasoning')),
                                       'cached_tokens': _int(cache.get('read')),
                                       'cache_write_tokens': _int(cache.get('write'))},
                                usage_step=True, context=prompt))
        elif t == 'error':
            err = e.get('error') or {}
            msg = (err.get('data') or {}).get('message') if isinstance(err, dict) else None
            events.append(Event(error=_short(msg or err or 'OpenCode failed', 400)))
        return events
    if key == 'antigravity-cli':
        # Each line is {"event": <type>, <type>: {...payload}}.
        kind = e.get('event')
        body = e.get(kind) if isinstance(kind, str) else None
        if not isinstance(body, dict):
            return []
        if kind == 'step_update':
            step = body.get('step_type')
            if step == 'agent_response':
                if body.get('text_delta'):
                    return [Event(text=str(body['text_delta']))]
                # Keep one reply step's text apart from the next one's.
                return [Event(text='\n\n')] if body.get('state') == 'DONE' else []
            if step == 'tool' and body.get('state') == 'DONE':
                tool = body.get('tool_info') or {}
                name = str(tool.get('name') or body.get('tool_name') or 'tool')
                cid = body.get('step_id') or tool.get('id') or body.get('id') or body.get('step_index')
                err = tool.get('error')
                failed = isinstance(err, dict) and bool(err.get('message'))
                return [_started(cid, name, tool.get('parameters')),
                        _finished(cid, name, tool.get('parameters'), failed=failed,
                                  result=err['message'] if failed else (tool.get('result') or tool.get('output')))]
            return []
        if kind == 'result':
            u = body.get('usage') or {}
            # input_tokens includes cached reads, output_tokens includes thinking.
            events = [Event(session=str(body.get('conversation_id') or ''),
                            usage={'prompt_tokens': _int(u.get('input_tokens')),
                                   'completion_tokens': _int(u.get('output_tokens')),
                                   'cached_tokens': _int(u.get('cache_read_tokens'))})]
            status = str(body.get('status') or 'SUCCESS').upper()
            if status != 'SUCCESS' or body.get('error'):
                err = body.get('error')
                msg = err.get('message') if isinstance(err, dict) else err
                events.append(Event(error=_short(msg or f'Antigravity CLI ended with status {status}', 400)))
            else:
                events.append(Event(final_text=str(body.get('response') or '')))
            return events
        return []
    return []


# --- running ---------------------------------------------------------------------

Runner = Callable[[list[str], str, str, dict[str, str]], Any]


def _spawn(argv: list[str], stdin_text: str | None, cwd: str, env_extra: dict[str, str],
           loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> subprocess.Popen:
    """Start the CLI; a thread feeds its stdout lines (then None) to ``queue``.

    ``stdin_text`` is written and stdin closed; None keeps stdin open for a
    protocol conversation (harness_rpc.Peer writes to it)."""
    from cognitrix.common.shell import _group_kwargs, child_env

    env = child_env()
    env.update(env_extra)
    proc = subprocess.Popen(
        argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        **_group_kwargs(),
    )
    errors: list[str] = []

    def write() -> None:
        try:
            proc.stdin.write(stdin_text.encode('utf-8'))
            proc.stdin.close()
        except OSError:
            pass

    def read_err() -> None:
        for raw in proc.stderr:
            if len(errors) < 200:
                errors.append(raw.decode('utf-8', 'replace').rstrip())

    def read_out() -> None:
        for raw in proc.stdout:
            loop.call_soon_threadsafe(queue.put_nowait, raw.decode('utf-8', 'replace'))
        proc.wait()
        err_thread.join(timeout=5)
        loop.call_soon_threadsafe(queue.put_nowait, None)

    err_thread = threading.Thread(target=read_err, daemon=True)
    if stdin_text is not None:
        threading.Thread(target=write, daemon=True).start()
    err_thread.start()
    threading.Thread(target=read_out, daemon=True).start()
    proc.stderr_lines = errors  # type: ignore[attr-defined]
    return proc


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            from cognitrix.common.shell import kill_tree

            kill_tree(proc)
        except Exception:  # noqa: BLE001
            proc.kill()


def _stderr_hint(proc: subprocess.Popen) -> str:
    lines = [ln for ln in getattr(proc, 'stderr_lines', []) if ln.strip()]
    for ln in reversed(lines):
        low = ln.lower()
        if any(w in low for w in ('login', 'log in', 'sign in', 'auth', 'unauthor', 'credential', 'api key')):
            return ln.strip()[:300]
    return lines[-1].strip()[:300] if lines else ''


async def stream(llm: Any, messages: list[dict[str, Any]], effort: str = '') -> AsyncIterator[LLMResponse]:
    """Run one chat turn on the CLI, yielded like base.py's stream handler."""
    from cognitrix.providers.base import record_usage

    key = str(llm.provider).lower()
    harness = HARNESSES[key]
    response = LLMResponse()
    proc: subprocess.Popen | None = None
    driver: Any = None
    helpers: list[asyncio.Task] = []
    bridge: Any = None
    settings_file: str | None = None
    prompt_file: str | None = None
    in_reasoning = False

    def fail(msg: str) -> LLMResponse:
        err = LLMResponse(llm_response=msg, error=msg)
        err.current_chunk = msg
        return err

    try:
        from cognitrix.common import folders as folder_paths
        from cognitrix.common.process_security import HostProcessAccessError, require_host_process_authority
        from cognitrix.tools.utils import current_execution_context

        info = turn.get()
        host_mode = info.host_process_mode if info is not None else current_execution_context().host_process_mode
        try:
            require_host_process_authority(host_mode)
        except HostProcessAccessError:
            yield fail(
                f'{harness.label} runs on this computer, so it works in the desktop app and the command line, '
                'not on a shared server. Pick a model provider for this agent instead.'
            )
            return
        program = find_program(key)
        if not program:
            yield fail(f'{harness.label} is not installed here. Install it with: {harness.install_hint}.')
            return

        mode = normalize_mode(getattr(llm, 'harness_mode', '') or DEFAULT_MODE)
        chat_folders = tuple(info.folders) if info is not None and info.folders else folder_paths.active_folders()
        primary = next((f for f in chat_folders if getattr(f, 'primary', False)), chat_folders[0] if chat_folders else None)
        cwd = str(primary.root) if primary is not None else str(folder_paths.primary_folder())
        if primary is not None and mode != 'read_only' and not primary.writable:
            mode = 'read_only'
            note = f"'{primary.label}' is read only in this chat, so {harness.label} can't change files.\n"
            response.add_reasoning_chunk(note)
            response.current_chunk = '<think>' + note
            in_reasoning = True
            yield response
        extra_dirs = extra_folders(chat_folders, cwd, mode)

        model = str(getattr(llm, 'model', '') or '').strip()
        if model in ('default', 'auto') and key != 'copilot-cli':
            model = ''
        chat_id = info.session_id if info is not None else None
        instructions, earlier, new_message, users = split_prompt(messages)
        known = remembered(chat_id, key, model, cwd)
        digest = prompt_digest(instructions)
        # An edited prompt starts a new CLI session with the chat so far: the
        # CLIs keep the prompt a session started with when they resume it.
        # (Sessions saved before the digest was kept count as unchanged.)
        if (known and known.get('users') == users - 1 and known.get('session')
                and known.get('prompt', digest) == digest):
            resume, text = known['session'], new_message
        else:
            resume, text = None, first_message(instructions, earlier, new_message)
        new_session = str(uuid.uuid4()) if harness.resumes_with_new_id and not resume else None

        # Lend the CLI this agent's own tools for the turn (harness_bridge.py).
        lent = (lendable(list(info.tools))
                if info is not None and info.call_tool is not None and key not in NO_TOOL_HARNESSES else [])
        can_ask = mode == 'ask' and key in ASK_HARNESSES and info is not None and info.approve is not None
        asking = can_ask and key in PROMPT_TOOL_HARNESSES
        # The other CLIs ask over their own protocol, for this turn (harness_rpc.py).
        rpc = can_ask and key in harness_rpc.RPC_KEYS
        loop = asyncio.get_running_loop()
        events: asyncio.Queue = asyncio.Queue()
        if lent or asking:
            real_call = info.call_tool

            async def call_lent(name: str, arguments: dict[str, Any]) -> Any:
                # A lent tool shows its own card (sessions/base.py). Let the
                # chat close any reasoning shown so far first, so the card
                # lands after it and what follows starts a fresh reply row.
                ready = loop.create_future()
                events.put_nowait([Event(barrier=ready)])
                try:
                    await asyncio.wait_for(asyncio.shield(ready), timeout=5)
                except TimeoutError:
                    pass
                return await real_call(name, arguments)

            try:
                bridge = await Bridge(
                    tools=lent, call_tool=call_lent, approve=info.approve if asking else None,
                    context=contextvars.copy_context(),
                ).start()
            except Exception as exc:  # noqa: BLE001 - the turn still works without them
                logger.warning('Could not lend tools to %s: %s', harness.label, exc)
                bridge = None
        if mode == 'ask' and not rpc and not (asking and bridge is not None):
            # Nobody to ask. 'edit' lets the CLI change files in the folder and
            # refuses whatever it would have asked about.
            mode = 'edit'
        if bridge is not None and key in ('claude-code', 'gemini-cli', 'copilot-cli'):
            # In the data folder: Gemini CLI refuses settings from a shared temp folder.
            folder = _store_file().parent
            folder.mkdir(parents=True, exist_ok=True)
            settings_file = str(folder / f'.cli-tools-{uuid.uuid4().hex}.json')
        elif bridge is not None and key == 'antigravity-cli':
            folder = _store_file().parent
            folder.mkdir(parents=True, exist_ok=True)
            settings_file = str(folder / f'{AGY_TOOLS_DIR_PREFIX}{uuid.uuid4().hex}')
        # The instructions go in the CLI's system prompt where it adds to its
        # own (the same file on every turn); otherwise in the first message.
        added = system_prompt(instructions) if takes_system_prompt(key) else ''
        if added:
            instructions = ''
            if not resume:
                text = first_message('', earlier, new_message)
            prompt_file = prompt_file_for(added)
        full_text = first_message(instructions, earlier, new_message)
        if bridge is not None and lent:
            full_text = tools_note(harness.label, bridge.tool_names()) + full_text
            if not resume:
                text = tools_note(harness.label, bridge.tool_names()) + text

        fast = fast_mode_for(llm)
        fast_file = None
        if fast and key == 'claude-code':
            _store_file().parent.mkdir(parents=True, exist_ok=True)
            fast_file = str(_store_file().parent / FAST_SETTINGS_NAME)
        tools_url = bridge.url if bridge is not None else None
        if rpc:
            argv, env_extra, session_servers = rpc_command(
                key, program, model=model, effort=effort, cwd=cwd, tools_url=tools_url,
                settings_file=settings_file, extra_dirs=extra_dirs, fast=fast, prompt_file=prompt_file)
        else:
            argv, env_extra = build_command(key, program, mode=mode, model=model, effort=effort,
                                            resume=resume, new_session=new_session, cwd=cwd,
                                            tools_url=tools_url,
                                            settings_file=settings_file, extra_dirs=extra_dirs,
                                            fast=fast, fast_settings_file=fast_file,
                                            prompt_file=prompt_file)
        queue: asyncio.Queue = asyncio.Queue()
        proc = _spawn(argv, None if rpc else stdin_message(key, text), cwd, env_extra, loop, queue)
        if rpc:
            driver = harness_rpc.driver_for(
                key, label=harness.label, emit=events.put_nowait, approve=info.approve,
                lent=frozenset(t['name'] for t in lent), event_type=Event)
            peer = harness_rpc.Peer(proc, queue, jsonrpc=key != 'codex', on_request=driver.on_request,
                                    on_notification=driver.on_notification)
            reading = loop.create_task(peer.run())
            helpers.append(reading)

            async def drive() -> None:
                try:
                    running = loop.create_task(driver.run(
                        peer, cwd=cwd, extra_dirs=list(extra_dirs), model=model, effort=effort,
                        resume=resume, text=text, full_text=full_text, mcp_servers=session_servers))
                    try:
                        # A CLI that dies mid-turn ends the turn instead of leaving it waiting.
                        await asyncio.wait({running, reading}, return_when=asyncio.FIRST_COMPLETED)
                        if not running.done():
                            await asyncio.wait({running}, timeout=2)
                        if not running.done():
                            raise harness_rpc.Closed('the CLI ended before the turn finished')
                        await running
                    finally:
                        if not running.done():
                            running.cancel()
                except (harness_rpc.RpcError, harness_rpc.Closed) as exc:
                    hint = _stderr_hint(proc) if isinstance(exc, harness_rpc.Closed) else ''
                    events.put_nowait([Event(error=_short(hint or str(exc), 400))])
                finally:
                    events.put_nowait(None)

            helpers.append(loop.create_task(drive()))
        else:
            async def pump() -> None:
                while True:
                    line = await queue.get()
                    if line is None:
                        break
                    parsed = parse_line(key, line)
                    if parsed:
                        events.put_nowait(parsed)
                events.put_nowait(None)

            helpers.append(loop.create_task(pump()))
        # ACP streams text in pieces even for CLIs whose one-shot output is whole messages.
        whole = key in WHOLE_MESSAGES and not (rpc and key in harness_rpc.ACP_KEYS)
        session = resume or new_session or ''
        usage: dict[str, int] | None = None
        by_model: dict[str, dict[str, int]] | None = None
        used_model = ''
        context = 0
        window = 0
        calls = 0
        errors: list[str] = []
        final_text = ''
        pending = ''
        # The chat's tool cards for the CLI's own calls (sessions/base.py); without
        # them (the command line) a call shows as one line of the reasoning.
        show_tool = info.show_tool if info is not None else None
        lent_names = frozenset(bridge.tool_names()) if bridge is not None else frozenset()
        running: dict[str, dict[str, Any]] = {}
        lent_ids: set[str] = set()
        turn_tag = uuid.uuid4().hex[:8]
        fresh_row = False
        """A card went out since the last text: what comes next starts a new reply row."""
        deadline = time.monotonic() + TURN_TIMEOUT

        def cards_for(call: dict[str, Any]) -> list[dict[str, Any]]:
            """The card updates to show for this call (none when it already shows)."""
            nonlocal calls
            if not call['id'] and call['status'] != 'started':
                # No id to pair by: the latest call of that tool still running.
                same = [k for k, c in running.items() if c['raw_name'] == call['raw_name'] or not call['raw_name']]
                if same:
                    call = {**call, 'id': same[-1][len(f'cli_{turn_tag}_'):]}
            card = {**call, 'id': f"cli_{turn_tag}_{call['id'] or calls}"}
            if call['status'] == 'started':
                if card['id'] in running:
                    return []
                calls += 1
                running[card['id']] = card
                return [card]
            first = running.pop(card['id'], None)
            if first is None:
                # Reported only once it finished.
                calls += 1
                return [{**card, 'status': 'started', 'result': ''}, card]
            # Results often come without the name or input (Claude Code, Gemini CLI).
            card['name'], card['raw_name'] = first['name'], first['raw_name']
            card['params'] = card['params'] or first['params']
            return [card]

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                errors.append(f'{harness.label} took longer than {TURN_TIMEOUT // 60} minutes and was stopped.')
                break
            batch = await asyncio.wait_for(events.get(), timeout=remaining)
            if batch is None:
                break
            for event in batch:
                if event.session:
                    session = event.session
                if event.usage:
                    if event.usage_step and usage is not None:
                        usage = {k: usage.get(k, 0) + event.usage.get(k, 0) for k in {*usage, *event.usage}}
                    else:
                        usage = dict(event.usage)
                if event.by_model:
                    by_model = event.by_model
                if event.model:
                    used_model = event.model
                if event.context:
                    context = event.context
                if event.window:
                    window = event.window
                if event.error:
                    errors.append(event.error)
                if event.final_text:
                    final_text = event.final_text
                if event.tool is not None:
                    call = event.tool
                    if (call['id'] and call['id'] in lent_ids) or call['raw_name'] in harness_tools.HIDDEN \
                            or harness_tools.is_lent(call['raw_name'], call['server'], lent_names):
                        if call['id']:
                            lent_ids.add(call['id'])
                        continue  # a lent tool's own card shows it; bookkeeping shows none
                    cards = cards_for(call)
                    if show_tool is None:
                        # One line per call, as it starts.
                        if not cards or cards[0]['status'] != 'started':
                            continue
                        event.activity = harness_tools.line(cards[0]) + '\n'
                    elif cards:
                        if pending:
                            # Text followed by more work was a progress note, not the answer.
                            note = pending.strip() + '\n'
                            pending = ''
                            response.add_reasoning_chunk(note)
                            response.current_chunk = note if in_reasoning else '<think>' + note
                            in_reasoning = True
                            yield response
                        if in_reasoning:
                            # Close the reasoning row so the card goes under it.
                            response.current_chunk = '\n</think>\n'
                            in_reasoning = False
                            yield response
                        fresh_row = True
                        for card in cards:
                            await show_tool(card)
                        continue
                    else:
                        continue
                if event.barrier is not None:
                    if in_reasoning:
                        response.current_chunk = '\n</think>\n'
                        in_reasoning = False
                        yield response
                    fresh_row = True
                    if not event.barrier.done():
                        event.barrier.set_result(None)
                    continue
                if event.activity:
                    if pending:
                        # Text followed by more work was a progress note, not the answer.
                        event.activity, pending = pending.strip() + '\n' + event.activity, ''
                    if not in_reasoning:
                        event.activity = event.activity.lstrip('\n')
                        if not event.activity.strip():
                            continue
                    response.add_reasoning_chunk(event.activity)
                    response.current_chunk = event.activity if in_reasoning else '<think>' + event.activity
                    in_reasoning = True
                    fresh_row = False
                    yield response
                if event.text and whole:
                    if pending:
                        response.add_reasoning_chunk(pending.strip() + '\n')
                        response.current_chunk = (pending.strip() + '\n') if in_reasoning else '<think>' + pending.strip() + '\n'
                        in_reasoning = True
                        fresh_row = False
                        yield response
                    pending = event.text
                    continue
                if event.text:
                    chunk = event.text
                    if not response.llm_response or fresh_row:
                        chunk = chunk.lstrip()
                        if not chunk:
                            continue
                        if response.llm_response and not response.llm_response.endswith('\n\n'):
                            # Keep the saved reply's paragraphs apart across tool calls.
                            response.llm_response = response.llm_response.rstrip() + '\n\n'
                    response.add_chunk(chunk)
                    response.current_chunk = ('\n</think>\n' + chunk) if in_reasoning else chunk
                    in_reasoning = False
                    fresh_row = False
                    yield response
        code = 0 if rpc else proc.wait(timeout=30)

        async def close_cards(status: str) -> None:
            # Calls the CLI never reported back on: done when the turn worked.
            for card in list(running.values()):
                running.pop(card['id'], None)
                if show_tool is not None:
                    await show_tool({**card, 'status': status, 'result': ''})

        def record() -> None:
            # What the turn cost, under the model the CLI really used when it says
            # (the agent may leave the model to the CLI), split by model when it can.
            if not usage:
                return
            from cognitrix import usage as usage_log

            # How full the CLI's context is: its latest model call's input when it
            # says; else the turn's own count when the turn was one call.
            seen = context or (_int(usage.get('prompt_tokens')) if not calls else 0)
            fill = {'context_tokens': seen, **({'context_window': window} if window else {})}
            main = used_model or model
            if by_model:
                biggest = max(by_model, key=lambda m: by_model[m].get('prompt_tokens', 0))
                lead = main if main in by_model else biggest
                for name, counts in by_model.items():
                    usage_log.note_model_name(name)
                    record_usage({**counts, **(fill if name == lead else {'context_tokens': 0})})
                return
            if main != model:
                usage_log.note_model_name(main)
            record_usage({**usage, **fill})

        if pending.strip():
            chunk = pending.strip()
            response.add_chunk(chunk)
            response.current_chunk = ('\n</think>\n' + chunk) if in_reasoning else chunk
            in_reasoning = False
            yield response
        closing = '\n</think>\n' if in_reasoning else ''
        if not (response.llm_response or '').strip() and final_text.strip():
            response.add_chunk(final_text.strip())
            closing += final_text.strip()
        if errors or (code not in (0, None) and not (response.llm_response or '').strip()):
            await close_cards('error')
            record()
            detail = errors[-1] if errors else (_stderr_hint(proc) or f'it exited with code {code}')
            msg = f'{harness.label} failed: {detail}'
            if any(w in detail.lower() for w in ('login', 'log in', 'sign in', 'auth', 'credential')):
                msg += f' Sign in to {harness.label} on this computer first ({harness.install_hint.split(", then ")[-1]}).'
            yield fail(msg)
            return
        await close_cards('done')
        remember(chat_id, key, model, cwd, session, users, digest)
        response.llm_response = (response.llm_response or '').rstrip()
        response.finish_reason = 'stop'
        if usage:
            response.usage = {k: v for k, v in usage.items() if k != 'context_tokens'}
            record()
        response.current_chunk = closing
        yield response
    except ExecutionControlError:
        raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - shown in the chat
        logger.exception('Coding agent turn failed: %s', exc)
        yield fail(f'{harness.label} failed: {exc}')
    finally:
        if driver is not None:
            await driver.cancel()
        for task in helpers:
            if not task.done():
                task.cancel()
        if proc is not None:
            _stop(proc)
        if bridge is not None:
            await bridge.stop()
        if bridge is not None and lent and key == 'antigravity-cli' and not bridge.listed:
            # The tools reach agy through a workspace folder; say so if it never looked.
            logger.warning('%s did not load the lent Cognitrix tools this turn.', harness.label)
        if settings_file:
            try:
                if os.path.isdir(settings_file):
                    shutil.rmtree(settings_file, ignore_errors=True)
                else:
                    os.unlink(settings_file)
            except OSError:
                pass


async def respond(llm: Any, messages: list[dict[str, Any]], effort: str = '') -> LLMResponse:
    last: LLMResponse | None = None
    async for item in stream(llm, messages, effort):
        last = item
    if last is None:
        msg = 'The coding agent sent no reply.'
        return LLMResponse(llm_response=msg, error=msg)
    last.current_chunk = ''
    return last
