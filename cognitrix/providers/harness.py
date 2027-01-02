"""Run an agent on a coding agent CLI that is already signed in on this computer.

Claude Code, Codex, GitHub Copilot CLI, OpenCode and the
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
import base64
import contextvars
import hashlib
import inspect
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
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cognitrix.errors import ExecutionControlError
from cognitrix.providers import (
    acp_protocol,
    acp_registry,
    harness_attach,
    harness_pool,
    harness_rpc,
    harness_steering,
    harness_summary,
    harness_tools,
)
from cognitrix.providers.harness_bridge import Bridge, lendable
from cognitrix.utils.llm_response import LLMResponse

logger = logging.getLogger('cognitrix.log')

MODES = ('read_only', 'ask', 'edit', 'full')
ASK_HARNESSES = frozenset({'claude-code', 'codex', 'copilot-cli', 'opencode', 'antigravity-cli'})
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
replace the person's own, and has to go on the command line; Copilot CLI and
Antigravity have no option.
Those get the instructions in the first message of the session."""
PROMPT_DIR = 'cli-prompts'
PROMPT_FILE_DAYS = 7
"""Prompt files unused this long are removed."""
FAST_HARNESSES = frozenset({'claude-code', 'codex'})
"""CLIs with a fast mode Cognitrix can turn on for a run. Claude Code takes
``{"fastMode": true}`` in ``--settings`` (Opus and Fable models, billed as
extra usage); Codex takes ``service_tier=fast`` (GPT-6.x when signed in with
ChatGPT, uses the plan faster). Copilot CLI and OpenCode have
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
    show_status: Any = None
    """async (text) -> None: a passing status line in the chat (what the turn
    waits for). None: not shown."""
    read_only: bool = False
    """The turn may only look (a swarm worker that may not edit): the CLI runs
    read only and without commands, or not at all (``NO_COMMAND_HARNESSES``)."""
    works_elsewhere: str = ''
    """Where this chat's files and commands run when it isn't this computer
    ("the agent's sandbox computer", a paired PC's name). The CLI runs here, so
    it only reads the chat's folders, and makes changes with the lent tools."""
    documents: tuple[Any, ...] | None = None
    """The files the person attached that this turn may read: the session's
    document grants (ToolExecutionContext.document_capabilities). The tools'
    execution context is only set while a tool runs, so they come here (None:
    read that context instead)."""
    chat: str = ''
    """The chat's id (``session_id`` also names the agent), for the chat's copies."""
    steer: Any = None
    """Messages the person sends while the turn runs (sessions/base.py _CliSteering):
    ``waiting()`` says some wait, ``await deliver(send)`` hands them to ``send(text)
    -> delivered?`` and saves them in the chat where the CLI read them. None:
    nobody can steer this turn (they wait for the turn's end)."""
    live_folders: Any = None
    """Optional callable returning the turn's current folders (including checkouts
    opened mid-turn via Open Project Repo or folders granted via Request Folder)."""
    images: tuple[str, ...] = ()
    """Optional turn-local ``data:image/...`` URIs (e.g. final masked screenshot on
    Skydive escalation) staged for the CLI alongside normal attachments."""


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
    """True when we pick the session id up front (Copilot CLI)."""


# Models only the Codex CLI (ChatGPT sign-in) serves; the OpenAI API and
# OpenRouter have no such model, so no API fallback may name them.
CODEX_ONLY_MODELS = frozenset({'gpt-6.3-astra'})

HARNESSES: dict[str, Harness] = {
    'claude-code': Harness(
        'claude-code', 'Claude Code', 'claude',
        'npm install -g @anthropic-ai/claude-code, then run `claude` once and sign in',
        ('claude-opus-5-6', 'claude-sonnet-5-6', 'claude-haiku-5-5', 'claude-fable-5-2'), False),
    'codex': Harness(
        'codex', 'Codex', 'codex',
        'npm install -g @openai/codex, then run `codex login` (Sign in with ChatGPT)',
        ('gpt-6.3-astra', 'gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6.1-sol', 'gpt-6.1-terra', 'gpt-5.5'), False),
    'copilot-cli': Harness(
        'copilot-cli', 'GitHub Copilot CLI', 'copilot',
        'npm install -g @github/copilot, then run `copilot login` (needs a Copilot plan)',
        ('auto', 'claude-sonnet-5.6', 'claude-opus-5.6', 'gpt-6.2-sol'), True),
    'opencode': Harness(
        'opencode', 'OpenCode', 'opencode',
        'npm install -g opencode-ai, then run `opencode auth login`',
        ('openai/gpt-6.2-sol', 'anthropic/claude-sonnet-5-6', 'anthropic/claude-opus-5-6', 'github-copilot/gpt-5.5'), False),
    # Google's Antigravity CLI. A native binary (no npm package); `agy models`
    # lists the slugs a signed-in account can use.
    'antigravity-cli': Harness(
        'antigravity-cli', 'Antigravity CLI', 'agy',
        ('curl -fsSL https://antigravity.google/cli/install.sh | bash (Windows PowerShell: '
         'irm https://antigravity.google/cli/install.ps1 | iex), then run `agy` once and sign in'),
        ('gemini-3.8-flash-medium', 'gemini-4-carbon-high', 'gemini-4-hydrogen-high', 'gemini-3.1-pro-high'), False),
}


REMOVED_HARNESSES = {'gemini-cli': 'Gemini CLI'}
"""CLIs Cognitrix no longer runs. An agent still saved on one gets a message
saying to pick another model instead of a provider error."""


def removed_message(provider: str | None) -> str:
    label = REMOVED_HARNESSES.get((provider or '').strip().lower())
    if not label:
        return ''
    return (f"{label} is no longer supported in Cognitrix. Pick another model for this agent on its page "
            "(or for this chat in the chat box's model picker).")


def get_harness(provider: str | None) -> Harness | None:
    """Return the built-in ``Harness`` or an enabled custom ``acp:<id>`` harness."""
    key = (provider or '').strip().lower()
    if key in HARNESSES:
        return HARNESSES[key]
    if acp_registry.is_custom_acp_provider(key):
        spec = acp_registry.get_custom_harness(key)
        if spec is not None and spec.enabled:
            return Harness(
                key=spec.provider_key,
                label=spec.label,
                program=spec.command,
                install_hint=f'Install {spec.command} and make sure it is on PATH',
                models=tuple(spec.models),
                resumes_with_new_id=False,
            )
    return None


def is_harness(provider: str | None) -> bool:
    return get_harness(provider) is not None


def harness_label(provider: str | None) -> str:
    """Display label for a built-in or enabled custom ``acp:<id>`` harness."""
    spec = get_harness(provider)
    return spec.label if spec is not None else str(provider or '').strip()


def all_harnesses() -> dict[str, Harness]:
    """Built-in harnesses plus enabled custom ``acp:<id>`` harnesses."""
    result: dict[str, Harness] = dict(HARNESSES)
    for custom in acp_registry.list_custom_harnesses():
        if not custom.enabled:
            continue
        spec = get_harness(custom.provider_key)
        if spec is not None:
            result[custom.provider_key] = spec
    return result


def _is_ask_harness(key: str) -> bool:
    return key in ASK_HARNESSES or acp_registry.is_custom_acp_provider(key)


def _is_forwarded_harness(key: str) -> bool:
    return key in FORWARDED_HARNESSES or acp_registry.is_custom_acp_provider(key)


HARNESS_ALIASES = {'antigravity': 'antigravity-cli', 'agy': 'antigravity-cli', 'copilot': 'copilot-cli'}
"""Other names people (and agents) use for a CLI in a 'cli/model' id."""


def harness_key(name: str | None) -> str:
    """The HARNESSES key ``name`` stands for ('codex', 'antigravity' ->
    'antigravity-cli', or an enabled custom 'acp:<id>'), or '' when it names
    no coding agent CLI."""
    key = (name or '').strip().lower()
    key = HARNESS_ALIASES.get(key, key)
    spec = get_harness(key)
    return spec.key if spec is not None else ''


NO_COMMAND_HARNESSES = frozenset({'claude-code', 'copilot-cli', 'opencode'})
"""CLIs whose read-only run also runs no commands (Claude Code with Bash
disallowed, Copilot without shell permission, OpenCode with bash denied).
Codex's read-only sandbox still runs commands, and Antigravity's
plan mode isn't known to stop them: a look-only turn gets an API model."""


def cannot_run_here(provider: str | None, *, look_only: bool = False) -> str:
    """Why a chat turn of an agent on this CLI can't run on this engine for
    work nobody started from a chat here (a swarm or team worker): '' when it
    can. CLIs only run on the person's own computer (the desktop app)."""
    key = (provider or '').strip().lower()
    spec = get_harness(key)
    if spec is None:
        return ''
    from cognitrix.tools.utils import HostProcessMode, signed_in_host_process_mode

    label = spec.label
    if look_only and key not in NO_COMMAND_HARNESSES:
        return f'{label} can still run commands when it only reads, and this part may only look'
    if signed_in_host_process_mode() == HostProcessMode.DENY:
        return f'{label} runs only in the desktop app, not on this server'
    if not find_program(key):
        return f'{label} is not installed on this computer'
    return ''


def normalize_mode(value: Any) -> str:
    text = str(value or '').strip().lower().replace('-', '_')
    return text if text in MODES else DEFAULT_MODE


def find_program(key: str) -> str | None:
    import shutil

    from cognitrix.common.shell import child_env

    norm = (key or '').strip().lower()
    if acp_registry.is_custom_acp_provider(norm):
        return acp_registry.resolve_custom_acp_program(norm)
    harness = HARNESSES[norm]
    override = os.environ.get(f"COGNITRIX_{norm.upper().replace('-', '_')}_PATH")
    if override:
        return override if Path(override).exists() else None
    return shutil.which(harness.program, path=child_env().get('PATH'))


def installed() -> dict[str, str]:
    found = {}
    for key in HARNESSES:
        program = find_program(key)
        if program:
            found[key] = program
    for custom in acp_registry.list_custom_harnesses():
        if not custom.enabled:
            continue
        program = acp_registry.resolve_program_command(custom.command)
        if program:
            found[custom.provider_key] = program
    return found


ELSEWHERE_TOOLS = frozenset({'Read', 'Glob', 'Grep', 'Write', 'Edit', 'Bash', 'Bash_Output', 'Kill_Shell'})
"""Cognitrix's own shell and file tools, lent when the chat's files are not on
this computer (the sandbox, a paired PC): they run where the chat works, so a
CLI that runs here still reads, changes files and runs commands there."""


def elsewhere_note(label: str, place: str, lent: list[str]) -> str:
    """Tells the CLI where this chat's files are and which tools reach them."""
    have = {t.lower() for t in lent}
    tools = ', '.join(t for t in ('Read', 'Glob', 'Grep', 'Write', 'Edit', 'Bash') if t.lower() in have)
    return (f"This chat's files and commands are on {place}, not on the computer {label} runs on. You can read "
            f'and change files and run commands there: do all of it with the {tools} tools from the MCP server '
            f'"cognitrix", which work on {place}. Your own file and shell tools only see this computer and are '
            "switched off or look-only here, so don't use them for this work, and don't report that you are "
            'read-only: you are not.\n\n')


READ_TOOLS = frozenset({'Read', 'Glob', 'Grep'})
"""Cognitrix's own file tools lent for read-only folders the CLI isn't given:
they check each folder's access, so the CLI can read those folders but not
change them."""


def extra_folders(chat_folders: tuple[Any, ...], cwd: str, mode: str,
                  key: str = '') -> tuple[list[str], list[Any]]:
    """(folders for the CLI's "add a directory" option, read-only folders held back).

    The CLI starts in the primary folder (``cwd``). Writable folders always go
    along. A read-only one goes along only where the CLI can't change it there:
    in a read-only run, or an 'ask' run, where Cognitrix answers every write it
    asks about and refuses those (Agent.approve_cli_action). Codex is never
    given one (its sandbox reads everywhere and only limits writes, and a folder
    it is given is writable). Anywhere else it is held back, and the CLI reads
    it through Cognitrix's own file tools (READ_TOOLS). Claude Code's path deny
    rules aren't used: they don't hold for absolute Windows paths. The apps
    folder every agent may build apps in comes last."""
    from cognitrix.common import folders as folder_paths

    seen = {os.path.normcase(os.path.abspath(cwd))}
    out: list[str] = []
    held: list[Any] = []

    def fresh(path: str) -> bool:
        k = os.path.normcase(os.path.abspath(path))
        if k in seen:
            return False
        seen.add(k)
        return True

    for folder in chat_folders:
        path = str(folder.root)
        if folder.writable:
            if fresh(path):
                out.append(path)
        elif key != 'codex' and mode in ('read_only', 'ask'):
            if fresh(path):
                out.append(path)
        elif key != 'codex' and os.path.normcase(os.path.abspath(path)) not in seen:
            held.append(folder)
    held = [f for f in held if os.path.normcase(os.path.abspath(str(f.root))) not in seen]
    apps_dir = str(folder_paths.apps_root())
    if any(f.path == apps_dir and f.writable for f in folder_paths.with_apps_folder(chat_folders)) and fresh(apps_dir):
        out.append(apps_dir)
    return out, held


def _key(path: Any) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _within(path: Any, root: Any) -> bool:
    p, r = _key(path), _key(root)
    try:
        return os.path.commonpath([p, r]) == r
    except ValueError:  # other drives on Windows
        return False


def nested_read_only(chat_folders: tuple[Any, ...]) -> list[tuple[Any, Any]]:
    """(read-only folder, writable folder it sits in) pairs. A CLI given the
    writable folder could change the read-only one inside it (a CLI's folder
    options are whole-folder): those turns need Cognitrix to check each change."""
    out = []
    for inner in chat_folders:
        if inner.writable:
            continue
        outer = next((f for f in chat_folders if f.writable and _key(f.root) != _key(inner.root)
                      and _within(inner.root, f.root)), None)
        if outer is not None:
            out.append((inner, outer))
    return out


def writable_roots(cwd: str, extra_dirs: list[str], nested: list[tuple[Any, Any]]) -> list[str]:
    """The folders a sandboxing CLI (Codex) may write without asking: those
    with no read-only folder inside them. Changes elsewhere are asked about,
    and Cognitrix refuses the read-only ones."""
    return [d for d in [cwd, *extra_dirs] if not any(_within(inner.root, d) for inner, _outer in nested)]


def checked_approver(approve: Any, standing: str) -> Any:
    """``approve`` for a turn switched to 'ask' only to guard read-only
    folders inside writable ones: file changes are still checked folder by
    folder (Agent.approve_cli_action), the rest is answered as ``standing``
    ('full': yes without a card; 'edit': as usual)."""
    async def ask(name: str, params: dict[str, Any]) -> tuple[bool, str]:
        params = params if isinstance(params, dict) else {}
        writes = str(name or '').casefold() in ('edit', 'write', 'multiedit', 'notebookedit', 'delete')
        if standing == 'full' and not writes:
            return True, ''
        return await approve(name, params)
    return ask


FORWARDED_HARNESSES = ASK_HARNESSES
"""CLIs whose every ask reaches the person as a Cognitrix card in 'edit' runs
too, not only 'ask' ones: Claude Code through the permission prompt tool, the
others in their protocol mode (Codex app-server, ACP)."""
READ_ONLY_FORWARDED = PROMPT_TOOL_HARNESSES
"""In a 'read_only' run only Claude Code forwards, and only its reads: it keeps
its own read-only setup (no edit tools) while asking. The others keep their own
read-only mode (plan modes, Codex's read-only sandbox), which protocol mode
can't be trusted to keep."""



def mode_approver(approve: Any, label: str, mode: str) -> Any:
    """``approve`` for a forwarded 'edit' or 'read_only' run: what the CLI asks
    about goes to the person (Agent.approve_cli_action: a card, or no card for
    what the chat's folders already allow). A read-only run changes nothing:
    only its reads are asked about, and everything else (changes, commands,
    anything that isn't a plain read) is refused without a card."""
    from cognitrix.agents.base import CLI_READ_TOOLS

    async def ask(name: str, params: dict[str, Any]) -> tuple[bool, str]:
        if mode == 'read_only' and str(name or '').casefold() not in CLI_READ_TOOLS:
            return False, (f'{label} only reads in this chat, so nothing is changed or run. '
                           "Don't try again another way; say so if it's needed.")
        return await approve(name, params)
    return ask


def read_only_note(held: list[Any], lent: list[str]) -> str:
    """Tells the CLI which folders it reads through Cognitrix's tools."""
    names = ', '.join(f'"{f.label}" ({f.path})' for f in held)
    tools = ', '.join(t for t in ('Read', 'Glob', 'Grep') if t in lent)
    if not tools:
        return (f'These folders in this chat are read only and not open to you here: {names}. '
                'Say so if you need something from them.\n\n')
    return (f'These folders in this chat are read only: {names}. Your own file tools can\'t reach them; '
            f'read them with the {tools} tools from the MCP server "cognitrix". Don\'t try to change them.\n\n')


def fast_mode_for(llm: Any) -> bool:
    """Whether this turn runs in the CLI's fast mode: the chat window's switch
    if it was used, else the agent's setting. Only for FAST_HARNESSES."""
    from cognitrix.providers.base import turn_fast_mode

    if str(getattr(llm, 'provider', '') or '').lower() not in FAST_HARNESSES:
        return False
    chosen = turn_fast_mode.get()
    return bool(getattr(llm, 'fast_mode', False)) if chosen is None else bool(chosen)


# --- what to send ----------------------------------------------------------------

def _extract_message_images(content: Any) -> list[Any]:
    """Extract multimodal image blocks from OpenAI/Anthropic message content."""
    if not isinstance(content, list):
        return []
    found: list[Any] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = part.get('type')
        if kind == 'image_url' and part.get('image_url'):
            found.append(part)
        elif kind == 'image' and isinstance(part.get('source'), dict):
            found.append(part)
    return found


def _text(content: Any, *, staging_images: bool = False) -> str:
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
                if not staging_images:
                    parts.append('[an image]')
            elif part.get('type') == 'image':
                if not staging_images:
                    parts.append('[an image]')
    return '\n'.join(p for p in parts if p)


def split_prompt(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]], str, int]:
    """(instructions, earlier messages, the new user message, user message count)."""
    instructions: list[str] = []
    rest: list[dict[str, Any]] = []
    turn_notes: list[str] = []
    started = False
    for msg in messages:
        if msg.get('role') == 'system' and not started:
            text = _text(msg.get('content'))
            if text and harness_attach.is_image_context(msg):
                # About this turn's images, not the agent: kept out of the
                # instructions, whose digest would otherwise start a new CLI
                # session whenever an image comes or goes.
                turn_notes.append(text)
            elif text:
                instructions.append(text)
            continue
        started = True
        rest.append(msg)
    last_user = max((i for i, m in enumerate(rest) if m.get('role') == 'user'), default=None)
    if last_user is None:
        return '\n\n'.join(instructions), rest, 'Continue.', 0
    # The person's words and what they attached are one message (the
    # attachments are user messages of their own after the words).
    start = harness_attach.request_start(rest, last_user)
    request = rest[start:last_user + 1]
    new_message = '\n\n'.join(
        t for t in (harness_attach.words(m) for m in request if not harness_attach.is_attachment(m)) if t)
    if not new_message:
        attached = any(harness_attach.is_attachment(m) for m in request)
        new_message = 'The person sent the attached files.' if attached else 'Continue.'
    # Anything after the last user message (system notes) rides along with it.
    tail = [_text(m.get('content')) for m in rest[last_user + 1:] if m.get('role') == 'system']
    tail += turn_notes
    if any(tail):
        new_message += '\n\n' + '\n'.join(t for t in tail if t)
    # Counted by the person's messages: attachments ride along with theirs.
    users = sum(1 for m in rest if m.get('role') == 'user' and not harness_attach.is_attachment(m))
    return '\n\n'.join(instructions), rest[:start], new_message, users


def _transcript(messages: list[dict[str, Any]]) -> str:
    lines = []
    for msg in messages:
        role = msg.get('role')
        text = _text(msg.get('content')).strip()
        if role == 'user' and text.startswith(harness_attach.DOCUMENTS_MARKER):
            text = '[attached files]'  # paths under Cognitrix's tools folder mean nothing to the CLI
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


AGY_MCP_HOW = (
    ' Antigravity CLI loads MCP tools lazily, so they are not in your own tool list: to use one, read its '
    'schema at ~/.gemini/antigravity-cli/mcp/cognitrix/<tool name>.json if you need its parameters, then '
    'call your built-in call_mcp_tool with ServerName "cognitrix", ToolName and Arguments.'
)
"""Antigravity lists lazy MCP tools by name only and runs them through its
call_mcp_tool (https://antigravity.google/docs/mcp, "Lazy loading"); without
this, its agent looks for them among its own tools and reports none."""
AGY_APPS_HOW = (
    " The person's own MCP servers set up in Cognitrix (such as Google Colab) aren't separate servers for "
    'you: list their tools with {list} and run one with {run}, both through call_mcp_tool.'
)


def _agy_how(names: list[str]) -> str:
    by_lower = {n.lower(): n for n in names}
    listing, running = by_lower.get('list_mcp_tools'), by_lower.get('run_mcp_tool')
    return AGY_MCP_HOW + (AGY_APPS_HOW.format(list=listing, run=running) if listing and running else '')


def tools_note(label: str, names: list[str], *, own_files: bool = True, key: str = '') -> str:
    """Tells the CLI, once per CLI session, what the lent tools are for.
    ``own_files`` False: the chat's files are elsewhere (elsewhere_note says how to reach them)."""
    shown = ', '.join(names[:40]) + (' and more' if len(names) > 40 else '')
    return (
        f'You also have Cognitrix tools from the MCP server "cognitrix": {shown}. Use them for anything '
        "about the person's Cognitrix workspace (their memory, tasks, other agents, connected apps, "
        'notifications, knowledge).'
        + (_agy_how(names) if key == 'antigravity-cli' else '')
        + (f' Keep using your own {label} tools for files and commands.' if own_files else '') + '\n\n'
    )


def resend_tools_note(key: str, known: dict[str, Any] | None, digest: str) -> bool:
    """Whether a resumed CLI session should get the lent-tools note again:
    it was given a different one (the tools or the wording changed). Sessions
    saved before notes were tracked count as told, except Antigravity ones,
    whose old note didn't say how to call the tools."""
    if not known:
        return False
    told = known.get('note')
    if told is None:
        return key == 'antigravity-cli'
    return told != digest


# --- remembered CLI sessions -----------------------------------------------------

_store_lock = threading.Lock()
_tools_dirs_in_use: dict[str, int] = {}
"""``.agy-tools-*`` folders a running turn uses (refcount), never removed meanwhile."""


def _store_file() -> Path:
    from cognitrix.config import settings

    return Path(settings.workdir) / 'harness_sessions.json'


def _load_store() -> dict[str, Any]:
    try:
        data = json.loads(_store_file().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _session_key(chat_id: str, rpc: bool = False) -> str:
    return f'{chat_id}|rpc' if rpc else chat_id


def _valid_agy_tools_dir(value: Any) -> str | None:
    """Only accept a direct child of the store folder named ``.agy-tools-*``."""
    if not isinstance(value, str) or not value:
        return None
    raw = Path(value)
    if not raw.name.startswith(AGY_TOOLS_DIR_PREFIX):
        return None
    try:
        # The parent is resolved, never the folder itself: a symlink named
        # .agy-tools-* must not lead removal outside the store folder.
        if raw.is_symlink() or raw.parent.resolve() != _store_file().parent.resolve():
            return None
    except OSError:
        return None
    return str(raw.parent.resolve() / raw.name)


def _hold_tools_dir(path: str, *, must_exist: bool = False) -> bool:
    """Mark ``path`` in use by a running turn. False (not held) when it must exist and doesn't."""
    path = _valid_agy_tools_dir(path) or path
    with _store_lock:
        if must_exist and not os.path.isdir(path):
            return False
        _tools_dirs_in_use[path] = _tools_dirs_in_use.get(path, 0) + 1
        return True


def _release_tools_dir(path: str) -> None:
    path = _valid_agy_tools_dir(path) or path
    with _store_lock:
        left = _tools_dirs_in_use.get(path, 0) - 1
        if left > 0:
            _tools_dirs_in_use[path] = left
        else:
            _tools_dirs_in_use.pop(path, None)


def _remove_agy_tools_dir(path: Any, active: set[str]) -> None:
    """Call with ``_store_lock`` held, so no turn picks the folder up meanwhile."""
    valid = _valid_agy_tools_dir(path)
    if not valid or valid in active or valid in _tools_dirs_in_use:
        return
    try:
        if os.path.isdir(valid):
            shutil.rmtree(valid, ignore_errors=True)
    except OSError:
        pass


def remembered(chat_id: str | None, key: str, model: str, cwd: str, *, rpc: bool = False) -> dict[str, Any] | None:
    if not chat_id:
        return None
    entry = _load_store().get(_session_key(chat_id, rpc=rpc))
    if not isinstance(entry, dict):
        return None
    if (entry.get('harness'), entry.get('model'), entry.get('cwd')) != (key, model, cwd):
        return None
    if not rpc and harness_rpc.is_rpc_key(key) and entry.get('transport') != 'oneshot':
        # Saved before sessions said their transport: may be an ACP session id.
        return None
    return entry


def remember(chat_id: str | None, key: str, model: str, cwd: str, session: str, users: int,
             prompt: str = '', note: str = '', *, rpc: bool = False, tools_dir: str = '') -> None:
    """``note``: digest of the lent-tools note the CLI session was last given."""
    if not chat_id or not session:
        return
    store_key = _session_key(chat_id, rpc=rpc)
    clean_tools_dir = _valid_agy_tools_dir(tools_dir) or ''
    stale_dirs: list[str] = []
    with _store_lock:
        data = _load_store()
        previous = data.get(store_key)
        if isinstance(previous, dict):
            prev_dir = previous.get('tools_dir')
            if prev_dir and prev_dir != clean_tools_dir:
                stale_dirs.append(prev_dir)
        entry: dict[str, Any] = {
            'harness': key, 'model': model, 'cwd': cwd, 'session': session,
            'users': users, 'prompt': prompt, 'note': note,
            'transport': 'rpc' if rpc else 'oneshot', 'at': time.time(),
        }
        if clean_tools_dir:
            entry['tools_dir'] = clean_tools_dir
        data[store_key] = entry
        # Keep the file small: the most recent 500 chats.
        if len(data) > 500:
            def _at(k: str) -> float:
                item = data[k]
                return item.get('at', 0) if isinstance(item, dict) else 0

            for old in sorted(data, key=_at)[:len(data) - 500]:
                evicted = data.pop(old, None)
                if isinstance(evicted, dict) and evicted.get('tools_dir'):
                    stale_dirs.append(evicted['tools_dir'])
        path = _store_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.harness_sessions.', suffix='.tmp')
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump(data, fh)
        os.replace(tmp, path)
        active = {
            v for item in data.values() if isinstance(item, dict)
            for v in (_valid_agy_tools_dir(item.get('tools_dir')),) if v
        }
        # ponytail: rmtree under the global lock; these folders hold one small config file.
        for old_dir in stale_dirs:
            _remove_agy_tools_dir(old_dir, active)


# --- command lines ---------------------------------------------------------------

_EFFORT_SUFFIX = re.compile(r'-(?:minimal|low|medium|high|xhigh|max)$')
# Codex and Copilot CLI clamp 'max' to 'xhigh', matching OpenAI / ChatGPT plan rules.
_CODEX_EFFORTS = {
    'minimal': 'minimal', 'low': 'low', 'medium': 'medium',
    'high': 'high', 'xhigh': 'xhigh', 'max': 'xhigh',
}
_COPILOT_EFFORTS = {
    'none': 'none', 'minimal': 'minimal', 'low': 'low', 'medium': 'medium',
    'high': 'high', 'xhigh': 'xhigh', 'max': 'xhigh',
}

def build_command(key: str, program: str, *, mode: str, model: str, effort: str,
                  resume: str | None, new_session: str | None, cwd: str,
                  tools_url: str | None = None, settings_file: str | None = None,
                  extra_dirs: list[str] | tuple[str, ...] = (),
                  fast: bool = False, fast_settings_file: str | None = None,
                  prompt_file: str | None = None, no_commands: bool = False, ask_reads: bool = False,
                  stream_input: bool = False, no_search: bool = False,
                  ) -> tuple[list[str], dict[str, str]]:
    """(argv, extra environment). The message itself always goes on stdin.

    ``ask_reads`` (Claude Code, 'edit' and 'read_only'): what it would ask
    about goes to the lent MCP server's approve tool too, which asks the person
    about each of them (mode_approver).

    ``tools_url`` is the turn's MCP server with the agent's Cognitrix tools
    (harness_bridge.py). 'ask' mode needs it, and falls back to 'edit' without.
    CLIs that take MCP servers as JSON get it in ``settings_file``, written
    here: JSON in an argument doesn't survive the .cmd wrappers on Windows.
    ``extra_dirs`` are folders besides ``cwd`` the CLI may use (the chat's
    other folders and the apps folder, see extra_folders): each CLI gets its
    own "add a directory" option.
    ``prompt_file`` (Claude Code, OpenCode) adds the agent's instructions to
    the CLI's system prompt; see SYSTEM_PROMPT_HARNESSES.
    ``stream_input`` (Claude Code): the message on stdin is stream-json, so it
    can carry attached images, and stdin stays open for messages the person
    sends while it works (stdin_message, ``stream``).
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
        if stream_input:
            # Messages it reads come back on stdout: how a message the person
            # sends while it works is known to have reached it.
            argv += ['--input-format', 'stream-json', '--replay-user-messages']
        blocked = ['Edit', 'Write', 'NotebookEdit'] if mode == 'read_only' and tools_url else []
        if no_commands:
            blocked += ['Bash']  # read-only commands too: this turn may only look
        if no_search:
            # The chat's files are elsewhere: it finds them with the lent tools.
            blocked += ['Glob', 'Grep']
        if blocked:
            argv += ['--disallowedTools', *blocked]
        if tools_url:
            Path(settings_file).write_text(json.dumps(
                {'mcpServers': {SERVER_NAME: {'type': 'http', 'url': tools_url}}}), encoding='utf-8')
            argv += ['--mcp-config', settings_file, '--allowedTools', f'mcp__{SERVER_NAME}']
            # Process-wide across all MCP servers in this Claude Code subprocess
            # (Claude Code has no per-server timeout flag); follow-up parity for
            # copilot-cli / antigravity-cli can be added once they expose one.
            env['MCP_TOOL_TIMEOUT'] = str(TURN_TIMEOUT * 1000)
        if mode == 'ask' or (ask_reads and tools_url and mode in ('edit', 'read_only')):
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
        # --add-dir belongs to `exec` itself: `exec resume` rejects it, so it
        # goes before the subcommand.
        dirs = [a for d in extra_dirs for a in ('--add-dir', d)]
        if resume:
            argv = [program, 'exec', *dirs, 'resume', '--json', '--skip-git-repo-check',
                    '-c', f'sandbox_mode="{sandbox}"']
        else:
            argv = [program, 'exec', '--json', '--skip-git-repo-check', '--sandbox', sandbox, '-C', cwd, *dirs]
        if model:
            argv += ['-m', model]
        codex_effort = _CODEX_EFFORTS.get(effort)
        if codex_effort:
            argv += ['-c', f'model_reasoning_effort="{codex_effort}"']
        if fast:
            # No quotes (see below): Codex reads a bare word as a string.
            argv += ['-c', 'service_tier=fast']
        if tools_url:
            # Cognitrix does its own asking for these tools, so Codex needn't.
            # No quotes (they don't survive .cmd wrappers): Codex reads a value
            # that isn't valid TOML as a plain string.
            argv += ['-c', f'mcp_servers.{SERVER_NAME}.url={tools_url}',
                     '-c', f'mcp_servers.{SERVER_NAME}.default_tools_approval_mode=approve',
                     '-c', f'mcp_servers.{SERVER_NAME}.tool_timeout_sec={TURN_TIMEOUT}']
        if resume:
            argv += [resume]
        return argv + ['-'], env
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
        copilot_effort = _COPILOT_EFFORTS.get(effort)
        if copilot_effort:
            argv += ['--reasoning-effort', copilot_effort]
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
            config['mcp'] = {SERVER_NAME: {
                'type': 'remote', 'url': tools_url, 'enabled': True, 'oauth': False,
                'timeout': TURN_TIMEOUT * 1000,
            }}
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
                extra_dirs: list[str] | tuple[str, ...], fast: bool = False,
                prompt_file: str | None = None, read_files: list[str] | tuple[str, ...] = (),
                mode: str = 'ask',
                ) -> tuple[list[str], dict[str, str], list[dict[str, Any]]]:
    """(argv, extra environment, MCP servers for the session) for a turn in the
    CLI's protocol mode (harness_rpc.py): 'ask' and 'edit' turns, whose asks
    go to the person, and 'full' ones, which can be steered there.

    ``read_files`` (OpenCode): the turn's attached files, readable without
    asking. OpenCode checks the folder a file is in (``<folder>/*``), so the
    turn's own attachments folder is allowed: it holds nothing else, and the
    data folder around it stays asked about.

    The lent Cognitrix tools reach each CLI the way its one-shot mode gets
    them where that works in protocol mode too (OpenCode's config, Codex's -c options);
    Copilot and Antigravity get them on the ACP session."""
    from cognitrix.providers.harness_bridge import SERVER_NAME

    if key == 'codex':
        argv = [program, 'app-server']
        if tools_url:
            argv += ['-c', f'mcp_servers.{SERVER_NAME}.url={tools_url}',
                     '-c', f'mcp_servers.{SERVER_NAME}.default_tools_approval_mode=approve',
                     '-c', f'mcp_servers.{SERVER_NAME}.tool_timeout_sec={TURN_TIMEOUT}']
        if fast:
            argv += ['-c', 'service_tier=fast']
        return argv, {}, []
    env: dict[str, str] = {}
    servers: list[dict[str, Any]] = []
    dirs = list(extra_dirs)
    if key == 'opencode':
        # Ask before commands, edits, web fetches and anything outside the
        # project; what's inside the chat's folders Cognitrix then allows.
        outside: Any = 'ask'
        if read_files:
            # The last matching rule wins: ask about everything else.
            folders = dict.fromkeys(Path(f).parent.as_posix() for f in read_files)
            outside = {'*': 'ask', **{f'{d}/{tail}': 'allow' for d in folders for tail in ('*', '**')}}
        config: dict[str, Any] = {'permission': {
            'edit': 'ask', 'bash': 'ask', 'webfetch': 'ask', 'external_directory': outside}}
        if mode == 'full':
            # As its one-shot 'full' runs: the chat's other folders open, the
            # rest asked about (and answered by harness.full_approver).
            config['permission'] = {'edit': 'allow', 'bash': 'allow', 'webfetch': 'allow', 'external_directory': {
                '*': 'ask', **(outside if isinstance(outside, dict) else {}),
                **{f"{d.rstrip('/').rstrip(chr(92))}/**": 'allow' for d in extra_dirs}}}
        if prompt_file:
            config['instructions'] = [Path(prompt_file).as_posix()]
        if tools_url:
            config['mcp'] = {SERVER_NAME: {
                'type': 'remote', 'url': tools_url, 'enabled': True, 'oauth': False,
                'timeout': TURN_TIMEOUT * 1000,
            }}
        env['OPENCODE_CONFIG_CONTENT'] = json.dumps(config)
    elif key in ('copilot-cli', 'antigravity-cli') and tools_url:
        # On the session, not agy's per-turn workspace folder: a resumed agy
        # session keeps the folder of the turn that made it, deleted by then,
        # and loses the tools (and call_mcp_tool) for good.
        servers.append({'type': 'http', 'name': SERVER_NAME, 'url': tools_url, 'headers': []})
    elif acp_registry.is_custom_acp_provider(key):
        spec = acp_registry.get_custom_harness(key)
        if spec is None or not spec.enabled:
            raise HarnessError(f'Custom ACP harness {key!r} is not configured or disabled.')
        env.update(spec.env)
        if tools_url:
            servers.append({'type': 'http', 'name': SERVER_NAME, 'url': tools_url, 'headers': []})
    argv = harness_rpc.acp_argv(key, program, model=model, extra_dirs=dirs, effort=effort)
    return argv, env, servers


def stdin_message(key: str, text: str, images: list[Any] | tuple[Any, ...] = (), *, client_composed: bool = False) -> str:
    """What goes on the CLI's stdin for this message.

    Claude Code always reads stream-json (build_command's ``stream_input``):
    one user message, with attached images as image blocks, and more of them
    while it works (steering, see ``stream``)."""
    inline = [i for i in images if getattr(i, 'inline', False)]
    if key == 'claude-code':
        if client_composed and text.lstrip().startswith('/'):
            from cognitrix.providers.base import STEER_NOTE

            text = STEER_NOTE + text
        content: list[dict[str, Any]] = [{'type': 'text', 'text': text}]
        content += [{'type': 'image', 'source': {'type': 'base64', 'media_type': i.mime, 'data': i.data}}
                    for i in inline]
        return json.dumps({'type': 'user', 'message': {'role': 'user', 'content': content}},
                          ensure_ascii=False) + '\n'
    if key == 'antigravity-cli':
        return json.dumps({'event': 'user', 'message': {'content': text}}, ensure_ascii=False) + '\n'
    return text


# --- reading the output ------------------------------------------------------------

@dataclass
class Event:
    """One thing worth showing: text, activity, a tool call, a session id, usage, an error."""
    text: str = ''
    text_separator: bool = False
    """``text`` is a parser-generated message/step separator rather than literal model output."""
    activity: str = ''
    thought_done: bool = False
    """``activity`` is a summary of reasoning that already finished (Codex
    reports it when its reasoning item completes): its time is
    ``thought_ms`` when known, else untimed, never the wait until it arrived."""
    thought_ms: int | None = None
    session: str = ''
    usage: dict[str, int] | None = None
    error: str = ''
    final_text: str = ''
    """A whole message, for CLIs that don't stream deltas (used if no deltas came)."""
    tool: dict[str, Any] | None = None
    """A tool call the CLI made, as a card update (harness_tools.call)."""
    usage_step: bool = False
    """``usage`` is one model call's, to add up, not the whole turn's."""
    turn_end: bool = False
    """The CLI finished a turn (Claude Code's ``result``). A message sent while it
    worked can start one more on the same process, so ``usage`` adds up."""
    steer_ack: str | None = None
    """The CLI took a message the person sent mid-turn (its text): Claude Code
    replaying it as it reads it, a protocol driver as it hands it over."""
    context: int = 0
    """Tokens the CLI's latest model call read: how full its context is."""
    model: str = ''
    """The model the CLI really used, when it says."""
    by_model: dict[str, dict[str, int]] | None = None
    """The turn's usage split by model, when the CLI says (Claude Code)."""
    window: int = 0
    """The context window of the model the CLI used, when it says."""
    windows: dict[str, int] | None = None
    """Each model's context window, when the CLI says (Claude Code)."""
    barrier: Any = None
    """A future to resolve once what was shown so far has gone out (a lent tool is about to show its card)."""
    limits: list[dict[str, Any]] | None = None
    """Plan limit windows the CLI reported (usage/harness_limits.window shape)."""
    limit_out: bool = False
    """The CLI said a plan limit ran out (``limits`` says which, when it does)."""
    not_limit: bool = False
    """The CLI typed its error and it isn't the plan running out (a seconds-long
    throttle, an overloaded server...): its wording must not be read as one."""
    bg_start: tuple[tuple[str, ...], str] | None = None
    """Background work the CLI started (Claude Code's run_in_background command
    or subagent, its task_started): the ids it goes by, and what it is."""
    bg_end: tuple[str, ...] = ()
    """Background work that ended (Claude Code's task_notification): its ids."""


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


def _limit_event(e: dict[str, Any]) -> Event:
    from cognitrix.usage import harness_limits

    rows, rejected = harness_limits.claude_event(e.get('rate_limit_info') or {})
    return Event(limits=rows, limit_out=rejected)


_BG_ID = re.compile(r'running in (?:the )?background with ID: ([\w.-]+)', re.I)


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return ' '.join(str(b.get('text') or '') for b in content if isinstance(b, dict))
    return ''


def parse_line(key: str, line: str) -> list[Event]:
    line = line.strip()
    if key == 'claude-code' and 'rate_limit_event' in line and not line.endswith('}'):
        # Claude Code can write a rate limit event into the middle of another
        # line: keep the event; the broken line is lost either way.
        from cognitrix.usage.harness_limits import _json_lines

        return [_limit_event(o) for o in _json_lines(line) if o.get('type') == 'rate_limit_event']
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
        if t == 'rate_limit_event':
            return [_limit_event(e)]
        if t == 'system' and e.get('subtype') == 'init':
            return [Event(session=str(e.get('session_id') or ''), model=str(e.get('model') or ''))]
        if t == 'system' and e.get('subtype') in ('task_started', 'task_notification'):
            # Background work: after its answer Claude Code waits for it, then
            # answers once more with the outcome (the turn goes on till then).
            ids = tuple(str(e[k]) for k in ('tool_use_id', 'task_id') if e.get(k))
            if not ids:
                return []
            if e.get('subtype') == 'task_started':
                return [Event(bg_start=(ids, _short(e.get('description') or '', 80)))]
            if str(e.get('status') or 'completed') in ('completed', 'failed', 'stopped', 'killed', 'error'):
                return [Event(bg_end=ids)]
            return []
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
                return [Event(text='\n\n', text_separator=True)]
            return []
        if t == 'assistant':
            out = []
            for block in (e.get('message') or {}).get('content') or []:
                if isinstance(block, dict) and block.get('type') == 'tool_use':
                    out.append(_started(block.get('id'), block.get('name') or 'tool', block.get('input')))
                    args = block.get('input') if isinstance(block.get('input'), dict) else {}
                    if args.get('run_in_background') and block.get('id'):
                        what = args.get('description') or args.get('command') or args.get('prompt') or ''
                        out.append(Event(bg_start=((str(block['id']),), _short(what, 80))))
            return out
        if t == 'user':
            content = (e.get('message') or {}).get('content')
            if e.get('isReplay'):
                # A message from stdin, replayed as Claude Code reads it
                # (--replay-user-messages): the sign a steered message got in.
                if isinstance(content, str):
                    return [Event(steer_ack=content)]
                texts = [b.get('text') for b in content or [] if isinstance(b, dict) and b.get('type') == 'text']
                return [Event(steer_ack=str(texts[0] or ''))] if texts else []
            out = []
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get('type') == 'tool_result':
                    out.append(_finished(block.get('tool_use_id'), '', failed=bool(block.get('is_error')),
                                         result=block.get('content')))
                    # "Command running in background with ID: b1x2": the id its
                    # task_notification goes by.
                    moved = _BG_ID.search(_result_text(block.get('content')))
                    if moved and block.get('tool_use_id'):
                        out.append(Event(bg_start=((str(block['tool_use_id']), moved.group(1)), '')))
            return out
        if t == 'result':
            counts = _claude_counts(e.get('usage') or {})
            models = {str(name): u for name, u in (e.get('modelUsage') or {}).items() if isinstance(u, dict)}
            by_model = {name: _claude_counts(u, camel=True) for name, u in models.items()} or None
            windows = {name: _int(u.get('contextWindow')) for name, u in models.items() if _int(u.get('contextWindow'))}
            events = [Event(session=str(e.get('session_id') or ''), usage=counts, by_model=by_model,
                            windows=windows or None, turn_end=True)]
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
            return [Event(activity=(item.get('text') or '') + '\n', thought_done=True)]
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
            failed, result = harness_tools.mcp_result(item)
            return [_finished(iid, tool, args, server=server, failed=failed, result=result)]
        if kind == 'collab_tool_call' and t in ('item.started', 'item.completed'):
            tool, args, failed, result = harness_tools.codex_collab(item)
            if not done:
                return [_started(iid, tool, args)]
            return [_finished(iid, tool, args, failed=failed, result=result)]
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
                return [Event(text='\n\n', text_separator=True)] if body.get('state') == 'DONE' else []
            if step == 'tool' and str(body.get('state') or '').upper() in ('DONE', 'ERROR', 'FAILED'):
                tool = body.get('tool_info') or {}
                name = str(tool.get('name') or body.get('tool_name') or 'tool')
                cid = body.get('step_id') or tool.get('id') or body.get('id') or body.get('step_index')
                err = tool.get('error') or body.get('error')
                state = str(body.get('state') or '').upper()
                err_msg = harness_tools.result_text(err) if err not in (None, '', {}, [], False) else ''
                failed = bool(err_msg) or (err not in (None, '', {}, [], False)) or state in ('ERROR', 'FAILED')
                if failed and not err_msg:
                    err_msg = f'{harness_tools.label(name)} failed (no error message from Antigravity CLI).'
                return [_started(cid, name, tool.get('parameters')),
                        _finished(cid, name, tool.get('parameters'), failed=failed,
                                  result=err_msg if failed else (tool.get('result') or tool.get('output')))]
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

_live: list[tuple[str, subprocess.Popen]] = []
_live_lock = threading.Lock()


def running_count(program: str | None) -> int:
    """How many CLI runs of ``program`` are going now (harness_updates asks
    before replacing the program under them)."""
    if not program:
        return 0
    want = os.path.normcase(os.path.realpath(program))
    with _live_lock:
        _live[:] = [(p, proc) for p, proc in _live if proc.poll() is None]
        return sum(1 for p, _ in _live if p == want)


def _spawn(argv: list[str], stdin_text: str | None, cwd: str, env_extra: dict[str, str],
           loop: asyncio.AbstractEventLoop, queue: asyncio.Queue, *, keep_open: bool = False) -> subprocess.Popen:
    """Start the CLI; a thread feeds its stdout lines (then None) to ``queue``.

    ``stdin_text`` is written and stdin closed, unless ``keep_open``: then more
    goes in with ``_write_stdin`` and ``_close_stdin`` ends it (Claude Code
    reading messages sent while it works). None keeps stdin open for a
    protocol conversation (harness_rpc.Peer writes to it)."""
    from cognitrix.common.shell import _group_kwargs, child_env

    env = child_env()
    env.update(env_extra)
    proc = subprocess.Popen(
        argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        **_group_kwargs(),
    )
    with _live_lock:
        _live.append((os.path.normcase(os.path.realpath(argv[0])), proc))
    errors: list[str] = []

    proc.stdin_lock = threading.Lock()  # type: ignore[attr-defined]

    def write() -> None:
        with proc.stdin_lock:  # type: ignore[attr-defined]
            try:
                proc.stdin.write(stdin_text.encode('utf-8'))
                if keep_open:
                    proc.stdin.flush()
                else:
                    proc.stdin.close()
            except (OSError, ValueError):
                pass

    proc.exited = threading.Event()  # type: ignore[attr-defined]
    # Set once the turn stops reading: the pipes are still drained to the end
    # (so the CLI never blocks on a full pipe), but nothing goes to a loop
    # that may have closed by then.
    proc.detached = False  # type: ignore[attr-defined]

    def post(item: str | None) -> None:
        if proc.detached or loop.is_closed():  # type: ignore[attr-defined]
            return
        try:
            loop.call_soon_threadsafe(queue.put_nowait, item)
        except RuntimeError:  # the loop closed meanwhile
            proc.detached = True  # type: ignore[attr-defined]

    def read_err() -> None:
        try:
            for raw in proc.stderr:
                if len(errors) < 200:
                    errors.append(raw.decode('utf-8', 'replace').rstrip())
        except (OSError, ValueError):
            pass

    def read_out() -> None:
        try:
            for raw in proc.stdout:
                post(raw.decode('utf-8', 'replace'))
        except (OSError, ValueError):
            pass
        proc.wait()
        with _live_lock:
            _live[:] = [(p, other) for p, other in _live if other is not proc]
        err_thread.join(timeout=5)
        # Reaped: its pipes are let go of too, not only when the Popen is collected.
        pipes = [proc.stdout] if err_thread.is_alive() else [proc.stdout, proc.stderr]
        for pipe in pipes:
            try:
                if pipe is not None:
                    pipe.close()
            except (OSError, ValueError):
                pass
        try:
            with proc.stdin_lock:  # type: ignore[attr-defined]
                if proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.close()
        except (OSError, ValueError, AttributeError):
            pass
        proc.exited.set()  # type: ignore[attr-defined]
        post(None)

    err_thread = threading.Thread(target=read_err, daemon=True)
    if stdin_text is not None:
        threading.Thread(target=write, daemon=True).start()
    err_thread.start()
    threading.Thread(target=read_out, daemon=True).start()
    proc.stderr_lines = errors  # type: ignore[attr-defined]
    return proc


def _write_stdin(proc: subprocess.Popen, text: str) -> bool:
    """More for a CLI started with ``keep_open`` (blocking: run it in a thread). False once it can't take it."""
    with proc.stdin_lock:  # type: ignore[attr-defined]
        if proc.poll() is not None or proc.stdin.closed:
            return False
        try:
            proc.stdin.write(text.encode('utf-8'))
            proc.stdin.flush()
            return True
        except (OSError, ValueError):
            return False


def _close_stdin(proc: subprocess.Popen) -> None:
    with proc.stdin_lock:  # type: ignore[attr-defined]
        try:
            if not proc.stdin.closed:
                proc.stdin.close()
        except (OSError, ValueError):
            pass


def _sum_counts(a: dict[str, int] | None, b: dict[str, int] | None) -> dict[str, int] | None:
    if not a or not b:
        return dict(b or a or {}) or None
    return {k: _int(a.get(k)) + _int(b.get(k)) for k in {*a, *b}}


def full_approver(cwd: str, read_roots: list[Any], write_roots: list[Any], *, extra_roots: Any = None) -> Any:
    """Answers what a CLI asks in a 'full' protocol-mode run, with nobody asked.

    Commands and the rest are allowed, as its one-shot flags allowed them. Files
    keep the chat's folders as their limits: changes only inside the folders
    it may write (never a read-only one), reads only inside the chat's folders."""
    from cognitrix.common.folders import is_blocked

    def _current_roots() -> tuple[list[Any], list[Any]]:
        if not callable(extra_roots):
            return read_roots, write_roots
        try:
            more_read, more_write = extra_roots()
        except Exception:  # noqa: BLE001
            return read_roots, write_roots
        return [*read_roots, *(more_read or ())], [*write_roots, *(more_write or ())]

    def inside(path: Any, roots: list[Any]) -> bool:
        full = path if os.path.isabs(str(path)) else os.path.join(cwd, str(path))
        lexical = os.path.abspath(str(full))
        resolved = os.path.realpath(lexical)
        resolved_path = Path(resolved)
        for root in roots:
            real_root = os.path.realpath(str(root))
            if not ((_within(lexical, root) or _within(lexical, real_root)) and _within(resolved, real_root)):
                continue
            if is_blocked(resolved_path) and not is_blocked(Path(real_root)):
                continue
            return True
        return False

    async def answer(name: str, params: dict[str, Any]) -> tuple[bool, str]:
        cur_read, cur_write = _current_roots()
        if name in ('Write', 'Delete'):
            path = params.get('file_path')
            if not path or not inside(path, cur_write):
                return False, "That file is outside the folders this chat may change."
        elif name in ('Read', 'Grep'):
            paths = params.get('paths') or []
            if not paths or not all(inside(p, cur_read) for p in paths):
                return False, "That is outside this chat's folders."
        return True, ''
    return answer


STEER_POLL = 0.5
"""Seconds between looks for messages the person sent while the CLI works."""


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            from cognitrix.common.shell import kill_tree

            kill_tree(proc)
        except Exception:  # noqa: BLE001
            proc.kill()


# How long a CLI that has answered may take to exit by itself (saving its
# session, stop hooks) before it is stopped.
EXIT_GRACE_S = 60

# CLIs that answered and are closing down, by chat. Each stays listed until
# it has really exited (its reader thread sets ``proc.exited``), so every
# caller waiting for it (the chat's next turn, its folder comparison) waits
# on the same signal, and a cancelled waiter takes nobody's guard away.
_EXITING: dict[str, subprocess.Popen] = {}
_exiting_lock = threading.Lock()


def _exited_event(proc: subprocess.Popen) -> threading.Event:
    event = getattr(proc, 'exited', None)
    if event is None:  # not started by _spawn
        event = threading.Event()
        if proc.poll() is not None:
            event.set()
        proc.exited = event  # type: ignore[attr-defined]
    return event


async def wait_exited(chat_id: str | None, timeout: float = EXIT_GRACE_S) -> bool:
    """Wait up to ``timeout`` for the chat's closing CLI to exit. True when
    none is closing (any more)."""
    if not chat_id:
        return True
    with _exiting_lock:
        proc = _EXITING.get(chat_id)
    if proc is None:
        return True
    event = _exited_event(proc)
    if event.is_set():
        return True
    return await asyncio.to_thread(event.wait, timeout)


async def _wait_exited(chat_id: str | None) -> None:
    """Before a chat's next CLI starts: the last one has finished saving its
    session, or is stopped."""
    if not await wait_exited(chat_id, EXIT_GRACE_S):
        with _exiting_lock:
            proc = _EXITING.get(chat_id or '')
        if proc is not None:
            _stop(proc)
            await asyncio.to_thread(_exited_event(proc).wait, 10)


def _exit_later(proc: subprocess.Popen, chat_id: str | None = None) -> None:
    """Let a CLI that already answered exit on its own, off the turn."""
    event = _exited_event(proc)
    if chat_id:
        with _exiting_lock:
            _EXITING[chat_id] = proc

    def wait() -> None:
        try:
            if not event.wait(EXIT_GRACE_S):
                logger.warning('A coding agent CLI was still running %ss after it answered; stopped it',
                               EXIT_GRACE_S)
                _stop(proc)
                event.wait(10)
        except Exception:  # noqa: BLE001
            _stop(proc)
        finally:
            if chat_id:
                with _exiting_lock:
                    if _EXITING.get(chat_id) is proc:
                        del _EXITING[chat_id]

    threading.Thread(target=wait, name='cli-exit', daemon=True).start()


_STDERR_FLAG_LINE_RE = re.compile(r'^\s*-{1,2}[A-Za-z0-9]')


def _stderr_hint(proc: subprocess.Popen) -> str:
    lines = [ln for ln in getattr(proc, 'stderr_lines', []) if ln.strip()]
    for ln in reversed(lines):
        if _STDERR_FLAG_LINE_RE.match(ln):
            continue
        low = ln.lower()
        if any(w in low for w in ('login', 'log in', 'sign in', 'auth', 'unauthor', 'credential', 'api key')):
            return ln.strip()[:300]
    return lines[-1].strip()[:300] if lines else ''


class _CliTimer:
    """Outer timing for one coding-agent CLI turn, paralleling base.StreamTimer.

    Marks process/driver start (``open_ms``), first CLI event
    (``first_event_ms``), first visible assistant text chunk (``ttft_ms``) and
    total duration (``stream_ms``). ``whole_message`` records whether visible
    text arrived buffered as a complete message (``pending`` / ``final_text``)
    rather than streamed incrementally. ``finish()`` logs once on
    ``cognitrix.log`` and writes one ``model_call`` record to ``timing.jsonl``
    (tagged ``cli=True`` and including ``completion_tokens`` when the CLI
    reported usage).
    """

    __slots__ = (
        'provider', 'model', 'session', 'started', 'opened', 'first_event',
        'first_text', 'whole_message', 'service_tier', 'done',
    )

    def __init__(self, provider: str, model: str = '', session: str | None = None):
        self.provider = str(provider or '')
        self.model = str(model or '')
        self.session = str(session) if session else None
        self.started = time.monotonic()
        self.opened: float | None = None
        self.first_event: float | None = None
        self.first_text: float | None = None
        self.whole_message: bool = False
        self.service_tier: str | None = None
        self.done: dict[str, Any] | None = None

    def open(self) -> None:
        if self.opened is None:
            self.opened = time.monotonic()

    def event(self, at: float | None = None) -> None:
        if self.first_event is None:
            self.first_event = time.monotonic() if at is None else at

    def text(self, at: float | None = None, *, whole_message: bool = False) -> None:
        if self.first_text is None:
            self.first_text = time.monotonic() if at is None else at
            self.whole_message = bool(whole_message)
            if self.first_event is None:
                self.first_event = self.first_text

    def tier(self, value: Any) -> None:
        if value and isinstance(value, str):
            self.service_tier = value

    def _ms(self, at: float | None) -> int | None:
        return None if at is None else max(0, int(round((at - self.started) * 1000)))

    def finish(
        self, *, error: bool = False, usage: dict[str, Any] | None = None, model: str = '',
    ) -> dict[str, Any]:
        """The timing fields; logged and emitted once, the first time called."""
        if self.done is not None:
            return self.done
        resolved_model = str(model or self.model or '')
        fields: dict[str, Any] = {
            'open_ms': self._ms(self.opened),
            'first_event_ms': self._ms(self.first_event),
            'ttft_ms': self._ms(self.first_text),
            'stream_ms': self._ms(time.monotonic()),
        }
        if self.service_tier:
            fields['service_tier'] = self.service_tier
        if self.whole_message:
            fields['whole_message'] = True
        self.done = fields
        logger.info(
            'Model call timing: provider=%s model=%s open_ms=%s first_event_ms=%s ttft_ms=%s stream_ms=%s '
            'service_tier=%s%s%s',
            self.provider, resolved_model, fields['open_ms'], fields['first_event_ms'], fields['ttft_ms'],
            fields['stream_ms'], self.service_tier or '-',
            ' whole_message=1' if self.whole_message else '',
            ' error=1' if error else '',
        )
        try:
            from cognitrix.common import timing_log

            counts = usage if isinstance(usage, dict) else {}
            timing_log.emit('model_call', session=self.session, **{
                'provider': self.provider, 'model': resolved_model, **fields,
                'service_tier': self.service_tier, 'error': bool(error),
                'cli': True, 'whole_message': bool(self.whole_message),
                **{k: counts.get(k) for k in (
                    'prompt_tokens', 'completion_tokens', 'cached_tokens', 'cache_write_tokens',
                )},
            })
        except Exception:
            pass
        return fields


STARTUP_RETRY_DELAYS: tuple[float, ...] = (2.0, 4.0)
"""Backoff delays (seconds) for transient CLI startup auth/network failures
before any assistant output or tool execution occurs (e.g. OS wake from sleep)."""

_TRANSIENT_STARTUP_RE = re.compile(
    r'authentication required|authentication failed|authentication[_ ]error'
    r'|not logged in|please (?:run /login|log ?in|sign ?in)|sign in to|login required'
    r'|unauthori[sz]ed|oauth|token refresh|refresh token|credential|keychain|keyring'
    r'|network(?: is)? unreachable|no internet|offline|not connected'
    r'|connection (?:error|refused|reset|closed|aborted|timed out)'
    r'|could not connect|failed to connect|unable to connect|fetch failed'
    r'|econnrefused|econnreset|enetunreach|ehostunreach|etimedout|eai_again|enotfound'
    r'|getaddrinfo|name or service not known|temporary failure in name resolution'
    r'|\b(?:dns|tls|ssl)\b|socket hang up|timed out|timeout'
    r'|service unavailable|bad gateway|gateway time-?out|\b50[234]\b|\b529\b|overloaded',
    re.I,
)


class _RetryableStartupError(RuntimeError):
    """Internal signal to retry a CLI attempt that failed cleanly at startup."""


def _startup_retry_delays() -> tuple[float, ...]:
    return tuple(max(0.0, float(d)) for d in STARTUP_RETRY_DELAYS)


def _is_transient_startup_error(detail: str, *, typed_other: bool = False) -> bool:
    """True for transient CLI startup auth/OAuth/network failures safe to retry
    before any assistant output or tool execution has started. Never retries
    quota/usage-limit/billing errors or invalid CLI argument errors."""
    text = str(detail or '').strip()
    if not text:
        return False
    if not typed_other:
        try:
            if _limits().limit_hit(text):
                return False
        except Exception:  # noqa: BLE001
            pass
    try:
        from cognitrix.providers import backup as _backup

        if _backup.is_billing_or_quota_error(text):
            return False
    except Exception:  # noqa: BLE001
        pass
    return bool(_TRANSIENT_STARTUP_RE.search(text))


_PROCESS_SCOPED_MCP_KEYS: frozenset[str] = frozenset({'codex', 'opencode'})
_POOL_ENV_EXACT_KEYS: frozenset[str] = frozenset({
    'HOME', 'USERPROFILE', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME', 'XDG_CACHE_HOME',
    'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY', 'SSL_CERT_FILE', 'SSL_CERT_DIR', 'NODE_EXTRA_CA_CERTS',
    'AWS_PROFILE', 'AWS_DEFAULT_REGION', 'AWS_REGION', 'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN',
    'GOOGLE_APPLICATION_CREDENTIALS', 'GOOGLE_CLOUD_PROJECT', 'GCLOUD_PROJECT', 'CLOUDSDK_CONFIG',
    'GH_TOKEN', 'GITHUB_TOKEN', 'GH_HOST', 'GH_CONFIG_DIR', 'COPILOT_GITHUB_TOKEN',
    'CODEX_HOME', 'OPENAI_BASE_URL', 'OPENAI_ORG_ID', 'OPENAI_PROJECT',
    'ANTHROPIC_BASE_URL', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CONFIG_DIR',
    'OPENCODE_CONFIG', 'OPENCODE_CONFIG_DIR', 'OPENCODE_CONFIG_CONTENT',
    'GEMINI_CLI_HOME', 'ANTIGRAVITY_HOME', 'AGY_HOME',
})
_POOL_ENV_PREFIXES: tuple[str, ...] = (
    'OPENAI_', 'ANTHROPIC_', 'CLAUDE_', 'CODEX_', 'COPILOT_', 'OPENCODE_',
    'GEMINI_', 'GOOGLE_API_', 'GOOGLE_GENAI_', 'ANTIGRAVITY_', 'AGY_',
    'OPENROUTER_', 'AZURE_OPENAI_', 'VERTEX_',
)
_POOL_ENV_SUFFIXES: tuple[str, ...] = (
    '_API_KEY', '_AUTH_TOKEN', '_ACCESS_TOKEN', '_BASE_URL', '_ENDPOINT',
)


def _pool_env_for_hash(env_extra: dict[str, str] | None) -> dict[str, str]:
    """Relevant ambient ``child_env()`` credential/config keys merged with ``env_extra``."""
    merged: dict[str, str] = {}
    try:
        from cognitrix.common.shell import child_env

        base = child_env()
    except Exception:  # noqa: BLE001
        base = {}
    for k, v in base.items():
        up = str(k).upper()
        if (
            up in _POOL_ENV_EXACT_KEYS
            or up.startswith(_POOL_ENV_PREFIXES)
            or up.endswith(_POOL_ENV_SUFFIXES)
        ):
            merged[str(k)] = str(v)
    if env_extra:
        for k, v in env_extra.items():
            merged[str(k)] = str(v)
    return merged


def _pool_caller_id(info: TurnInfo | None, ctx_now: Any, chat_id: str | None) -> str:
    """Deterministic caller/chat/agent isolation key for warm process pooling."""
    qctx = None
    try:
        from cognitrix.questions.broker import question_turn_ctx

        qctx = question_turn_ctx.get()
    except Exception:  # noqa: BLE001
        pass
    user = str(
        (getattr(qctx, 'user_key', '') if qctx is not None else '')
        or (getattr(ctx_now, 'user_id', '') if ctx_now is not None else '')
        or ''
    ).strip()
    chat = str(
        (info.chat if info is not None else '')
        or chat_id
        or (getattr(qctx, 'session_id', '') if qctx is not None else '')
        or (getattr(ctx_now, 'session_id', '') if ctx_now is not None else '')
        or ''
    ).strip()
    agent = str(
        (getattr(ctx_now, 'agent_id', '') if ctx_now is not None else '')
        or (getattr(qctx, 'agent_name', '') if qctx is not None else '')
        or ''
    ).strip()
    parts = [p for p in (f'u:{user}' if user else '', f'a:{agent}' if agent else '', f'c:{chat}' if chat else '') if p]
    return '|'.join(parts)


def _tools_hash(lent: list[dict[str, Any]], *, has_approve: bool) -> str:
    """Deterministic digest of lent MCP tool names/schemas and approval exposure."""
    if not lent and not has_approve:
        return ''
    items = sorted(
        (
            str(t.get('name') or ''),
            str(t.get('source_name') or ''),
            str(t.get('description') or ''),
            t.get('input_schema') if isinstance(t.get('input_schema'), dict) else {},
        )
        for t in lent
    )
    payload = json.dumps(
        {'tools': items, 'approve': bool(has_approve)},
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    ).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()


def _make_pool_key(**kwargs: Any) -> harness_pool.PoolKey:
    """Build ``PoolKey``, passing optional fields only when accepted by its signature."""
    params = inspect.signature(harness_pool.PoolKey).parameters
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    filtered = kwargs if accepts_var_kw else {k: v for k, v in kwargs.items() if k in params}
    return harness_pool.PoolKey(**filtered)


def _rebind_bridge(bridge: Any, **kwargs: Any) -> None:
    """Call ``bridge.rebind(...)``, passing optional kwargs (e.g. ``rotate_token``) when supported."""
    rebind = bridge.rebind
    params = inspect.signature(rebind).parameters
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    filtered = kwargs if accepts_var_kw else {k: v for k, v in kwargs.items() if k in params}
    rebind(**filtered)


def _strip_steer_note(text: str) -> str:
    """Strip the leading ``STEER_NOTE`` header added by ``_CliSteering.take()``."""
    from cognitrix.providers.base import STEER_NOTE

    if text.startswith(STEER_NOTE):
        return text[len(STEER_NOTE):]
    return text


async def stream(llm: Any, messages: list[dict[str, Any]], effort: str = '') -> AsyncIterator[LLMResponse]:
    """Run one chat turn on the CLI, yielded like base.py's stream handler."""
    key = str(llm.provider).lower()
    harness = get_harness(key)
    if harness is None:
        raise KeyError(key)
    raw_model = str(getattr(llm, 'model', '') or '').strip()
    model = '' if (raw_model in ('default', 'auto') and key != 'copilot-cli') else raw_model
    timer = _CliTimer(key, model)
    retry_delays = _startup_retry_delays()
    try:
        for attempt in range(len(retry_delays) + 1):
            can_retry = attempt < len(retry_delays)
            attempt_iter = _stream_attempt(llm, messages, effort, timer=timer, can_retry=can_retry)
            try:
                try:
                    async for item in attempt_iter:
                        yield item
                    return
                finally:
                    aclose = getattr(attempt_iter, 'aclose', None)
                    if aclose is not None:
                        await aclose()
            except _RetryableStartupError as exc:
                delay = retry_delays[attempt]
                logger.warning(
                    '%s startup failed (%s); retrying in %.1fs (attempt %d/%d)',
                    harness.label, exc, delay, attempt + 1, len(retry_delays),
                )
                if delay > 0:
                    await asyncio.sleep(delay)
    finally:
        if timer.done is None:
            timer.finish(error=True)


async def _stream_attempt(
    llm: Any,
    messages: list[dict[str, Any]],
    effort: str = '',
    *,
    timer: _CliTimer,
    can_retry: bool = False,
) -> AsyncIterator[LLMResponse]:
    """One CLI process attempt; raises _RetryableStartupError on a retryable
    startup failure before any output or tool execution."""
    from cognitrix.providers.base import record_usage

    key = str(llm.provider).lower()
    harness = get_harness(key)
    if harness is None:
        raise KeyError(key)
    raw_model = str(getattr(llm, 'model', '') or '').strip()
    model = '' if (raw_model in ('default', 'auto') and key != 'copilot-cli') else raw_model
    response = LLMResponse()
    proc: subprocess.Popen | None = None
    driver: Any = None
    peer: Any = None
    reading: asyncio.Task | None = None
    pooled: harness_pool.PooledProcess | None = None
    pooled_reused = False
    turn_succeeded = False
    helpers: list[asyncio.Task] = []
    bridge: Any = None
    settings_file: str | None = None
    keep_settings_dir = False
    held_tools_dir: str | None = None
    prompt_file: str | None = None
    in_reasoning = False
    steer: Any = None
    handed: list[tuple[list[Any], str]] = []
    """Messages handed to the CLI that it hasn't shown it took yet (steer_ack)."""
    answered = False
    """Claude Code gave its result and was told nothing more is coming."""
    emitted_any = False
    lent_called = False
    retrying = False
    preflight_notes: list[str] = []
    calls = 0
    running: dict[str, dict[str, Any]] = {}
    lent_ids: set[str] = set()
    background: list[tuple[set[str], list[str]]] = []
    steered = 0
    pending = ''
    final_text = ''
    info: TurnInfo | None = None
    chat_id: str | None = None
    usage: dict[str, int] | None = None
    by_model: dict[str, dict[str, int]] | None = None
    step_models: dict[str, dict[str, int]] = {}
    used_model = ''

    def _resolved_model() -> str:
        main = used_model or model
        split = by_model or (step_models or None)
        if split:
            biggest = max(split, key=lambda m: split[m].get('prompt_tokens', 0))
            return (main if main in split else biggest) or main
        return main

    def _has_progress() -> bool:
        return bool(
            emitted_any
            or calls > 0
            or lent_ids
            or lent_called
            or running
            or background
            or handed
            or steered > 0
            or (response.llm_response or '').strip()
            or pending.strip()
            or final_text.strip()
        )

    def _take_preflight() -> LLMResponse | None:
        nonlocal in_reasoning
        if not preflight_notes:
            return None
        notes = ''.join(preflight_notes)
        preflight_notes.clear()
        response.add_reasoning_chunk(notes)
        response.current_chunk = ('' if in_reasoning else '<think>') + notes
        in_reasoning = True
        return response

    def fail(msg: str, *, after_progress: bool = False) -> LLMResponse:
        from cognitrix.providers import backup as _backup

        fields = timer.finish(error=True, usage=usage, model=_resolved_model())
        err = LLMResponse(llm_response=msg, error=msg, timing=dict(fields))
        err.current_chunk = msg
        err.current_chunk_is_reasoning = False
        err.current_text = msg
        err.current_reasoning = ''
        if after_progress:
            _backup.mark_after_progress(err)
        return err

    try:
        from cognitrix.common import folders as folder_paths
        from cognitrix.common.process_security import HostProcessAccessError, require_host_process_authority
        from cognitrix.tools.utils import current_execution_context

        info = turn.get()
        if info is not None:
            # Only this call reads the person's messages: not a side call made
            # later in the same turn (a summary of the chat on the same CLI).
            steer, info.steer = info.steer, None
            if info.chat or info.session_id:
                timer.session = str(info.chat or info.session_id)
        ctx_now = current_execution_context()
        host_mode = info.host_process_mode if info is not None else ctx_now.host_process_mode
        # The turn's own restriction comes with the turn (a background turn's
        # context is not this one's).
        look_only = bool(info.read_only if info is not None else getattr(ctx_now, 'read_only', False))
        if look_only and key not in NO_COMMAND_HARNESSES:
            yield fail(f'{harness.label} can still run commands when it only reads, and this turn may only look. '
                       'Give this part to an agent on a model provider instead.')
            return
        try:
            require_host_process_authority(host_mode)
        except HostProcessAccessError:
            from cognitrix.tools.utils import HostProcessMode, signed_in_host_process_mode

            # A look-only turn (a swarm reviewer) is denied shell access, but on
            # the person's own computer the CLI may still run, read only and
            # without commands.
            if not (look_only and signed_in_host_process_mode() != HostProcessMode.DENY):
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
        if look_only:
            mode = 'read_only'  # never changes files or runs commands in a look-only turn
        chat_folders = (
            tuple(info.live_folders()) if info is not None and callable(info.live_folders)
            else tuple(info.folders) if info is not None and info.folders
            else folder_paths.active_folders()
        )
        primary = next((f for f in chat_folders if getattr(f, 'primary', False)), chat_folders[0] if chat_folders else None)
        cwd = str(primary.root) if primary is not None else str(folder_paths.primary_folder())
        elsewhere = info.works_elsewhere if info is not None else ''
        # The chat's files and commands are somewhere else (the sandbox, a
        # paired PC) while the CLI runs on this computer. It still does the
        # work, there: Cognitrix lends it its own shell and file tools, which
        # run in that place (ELSEWHERE_TOOLS), and the CLI's own are kept from
        # changing this computer's copies of the folders.
        works_there = bool(elsewhere) and not look_only and mode != 'read_only' and key not in NO_TOOL_HARNESSES \
            and info is not None and info.call_tool is not None
        if elsewhere and mode != 'read_only':
            # Resolved before any folder goes to the CLI.
            mode = 'read_only'
            if not works_there:
                note = (f"This chat's files and commands are on {elsewhere}, and {harness.label} runs on this "
                        "computer, so it only reads here.\n")
                preflight_notes.append(note)
        elif primary is not None and mode != 'read_only' and not primary.writable:
            mode = 'read_only'
            note = f"'{primary.label}' is read only in this chat, so {harness.label} can't change files.\n"
            preflight_notes.append(note)

        chat_id = info.session_id if info is not None else None
        instructions, earlier, new_message, users = split_prompt(messages)
        # Files and images the person attached this turn (the server's grants,
        # not the message text): copied where the CLI can read them, and named
        # in the message (harness_attach.py).
        try:
            from cognitrix.providers.base import sees_images

            inline_ok = sees_images(llm)
            attached = await harness_attach.stage(
                inline_images=inline_ok,
                documents=info.documents if info is not None else None,
                chat=info.chat if info is not None else '')
        except Exception:  # noqa: BLE001 - the turn still goes ahead without them
            logger.warning('Could not save the attachments for %s', harness.label, exc_info=True)
            attached = []
        if info is not None and info.images:
            try:
                from cognitrix.providers.base import sees_images

                inline_ok = sees_images(llm)
                extra_attached = await _stage_turn_inline_images(
                    info.images,
                    inline_images=inline_ok,
                    chat=info.chat or (info.session_id or 'chat'),
                    folder=Path(harness_attach.folder_of(attached)) if attached else None,
                )
                if extra_attached:
                    attached = [*attached, *extra_attached]
            except Exception:  # noqa: BLE001 - preserve already-staged attachments
                logger.warning('Could not save inline turn images for %s', harness.label, exc_info=True)
        if attached:
            new_message += '\n\n' + harness_attach.note(attached, inline_images=key == 'claude-code')

        # A read-only folder inside a writable one: the CLIs only take whole
        # folders, so Cognitrix answers this turn's file changes (or, with
        # nobody to answer, the turn only reads).
        nested = nested_read_only(chat_folders) if mode != 'read_only' else []
        approver = info.approve if info is not None else None
        if nested and mode in ('edit', 'full'):
            inner, outer = nested[0]
            if _is_ask_harness(key) and approver is not None:
                approver, mode = checked_approver(approver, mode), 'ask'
                note = (f"'{inner.label}' is read only inside '{outer.label}', so Cognitrix checks "
                        f"each change {harness.label} makes this turn.\n")
            else:
                mode = 'read_only'
                note = (f"'{inner.label}' is read only inside '{outer.label}', and {harness.label} can't "
                        "keep out of it on its own, so it only reads this turn.\n")
            preflight_notes.append(note)
        can_ask = mode == 'ask' and _is_ask_harness(key) and info is not None and approver is not None
        extra_dirs, held = extra_folders(chat_folders, cwd, mode if mode != 'ask' or can_ask else 'edit', key)
        # Lend the CLI this agent's own tools for the turn (harness_bridge.py),
        # and its file reading tools for read-only folders the CLI isn't given.
        lent = (lendable(list(info.tools),
                         also=ELSEWHERE_TOOLS if works_there else READ_TOOLS if held else frozenset())
                if info is not None and info.call_tool is not None and key not in NO_TOOL_HARNESSES else [])
        if works_there and not any(t['name'].lower() in ('write', 'edit', 'bash') for t in lent):
            works_there = False  # nothing to change files with was lent: it only reads
        asking = can_ask and key in PROMPT_TOOL_HARNESSES
        # Every CLI asks about some things in its 'edit' runs too (Claude Code
        # before reading outside its folders, for one). With nobody to ask, a
        # one-shot run refuses ("haven't granted it yet"), so those asks go to
        # the person as Cognitrix cards, as in 'ask' runs. Read-only runs keep
        # each CLI's own read-only mode (READ_ONLY_FORWARDED).
        forwarded = approver is not None and (
            (mode == 'edit' and _is_forwarded_harness(key))
            or (mode == 'read_only' and key in READ_ONLY_FORWARDED))
        asks_reads = forwarded and key in PROMPT_TOOL_HARNESSES
        # The other CLIs ask over their own protocol, for this turn (harness_rpc.py).
        # 'full' runs use it too: a message the person sends while the CLI works
        # reaches it only there (``steer`` below). Custom ``acp:*`` harnesses
        # always run over ACP RPC (they have no one-shot CLI dialect).
        custom_acp = acp_registry.is_custom_acp_provider(key)
        custom_spec = acp_registry.get_custom_harness(key) if custom_acp else None
        custom_auth_method = (custom_spec.auth_method if custom_spec is not None else '').strip()
        autonomous = mode == 'full' and harness_rpc.is_rpc_key(key)
        rpc = ((can_ask or forwarded) and harness_rpc.is_rpc_key(key)) or autonomous or custom_acp
        known = remembered(chat_id, key, model, cwd, rpc=rpc)
        digest = prompt_digest(instructions)
        note_digest = known.get('note', '') if known else ''
        # An edited prompt starts a new CLI session with the chat so far: the
        # CLIs keep the prompt a session started with when they resume it.
        # (Sessions saved before the digest was kept count as unchanged.)
        if (known and known.get('users') == users - 1 and known.get('session')
                and known.get('prompt', digest) == digest):
            resume, text = known['session'], new_message
        else:
            resume, text = None, first_message(instructions, earlier, new_message)
        new_session = str(uuid.uuid4()) if harness.resumes_with_new_id and not resume else None
        if custom_acp and mode == 'read_only':
            turn_approver = mode_approver(approver, harness.label, 'read_only') if approver is not None else None
        else:
            turn_approver = mode_approver(approver, harness.label, mode) if forwarded else approver
        loop = asyncio.get_running_loop()
        events: asyncio.Queue = asyncio.Queue()
        need_bridge = bool(lent or asking or asks_reads)
        call_lent = None
        if need_bridge:
            real_call = info.call_tool

            async def _call_lent(name: str, arguments: dict[str, Any]) -> Any:
                nonlocal lent_called
                lent_called = True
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

            call_lent = _call_lent
        bridge_approve = approver if asking else turn_approver if asks_reads else None
        # Compute preliminary pool key for warm RPC process lookup before starting
        # a new loopback MCP Bridge or spawning a fresh CLI subprocess.
        caller_id = _pool_caller_id(info, ctx_now, chat_id)
        pool_eligible = harness_pool.pool.can_pool(key, rpc=rpc)
        # Codex passes the loopback bridge URL in startup argv; without a caller
        # or resumed session identity, never pool a bridge-enabled Codex process
        # across unrelated chats.
        if key == 'codex' and need_bridge and not caller_id and not resume:
            pool_eligible = False
        pool_key: harness_pool.PoolKey | None = None
        if pool_eligible:
            # Compute deterministic env hash (relevant ambient child_env() keys +
            # env_extra without tools_url, which is captured by mcp_enabled on the
            # pooled Bridge) so credential or CLI config changes never cross-reuse.
            extra_dirs_for_key = list(extra_dirs)
            if attached and key != 'codex':
                extra_dirs_for_key = [*extra_dirs_for_key, harness_attach.folder_of(attached)]
            added_preview = system_prompt(instructions) if takes_system_prompt(key) else ''
            prompt_file_preview = prompt_file_for(added_preview) if added_preview else None
            fast_preview = fast_mode_for(llm)
            pool_tools_hash = (
                _tools_hash(lent, has_approve=bridge_approve is not None)
                if need_bridge and key in _PROCESS_SCOPED_MCP_KEYS
                else ''
            )
            try:
                argv_preview, env_preview, _srv_p = rpc_command(
                    key, program, model=model, effort=effort, cwd=cwd, tools_url=None, mode=mode,
                    extra_dirs=extra_dirs_for_key, fast=fast_preview, prompt_file=prompt_file_preview,
                    read_files=[a.path for a in attached],
                )
                pool_env = _pool_env_for_hash(env_preview)
                if custom_auth_method:
                    pool_env['COGNITRIX_ACP_AUTH_METHOD'] = custom_auth_method
                pool_key = _make_pool_key(
                    key=key,
                    program=harness_pool.norm_program(program),
                    cwd=cwd,
                    extra_dirs=tuple(extra_dirs_for_key),
                    model=model,
                    effort=effort,
                    env_hash=harness_pool.env_hash(pool_env),
                    argv_hash=harness_pool.argv_hash(argv_preview[1:] if argv_preview else ()),
                    mode=mode,
                    mcp_enabled=need_bridge,
                    caller_id=caller_id,
                    tools_hash=pool_tools_hash,
                )
            except Exception:  # noqa: BLE001
                pool_key = None
        if pool_key is not None:
            pooled = harness_pool.pool.acquire(pool_key, session_id=resume or '', loop=loop)
            if pooled is not None:
                pooled_reused = True
                if pooled.bridge is not None:
                    bridge = pooled.bridge
                    if need_bridge:
                        rotate_bridge_token = harness_rpc.is_acp_key(key) and key not in _PROCESS_SCOPED_MCP_KEYS
                        _rebind_bridge(
                            bridge,
                            tools=lent,
                            call_tool=call_lent,
                            approve=bridge_approve,
                            context=contextvars.copy_context(),
                            rotate_token=rotate_bridge_token,
                        )
                    else:
                        bridge.unbind()
        if need_bridge and bridge is None:
            try:
                bridge = await Bridge(
                    tools=lent, call_tool=call_lent,
                    approve=bridge_approve,
                    context=contextvars.copy_context(),
                ).start()
            except Exception as exc:  # noqa: BLE001 - the turn still works without them
                logger.warning('Could not lend tools to %s: %s', harness.label, exc)
                bridge = None
                pool_key = None
        if mode == 'ask' and not rpc and not (asking and bridge is not None):
            # Nobody to ask. 'edit' lets the CLI change files in the folder and
            # refuses whatever it would have asked about; with a read-only
            # folder inside a writable one, the turn only reads.
            mode = 'read_only' if nested else 'edit'
            extra_dirs, held = extra_folders(chat_folders, cwd, mode, key)
        may_write = writable_roots(cwd, list(extra_dirs), nested)
        if attached and key != 'codex':
            # Their folder, to read. Codex reads everywhere, and a folder it's
            # given is one it may write in.
            extra_dirs = [*extra_dirs, harness_attach.folder_of(attached)]
        if autonomous:
            def _live_roots() -> tuple[list[Any], list[Any]]:
                if info is None or not callable(info.live_folders):
                    return [], []
                live_f = tuple(info.live_folders() or ())
                if not live_f:
                    return [], []
                live_nested = nested_read_only(live_f) if mode != 'read_only' else []
                live_read = [f.root for f in live_f]
                live_write = (
                    [] if mode == 'read_only' else [
                        f.root for f in live_f
                        if getattr(f, 'writable', False)
                        and not any(_within(inner.root, f.root) for inner, _outer in live_nested)
                    ]
                )
                return live_read, live_write

            turn_approver = full_approver(
                cwd, [cwd, *extra_dirs, *(f.root for f in chat_folders)], may_write,
                extra_roots=_live_roots if info is not None and callable(info.live_folders) else None,
            )
        if not rpc and bridge is not None and key in ('claude-code', 'copilot-cli'):
            folder = _store_file().parent
            folder.mkdir(parents=True, exist_ok=True)
            settings_file = str(folder / f'.cli-tools-{uuid.uuid4().hex}.json')
        elif not rpc and bridge is not None and key == 'antigravity-cli':
            folder = _store_file().parent
            folder.mkdir(parents=True, exist_ok=True)
            reused = _valid_agy_tools_dir(known.get('tools_dir')) if resume and known else None
            if reused and not _hold_tools_dir(reused, must_exist=True):
                reused = None  # removed since the store was read: start a fresh one
            settings_file = reused or str(folder / f'{AGY_TOOLS_DIR_PREFIX}{uuid.uuid4().hex}')
            if not reused:
                _hold_tools_dir(settings_file)
            held_tools_dir = settings_file
            keep_settings_dir = bool(reused)
        # The instructions go in the CLI's system prompt where it adds to its
        # own (the same file on every turn); otherwise in the first message.
        added = system_prompt(instructions) if takes_system_prompt(key) else ''
        if added:
            instructions = ''
            if not resume:
                text = first_message('', earlier, new_message)
            prompt_file = prompt_file_for(added)
        full_text = first_message(instructions, earlier, new_message)
        if bridge is None:
            works_there = False
        if bridge is not None and lent:
            lead_in = tools_note(harness.label, bridge.tool_names(), own_files=not works_there, key=key)
            note_digest = prompt_digest(lead_in)
            if resume and resend_tools_note(key, known, note_digest):
                # The session was told about other tools, or told differently
                # (Antigravity sessions from before the call_mcp_tool note).
                text = lead_in + text
            if works_there:
                # Said on every message: a resumed CLI session may have been
                # told otherwise before.
                lead_in = elsewhere_note(harness.label, elsewhere, bridge.tool_names()) + lead_in
                text = elsewhere_note(harness.label, elsewhere, bridge.tool_names()) + text if resume else text
            full_text = lead_in + full_text
            if not resume:
                text = lead_in + text
        if held:
            note = read_only_note(held, bridge.tool_names() if bridge is not None else [])
            full_text = note + full_text
            if not resume:
                text = note + text

        fast = fast_mode_for(llm)
        if fast:
            timer.tier('fast')
        fast_file = None
        if fast and key == 'claude-code':
            _store_file().parent.mkdir(parents=True, exist_ok=True)
            fast_file = str(_store_file().parent / FAST_SETTINGS_NAME)
        tools_url = bridge.url if bridge is not None else None
        if rpc:
            argv, env_extra, session_servers = rpc_command(
                key, program, model=model, effort=effort, cwd=cwd, tools_url=tools_url, mode=mode,
                extra_dirs=extra_dirs, fast=fast, prompt_file=prompt_file,
                read_files=[a.path for a in attached])
        else:
            argv, env_extra = build_command(key, program, mode=mode, model=model, effort=effort,
                                            resume=resume, new_session=new_session, cwd=cwd,
                                            tools_url=tools_url,
                                            settings_file=settings_file, extra_dirs=extra_dirs,
                                            fast=fast, fast_settings_file=fast_file,
                                            prompt_file=prompt_file, no_commands=look_only or works_there,
                                            no_search=works_there,
                                            ask_reads=asks_reads,
                                            stream_input=key == 'claude-code')
        queue: asyncio.Queue = asyncio.Queue()
        # Claude Code's stdin stays open until it finishes the turn, for messages
        # the person sends meanwhile: it reads them after its current tool call.
        stdin_open = key == 'claude-code' and not rpc
        if pooled_reused and pooled is not None:
            proc = pooled.proc
            queue = pooled.queue
            peer = pooled.peer
            reading = pooled.peer_task
        else:
            # The chat's last CLI may still be closing down after its answer:
            # let it finish saving its session before this one resumes it.
            await _wait_exited(chat_id)
            proc = _spawn(argv, None if rpc else stdin_message(key, text, attached), cwd, env_extra, loop, queue,
                          keep_open=stdin_open)
        if rpc:
            def _emit_rpc(batch: list[Event]) -> None:
                if batch:
                    timer.event()
                events.put_nowait(batch)

            # ACP agents report their version in initialize (agentInfo.version /
            # info.version), which AcpTurn picks up without spawning an extra
            # --version subprocess on every turn.
            mcp_over_acp = (
                acp_protocol.McpOverAcpBridge(bridge=bridge)
                if bridge is not None and harness_rpc.is_acp_key(key)
                else None
            )
            driver = harness_rpc.driver_for(
                key,
                label=harness.label,
                emit=_emit_rpc,
                approve=turn_approver,
                lent=frozenset(t['name'] for t in lent),
                event_type=Event,
                mode=mode,
                mcp_bridge=mcp_over_acp,
                initialized_caps=pooled.metadata.get('acp_caps') if pooled_reused and pooled is not None else None,
                raw_init_result=pooled.metadata.get('raw_init') if pooled_reused and pooled is not None else None,
                already_initialized=bool(pooled_reused and pooled is not None and pooled.metadata.get('initialized')),
                enable_mcp_over_acp=mcp_over_acp is not None,
                auth_method=custom_auth_method,
            )
            turn_ctx = contextvars.copy_context()
            if pooled_reused and peer is not None and reading is not None:
                driver.peer = peer
                peer.rebind_handlers(driver.on_request, driver.on_notification, context=turn_ctx)
            else:
                peer = harness_rpc.Peer(
                    proc,
                    queue,
                    jsonrpc=key != 'codex',
                    on_request=driver.on_request,
                    on_notification=driver.on_notification,
                    context=turn_ctx,
                )
                driver.peer = peer
                reading = loop.create_task(peer.run())
                helpers.append(reading)
                # Only register real subprocesses (or explicitly marked poolable
                # test doubles) in the warm pool so unit tests using mock procs
                # keep deterministic per-turn teardown.
                if pool_key is not None and bool(getattr(proc, '_poolable', isinstance(proc, subprocess.Popen))):
                    pooled = harness_pool.pool.register_active(harness_pool.PooledProcess(
                        pool_key=pool_key,
                        proc=proc,
                        queue=queue,
                        peer=peer,
                        bridge=bridge if (bridge is None or hasattr(bridge, 'rebind')) else None,
                        session_id=resume or '',
                        loop=loop,
                        peer_task=reading,
                    ))

            async def drive() -> None:
                try:
                    running = loop.create_task(driver.run(
                        peer, cwd=cwd, extra_dirs=list(extra_dirs), model=model, effort=effort,
                        writable_roots=writable_roots(cwd, list(extra_dirs), nested),
                        resume=resume, text=text, full_text=full_text, mcp_servers=session_servers,
                        # Only for a model that sees images (staging leaves
                        # the preview out otherwise); the files stay named.
                        images=[a for a in attached if a.inline]))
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
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - a startup that timed out, say: the turn failed
                    logger.warning('%s protocol turn failed', harness.label, exc_info=True)
                    hint = _stderr_hint(proc)
                    events.put_nowait([Event(error=_short(hint or f'{type(exc).__name__}: {exc}'.rstrip(': '), 400))])
                finally:
                    events.put_nowait(None)

            helpers.append(loop.create_task(drive()))
        else:
            async def pump() -> None:
                # Always ends the turn: a line that breaks the reader fails the
                # turn at once instead of leaving it waiting for the time limit.
                try:
                    while True:
                        line = await queue.get()
                        if line is None:
                            break
                        parsed = parse_line(key, line)
                        if parsed:
                            timer.event()
                            events.put_nowait(parsed)
                except Exception as exc:  # noqa: BLE001 - shown in the chat
                    logger.exception('Could not read %s output', harness.label)
                    events.put_nowait([Event(error=_short(f'could not read its output ({exc})', 400))])
                finally:
                    events.put_nowait(None)

            helpers.append(loop.create_task(pump()))
        timer.open()
        # ACP streams text in pieces even for CLIs whose one-shot output is whole messages.
        whole = key in WHOLE_MESSAGES and not (rpc and harness_rpc.is_acp_key(key))
        session = resume or new_session or ''
        windows: dict[str, int] = {}
        step_context: dict[str, int] = {}
        """Per-call usage added up by the model each call used (Copilot)."""
        context = 0
        window = 0
        errors: list[str] = []
        limit_out: Event | None = None
        typed_other = False
        final_text_at: float | None = None
        pending_at: float | None = None
        # The chat's tool cards for the CLI's own calls (sessions/base.py); without
        # them (the command line) a call shows as one line of the reasoning.
        show_tool = info.show_tool if info is not None else None
        show_status = info.show_status if info is not None else None
        lent_names = frozenset(bridge.tool_names()) if bridge is not None else frozenset()
        turn_tag = uuid.uuid4().hex[:8]
        fresh_row = False
        """A card went out since the last text: what comes next starts a new reply row."""
        deadline = time.monotonic() + TURN_TIMEOUT
        ended_turns = 0
        streamed = False
        """Text came since the CLI's last finished turn (Claude Code's result)."""
        steer_deferred = False

        def can_steer() -> bool:
            if steer_deferred:
                return False
            if driver is not None:
                return driver.can_steer()
            return stdin_open

        async def send_steer(message: str, raw_messages: tuple[str, ...] = ()) -> bool:
            nonlocal steer_deferred
            left = max(0.0, deadline - time.monotonic())
            if driver is not None:
                return await driver.steer(message, timeout=left)
            if not stdin_open:
                return False
            client_composed = False
            if key == 'claude-code':
                candidates = raw_messages or (_strip_steer_note(message),)
                decisions = [
                    harness_steering.resolve_steering_policy('claude-code', text=raw_text)
                    for raw_text in candidates
                ]
                if any(d.strategy == harness_steering.SteeringStrategy.DEFER_TO_NEXT_TURN for d in decisions):
                    # Slash commands (e.g. /compact, /clear, /plan, /review) must wait
                    # for their own turn; pause mid-turn steering to avoid spinning.
                    steer_deferred = True
                    return False
                client_composed = any(d.client_composed for d in decisions)
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(_write_stdin, proc, stdin_message(key, message, client_composed=client_composed)),
                    timeout=left,
                )
            except TimeoutError:
                _stop(proc)  # out of time with a full pipe: ending it frees the writer
                return False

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
                    # A later update with more of its input: kept for the finished card.
                    if card['params']:
                        running[card['id']]['params'] = {**running[card['id']]['params'], **card['params']}
                    return []
                calls += 1
                running[card['id']] = card
                return [card]
            first = running.pop(card['id'], None)
            if first is None:
                # Reported only once it finished.
                calls += 1
                return [{**card, 'status': 'started', 'result': ''}, card]
            # Results often come without the name or input (Claude Code).
            card['name'], card['raw_name'] = first['name'], first['raw_name']
            card['params'] = card['params'] or first['params']
            return [card]

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                errors.append(f'{harness.label} took longer than {TURN_TIMEOUT // 60} minutes and was stopped.')
                break
            if steer is not None and steer.waiting() and can_steer():
                taking = steer.take()
                if taking is not None:
                    messages_taken, steer_text = taking
                    raw_messages = tuple(
                        str(getattr(m, 'content', m) or '')
                        for m in (messages_taken or ())
                    )
                    try:
                        sent = await send_steer(steer_text, raw_messages=raw_messages)
                    except asyncio.CancelledError:
                        steer.refuse(messages_taken)
                        raise
                    except Exception:  # noqa: BLE001 - it waits for the turn's end instead
                        logger.warning('Could not hand %s a message mid-turn', harness.label, exc_info=True)
                        sent = False
                    if sent:
                        # Read when the CLI shows it took it (steer_ack), not before.
                        handed.append(taking)
                    else:
                        steer.refuse(messages_taken)
            try:
                batch = await asyncio.wait_for(
                    events.get(), timeout=min(remaining, STEER_POLL) if steer is not None else remaining)
            except TimeoutError:
                if steer is not None and time.monotonic() < deadline:
                    continue
                raise
            if batch is None:
                break
            for event in batch:
                if event.session:
                    session = event.session
                if event.steer_ack is not None:
                    got = event.steer_ack.strip()
                    match = next((i for i, (_m, t) in enumerate(handed) if t.strip() == got), None)
                    if match is None and handed and got != text.strip():
                        match = 0  # reworded on the way: the oldest one handed over
                    if match is not None and steer is not None:
                        messages_taken, _t = handed.pop(match)
                        if (pf := _take_preflight()) is not None:
                            yield pf
                        # Words shown so far end here: the message goes under them.
                        if pending:
                            note = pending.strip() + '\n'
                            pending = ''
                            pending_at = None
                            response.add_reasoning_chunk(note)
                            response.current_chunk = note if in_reasoning else '<think>' + note
                            in_reasoning = True
                            yield response
                        if in_reasoning:
                            response.current_chunk = '\n</think>\n'
                            response.current_chunk_is_reasoning = True
                            response.current_reasoning = ''
                            response.current_text = ''
                            in_reasoning = False
                            yield response
                        await steer.confirm(messages_taken)
                        steered += len(messages_taken)
                        fresh_row = True
                    continue
                if event.bg_start:
                    emitted_any = True
                    ids, what = event.bg_start
                    have = next((b for b in background if b[0] & set(ids)), None)
                    if have is None:
                        background.append((set(ids), [what]))
                    else:
                        have[0].update(ids)
                        if what and not have[1][0]:
                            have[1][0] = what
                if event.bg_end:
                    background[:] = [b for b in background if not b[0] & set(event.bg_end)]
                if event.turn_end:
                    ended_turns += 1
                    if stdin_open and not handed:
                        # Its turn is over and it read all it was sent: it
                        # exits. Messages still on their way start one more
                        # turn on this process, steerable as this one was.
                        stdin_open = False
                        await asyncio.to_thread(_close_stdin, proc)
                    if key == 'claude-code' and not stdin_open and background:
                        # It waits for the commands it left running, then
                        # answers once more with their outcome: the turn goes
                        # on, and the chat says what it is waiting for.
                        if show_status is not None:
                            names = [b[1][0] for b in background if b[1][0]]
                            await show_status(
                                'Waiting for a background command to finish'
                                + (f': {names[0]}' if len(names) == 1 else
                                   f' ({len(background)} running)' if len(background) > 1 else '')
                                + '. Stop ends it.')
                    elif key == 'claude-code' and not stdin_open:
                        # Its answer is complete: the turn ends here, not when
                        # the process has exited (its exit, stop hooks
                        # included, took up to half a minute and the chat sat
                        # on "Still working…" meanwhile). It exits on its own
                        # in the background (_exit_later).
                        answered = True
                buffered_text = False
                if event.final_text and key == 'claude-code':
                    # Each of its turns ends with a result; one that streamed
                    # nothing has its answer only there.
                    if not streamed and event.final_text.strip():
                        event.text = event.final_text.strip()
                        buffered_text = True
                    streamed = False
                    event.final_text = ''
                if event.usage:
                    if event.turn_end and ended_turns > 1 and usage is not None:
                        # One more turn on the same process: its usage is its own,
                        # its per-model usage the process's running total.
                        usage = _sum_counts(usage, event.usage)
                    elif event.usage_step and usage is not None:
                        usage = {k: usage.get(k, 0) + event.usage.get(k, 0) for k in {*usage, *event.usage}}
                    else:
                        usage = dict(event.usage)
                    if event.usage_step and event.model:
                        if event.context:
                            step_context[event.model] = event.context
                        had = step_models.get(event.model, {})
                        step_models[event.model] = {k: had.get(k, 0) + event.usage.get(k, 0)
                                                    for k in {*had, *event.usage}}
                if event.by_model:
                    by_model = event.by_model
                if event.windows:
                    windows.update(event.windows)
                if event.model:
                    used_model = event.model
                if event.context:
                    context = event.context
                if event.window:
                    window = event.window
                if event.error:
                    errors.append(event.error)
                    typed_other = event.not_limit
                if event.limits or event.limit_out:
                    _note_limits(key, event)
                    if event.limit_out:
                        limit_out = event
                if event.final_text:
                    final_text = event.final_text
                    if final_text.strip() and final_text_at is None:
                        final_text_at = time.monotonic()
                        emitted_any = True
                if event.tool is not None:
                    emitted_any = True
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
                        if (pf := _take_preflight()) is not None:
                            yield pf
                        if pending:
                            # Text followed by more work was a progress note, not the answer.
                            note = pending.strip() + '\n'
                            pending = ''
                            pending_at = None
                            response.add_reasoning_chunk(note)
                            response.current_chunk = note if in_reasoning else '<think>' + note
                            in_reasoning = True
                            yield response
                        if in_reasoning:
                            # Close the reasoning row so the card goes under it.
                            response.current_chunk = '\n</think>\n'
                            response.current_chunk_is_reasoning = True
                            response.current_reasoning = ''
                            response.current_text = ''
                            in_reasoning = False
                            yield response
                        fresh_row = True
                        for card in cards:
                            await show_tool(card)
                        continue
                    else:
                        continue
                if event.barrier is not None:
                    if (pf := _take_preflight()) is not None:
                        yield pf
                    if pending:
                        # Whole-message text before a lent call was a progress
                        # note: it goes above the call's card, not after it.
                        note = pending.strip() + '\n'
                        pending = ''
                        pending_at = None
                        response.add_reasoning_chunk(note)
                        response.current_chunk = note if in_reasoning else '<think>' + note
                        in_reasoning = True
                        yield response
                    if in_reasoning:
                        response.current_chunk = '\n</think>\n'
                        response.current_chunk_is_reasoning = True
                        response.current_reasoning = ''
                        response.current_text = ''
                        in_reasoning = False
                        yield response
                    fresh_row = True
                    if not event.barrier.done():
                        event.barrier.set_result(None)
                    continue
                if event.activity:
                    emitted_any = True
                    if (pf := _take_preflight()) is not None:
                        yield pf
                    if pending:
                        # Text followed by more work was a progress note, not the answer.
                        event.activity, pending, pending_at = pending.strip() + '\n' + event.activity, '', None
                    if not in_reasoning:
                        event.activity = event.activity.lstrip('\n')
                        if not event.activity.strip():
                            continue
                    response.add_reasoning_chunk(event.activity)
                    response.current_chunk = event.activity if in_reasoning else '<think>' + event.activity
                    # How the session times the block this opens (_ShownText).
                    response.reasoning_done = event.thought_done
                    response.reasoning_done_ms = event.thought_ms
                    in_reasoning = True
                    fresh_row = False
                    yield response
                    response.reasoning_done, response.reasoning_done_ms = False, None
                if event.text and whole:
                    emitted_any = True
                    if (pf := _take_preflight()) is not None:
                        yield pf
                    if pending:
                        response.add_reasoning_chunk(pending.strip() + '\n')
                        response.current_chunk = (pending.strip() + '\n') if in_reasoning else '<think>' + pending.strip() + '\n'
                        in_reasoning = True
                        fresh_row = False
                        yield response
                    pending = event.text
                    pending_at = time.monotonic() if pending.strip() else None
                    continue
                if event.text:
                    emitted_any = True
                    if (pf := _take_preflight()) is not None:
                        yield pf
                    chunk = event.text
                    if chunk.strip() and not buffered_text:
                        streamed = True
                    if not response.llm_response or fresh_row:
                        chunk = chunk.lstrip()
                        if not chunk:
                            continue
                        if response.llm_response and not response.llm_response.endswith('\n\n'):
                            # Keep the saved reply's paragraphs apart across tool calls.
                            response.llm_response = response.llm_response.rstrip() + '\n\n'
                    timer.text(whole_message=buffered_text)
                    response.add_chunk(chunk)
                    response.current_chunk = ('\n</think>\n' + chunk) if in_reasoning else chunk
                    in_reasoning = False
                    fresh_row = False
                    yield response
            if answered:
                break  # what still comes after its answer is the process closing down
        if rpc:
            code = 0
        elif answered:
            code = proc.poll()  # still closing down: it answered, so that is fine
        else:
            code = await asyncio.to_thread(proc.wait, 30)

        async def close_cards(status: str, detail: str = '') -> None:
            # Calls the CLI never reported back on: done when the turn worked.
            fallback = detail or (f'{harness.label} ended before the tool finished.' if status == 'error' else '')
            for card in list(running.values()):
                running.pop(card['id'], None)
                if show_tool is not None:
                    await show_tool({**card, 'status': status, 'result': fallback})

        def record(timing_fields: dict[str, Any] | None = None) -> None:
            # What the turn cost, under the model the CLI really used when it says
            # (the agent may leave the model to the CLI), split by model when it can.
            if not usage:
                return
            from cognitrix import usage as usage_log

            extra_timing = {k: v for k, v in (timing_fields or {}).items() if v is not None}
            # How full the CLI's context is: its latest model call's input when it
            # says; else the turn's own count when the turn was one call.
            # 0 means not known: the chat shows no meter rather than a guess.
            seen = context or (_int(usage.get('prompt_tokens')) if not calls else 0)
            main = used_model or model
            split = by_model or (step_models if len(step_models) > 1 else None)
            if split:
                biggest = max(split, key=lambda m: split[m].get('prompt_tokens', 0))
                lead = main if main in split else biggest
                # The window of the model the meter is about, not of a helper model's.
                lead_window = windows.get(lead) or (window if not windows else 0)
                fill = {'context_tokens': step_context.get(lead, seen) if split is step_models else seen,
                        **({'context_window': lead_window} if lead_window else {})}
                for name, counts in split.items():
                    usage_log.note_model_name(name)
                    # Helper models' calls count, but say nothing about the context.
                    record_usage({**counts, **(fill if name == lead else {'context_skip': True}),
                                  **(extra_timing if name == lead else {})})
                return
            own_window = windows.get(main) or window or (max(windows.values()) if len(windows) == 1 else 0)
            fill = {'context_tokens': seen, **({'context_window': own_window} if own_window else {})}
            if main != model:
                usage_log.note_model_name(main)
            record_usage({**usage, **fill, **extra_timing})

        if pending.strip():
            if (pf := _take_preflight()) is not None:
                yield pf
            timer.text(at=pending_at, whole_message=True)
            chunk = pending.strip()
            response.add_chunk(chunk)
            response.current_chunk = ('\n</think>\n' + chunk) if in_reasoning else chunk
            in_reasoning = False
            yield response
        if not (response.llm_response or '').strip() and final_text.strip():
            if (pf := _take_preflight()) is not None:
                yield pf
        closing = '\n</think>\n' if in_reasoning else ''
        added_final = ''
        if not (response.llm_response or '').strip() and final_text.strip():
            timer.text(at=final_text_at, whole_message=True)
            added_final = final_text.strip()
            response.add_chunk(added_final)
            closing += added_final
        if errors or (code not in (0, None) and not (response.llm_response or '').strip()):
            detail = errors[-1] if errors else (_stderr_hint(proc) or f'it exited with code {code}')
            has_progress = _has_progress()
            is_quota = limit_out is not None or (not typed_other and _limits().limit_hit(detail))
            if (
                can_retry
                and not has_progress
                and not is_quota
                and _is_transient_startup_error(detail, typed_other=typed_other)
            ):
                retrying = True
                if info is not None and steer is not None:
                    info.steer = steer
                raise _RetryableStartupError(detail)
            await close_cards('error', detail)
            err_fields = timer.finish(error=True, usage=usage, model=_resolved_model())
            record(err_fields)
            msg = f'{harness.label} failed: {detail}'
            if is_quota:
                msg = _out_of_usage(key, harness.label, detail, limit_out, model)
            if any(w in detail.lower() for w in ('login', 'log in', 'sign in', 'auth', 'credential')):
                msg += f' Sign in to {harness.label} on this computer first ({harness.install_hint.split(", then ")[-1]}).'
            yield fail(msg, after_progress=has_progress)
            return
        if (pf := _take_preflight()) is not None:
            yield pf
            closing = '\n</think>\n' + closing if not closing.startswith('\n</think>\n') else closing
        await close_cards('done')
        saved_tools_dir = ''
        if not rpc and key == 'antigravity-cli':
            if settings_file:
                saved_tools_dir = settings_file
            elif resume and known:
                saved_tools_dir = _valid_agy_tools_dir(known.get('tools_dir')) or ''
        if chat_id and session and saved_tools_dir and saved_tools_dir == settings_file:
            keep_settings_dir = True
        remember(chat_id, key, model, cwd, session, users + steered, digest, note_digest,
                 rpc=rpc, tools_dir=saved_tools_dir)
        response.llm_response = (response.llm_response or '').rstrip()
        response.finish_reason = 'stop'
        fields = timer.finish(error=False, usage=usage, model=_resolved_model())
        response.timing = dict(fields)
        if usage:
            response.usage = {k: v for k, v in usage.items() if k != 'context_tokens'}
            record(fields)
        turn_succeeded = True
        if added_final:
            response.current_chunk_is_reasoning = False
            response.current_text = added_final
            response.current_reasoning = ''
        elif closing:
            response.current_chunk_is_reasoning = True
            response.current_text = ''
            response.current_reasoning = ''
        else:
            response.current_chunk_is_reasoning = False
            response.current_text = ''
            response.current_reasoning = ''
        response.current_chunk = closing
        yield response
    except _RetryableStartupError:
        raise
    except ExecutionControlError:
        raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - shown in the chat
        logger.exception('Coding agent turn failed: %s', exc)
        yield fail(f'{harness.label} failed: {exc}', after_progress=_has_progress())
    finally:
        if timer.done is None and not retrying:
            timer.finish(error=True, usage=usage, model=_resolved_model())
        # Handed over but never shown taken: not known to be read, so they wait
        # again (the turn's end returns them unsent).
        for messages_taken, _t in handed:
            steer.refuse(messages_taken)
        handed.clear()
        if not retrying:
            try:
                _limits().refresh_soon(key)
            except Exception:  # noqa: BLE001
                pass
        cancel_exc: BaseException | None = None
        parked = False
        try:
            if pooled is not None:
                if driver is not None and not turn_succeeded:
                    try:
                        await driver.cancel()
                    except BaseException as exc:  # noqa: BLE001
                        if not isinstance(exc, Exception):
                            cancel_exc = exc
                        else:
                            logger.debug('driver.cancel() failed during teardown', exc_info=True)
                if peer is not None and hasattr(peer, 'unbind_handlers'):
                    peer.unbind_handlers()
                if turn_succeeded and driver is not None:
                    if getattr(driver, 'capabilities', None) is not None:
                        pooled.metadata['acp_caps'] = driver.capabilities
                        pooled.metadata['raw_init'] = getattr(driver, '_raw_init_result', None)
                        pooled.protocol_version = getattr(driver, 'acp_generation', 1)
                    if getattr(driver, '_already_initialized', False):
                        pooled.metadata['initialized'] = True
                can_reuse = (
                    turn_succeeded
                    and not retrying
                    and not errors
                    and cancel_exc is None
                    and peer is not None
                    and not getattr(peer, 'closed', True)
                    and not getattr(peer, '_write_error', '')
                    and (reading is None or not reading.done())
                    and (bridge is None or pooled.bridge is bridge)
                    and (pooled.pool_key.mcp_enabled == (pooled.bridge is not None))
                )
                parked = harness_pool.pool.release(
                    pooled,
                    session_id=locals().get('session', '') or '',
                    reusable=can_reuse,
                )
            elif driver is not None:
                try:
                    await driver.cancel()
                except BaseException as exc:  # noqa: BLE001
                    if not isinstance(exc, Exception):
                        cancel_exc = exc
                    else:
                        logger.debug('driver.cancel() failed during teardown', exc_info=True)
            for task in helpers:
                if parked and task is reading:
                    continue
                if not task.done():
                    task.cancel()
            if retrying and helpers:
                await asyncio.gather(*helpers, return_exceptions=True)
            if not parked:
                if proc is not None and pooled is None:
                    proc.detached = True  # type: ignore[attr-defined]  # this turn reads no more of it
                    if answered and not retrying and not errors and cancel_exc is None and proc.poll() is None:
                        _exit_later(proc, chat_id)
                    else:
                        _stop(proc)
                if bridge is not None and (pooled is None or pooled.bridge is not bridge):
                    try:
                        await bridge.stop()
                    except BaseException as exc:  # noqa: BLE001
                        if not isinstance(exc, Exception) and cancel_exc is None:
                            cancel_exc = exc
                        elif isinstance(exc, Exception):
                            logger.debug('bridge.stop() failed during teardown', exc_info=True)
        finally:
            if not retrying and bridge is not None and lent and key == 'antigravity-cli' and not bridge.listed:
                # The tools reach agy through a workspace folder; say so if it never looked.
                logger.warning('%s did not load the lent Cognitrix tools this turn.', harness.label)
            if held_tools_dir:
                _release_tools_dir(held_tools_dir)
            if settings_file and not keep_settings_dir:
                try:
                    if os.path.isdir(settings_file):
                        shutil.rmtree(settings_file, ignore_errors=True)
                    else:
                        os.unlink(settings_file)
                except OSError:
                    pass
        if cancel_exc is not None:
            raise cancel_exc


def _limits():
    from cognitrix.usage import harness_limits

    return harness_limits


def _note_limits(key: str, event: Event) -> None:
    try:
        if event.limits:
            _limits().note(key, event.limits, source='stream')
    except Exception:  # noqa: BLE001 - a reading must never break a turn
        logger.debug('Could not keep %s limits', key, exc_info=True)


def _out_of_usage(key: str, label: str, detail: str, event: Event | None, model: str = '') -> str:
    """Remember that ``key``'s plan limit ran out for ``model``, and say so with
    the time it can take a turn on that model again."""
    lim = _limits()
    reset = None
    window_id = ''
    if event is not None and event.limits:
        full = max(event.limits, key=lambda w: float(w.get('used') or 0))
        window_id, reset = full['id'], full.get('resets_at')
    if not reset:
        found = lim.reset_from_text(detail)
        reset = lim.iso(found) if found else None
    try:
        lim.note_hit(key, resets_at=reset, window_id=window_id, message=detail, model=model)
        when = lim.back_at(key, model)
    except Exception:  # noqa: BLE001
        logger.debug('Could not keep the %s limit hit', key, exc_info=True)
        when = lim.parse_time(reset)
    until = f" until {when.astimezone().strftime('%a %H:%M').replace(' 0', ' ')}" if when else ''
    return f'{label} is out of usage{until}. {detail}'.strip()


async def respond(llm: Any, messages: list[dict[str, Any]], effort: str = '') -> LLMResponse:
    last: LLMResponse | None = None
    async for item in stream(llm, messages, effort):
        last = item
    if last is None:
        msg = 'The coding agent sent no reply.'
        return LLMResponse(llm_response=msg, error=msg)
    last.current_chunk = ''
    last.current_chunk_is_reasoning = False
    last.current_reasoning = ''
    last.current_text = ''
    return last


# --- isolated headless completion & background summarization ------------------

BACKGROUND_SUMMARY_HARNESSES = harness_summary.BACKGROUND_SUMMARY_HARNESSES
"""CLIs that support a verified strict tool-free headless background summary
for CLI-only users when no separate API key is configured. Delegated to
``cognitrix.providers.harness_summary``."""

STRICT_TOOL_FREE_HARNESSES = harness_summary.STRICT_TOOL_FREE_HARNESSES
"""Harnesses with CLI-enforced zero-tool/no-MCP flags (``claude-code``, ``opencode``)."""

HEADLESS_HARNESSES = harness_summary.HEADLESS_HARNESSES
"""All 5 built-in harnesses supported by ``complete_headless()``."""


def can_background_summarize(provider: str | None) -> tuple[bool, str]:
    """(usable, program_or_reason) for isolated CLI background summarization."""
    return harness_summary.can_background_summarize(provider)


def can_complete_headless(
    provider: str | None,
    *,
    strict_tool_free: bool = False,
) -> tuple[bool, str]:
    """(usable, program_or_reason) for isolated headless CLI completion."""
    return harness_summary.can_complete_headless(provider, strict_tool_free=strict_tool_free)


def build_background_summary_command(
    key: str, program: str, *, model: str, cwd: str,
) -> tuple[list[str], dict[str, str]] | None:
    """Build a strictly isolated, non-interactive, no-tools CLI command for
    background history compaction, or ``None`` when the harness cannot be made
    strictly tool-free (e.g. Codex CLI, Copilot CLI, Antigravity CLI)."""
    return harness_summary.build_background_summary_command(key, program, model=model, cwd=cwd)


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
    """Build an isolated headless CLI command for any of the 5 harnesses."""
    return harness_summary.build_headless_command(
        key,
        program,
        model=model,
        cwd=cwd,
        image_paths=image_paths,
        stream_input=stream_input,
        include_partial=include_partial,
    )


_DEFAULT_BACKGROUND_SUMMARY_GUARD = (
    'Do not call any tools, read or modify any files, or run any commands. '
    'Rely only on the conversation text provided below and output only the summary.'
)

_DEFAULT_HEADLESS_GUARD = (
    'Do not call any tools, modify any files, or run any shell commands. '
    'Answer directly using only the provided context.'
)

_JSON_MODE_INSTRUCTION = (
    'Respond with valid JSON only. Do not wrap the JSON in markdown code fences '
    'or include any commentary before or after the JSON value.'
)

_DATA_URI_RE = re.compile(r'^data:(image/[a-zA-Z0-9.+-]+);base64,(.+)$', re.S)
_MIME_BY_EXT = {
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.gif': 'image/gif',
    '.webp': 'image/webp',
    '.bmp': 'image/bmp',
    '.svg': 'image/svg+xml',
    '.heic': 'image/heic',
}
_EXT_BY_MIME = {
    'image/png': '.png',
    'image/jpeg': '.jpg',
    'image/jpg': '.jpg',
    'image/gif': '.gif',
    'image/webp': '.webp',
    'image/bmp': '.bmp',
    'image/svg+xml': '.svg',
    'image/heic': '.heic',
}
_MAX_HEADLESS_IMAGE_BYTES = 20 * 1024 * 1024


def _sniff_image_mime(data: bytes, fallback: str = 'image/png') -> str:
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif'
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    if data.startswith(b'BM'):
        return 'image/bmp'
    return fallback


def _b64_decode_bounded(encoded: str) -> bytes | None:
    cleaned = re.sub(r'\s+', '', str(encoded or ''))
    if not cleaned:
        return None
    # Reject obviously oversized payloads before allocating decoded bytes.
    max_b64_len = ((_MAX_HEADLESS_IMAGE_BYTES + 2) // 3) * 4 + 4
    if len(cleaned) > max_b64_len:
        return None
    try:
        raw = base64.b64decode(cleaned)
    except Exception:
        return None
    if not raw or len(raw) > _MAX_HEADLESS_IMAGE_BYTES:
        return None
    return raw


def _read_bounded_image_file(path: Path) -> bytes | None:
    try:
        if not path.is_file():
            return None
        if path.stat().st_size > _MAX_HEADLESS_IMAGE_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if not raw or len(raw) > _MAX_HEADLESS_IMAGE_BYTES:
        return None
    return raw


def _decode_headless_image(
    item: Any,
    index: int,
    *,
    allow_paths: bool = False,
) -> tuple[bytes, str, str] | None:
    """Normalize an image input (path, bytes, data URI, image_url dict, Attached)
    into ``(raw_bytes, mime_type, filename)``.

    Filesystem path reads (``Path``, ``file://``, bare path strings, dict
    ``path``, ``Attached.path``) are disabled unless ``allow_paths=True``;
    message blocks such as ``image_url`` and dict ``url`` never allow local
    path reads and only accept ``data:image/...`` URIs.
    """
    if item is None:
        return None
    if isinstance(item, harness_attach.Attached):
        if item.data:
            raw = _b64_decode_bounded(item.data)
            if raw is None:
                return None
            mime = item.mime or _sniff_image_mime(raw)
            return raw, mime, item.name or f'image-{index}{_EXT_BY_MIME.get(mime, ".png")}'
        if allow_paths and item.path:
            path = Path(item.path)
            raw = _read_bounded_image_file(path)
            if raw is None:
                return None
            mime = item.mime or _MIME_BY_EXT.get(path.suffix.lower(), _sniff_image_mime(raw))
            return raw, mime, item.name or path.name
        return None
    if isinstance(item, (bytes, bytearray)):
        raw = bytes(item)
        if not raw or len(raw) > _MAX_HEADLESS_IMAGE_BYTES:
            return None
        mime = _sniff_image_mime(raw)
        return raw, mime, f'image-{index}{_EXT_BY_MIME.get(mime, ".png")}'
    if isinstance(item, dict):
        if item.get('type') == 'image_url':
            url_obj = item.get('image_url')
            url = url_obj.get('url') if isinstance(url_obj, dict) else url_obj
            return _decode_headless_image(url, index, allow_paths=False)
        if item.get('type') == 'image' and isinstance(item.get('source'), dict):
            src = item['source']
            if src.get('type') == 'base64' and src.get('data'):
                raw = _b64_decode_bounded(str(src['data']))
                if raw is None:
                    return None
                mime = str(src.get('media_type') or _sniff_image_mime(raw)).lower()
                return raw, mime, f'image-{index}{_EXT_BY_MIME.get(mime, ".png")}'
        if 'url' in item:
            return _decode_headless_image(item.get('url'), index, allow_paths=False)
        if 'path' in item:
            if not allow_paths:
                return None
            return _decode_headless_image(item.get('path'), index, allow_paths=True)
        if 'bytes' in item and isinstance(item.get('bytes'), (bytes, bytearray)):
            raw = bytes(item['bytes'])
            if not raw or len(raw) > _MAX_HEADLESS_IMAGE_BYTES:
                return None
            mime = str(item.get('mime_type') or item.get('mime') or _sniff_image_mime(raw)).lower()
            name = str(item.get('name') or f'image-{index}{_EXT_BY_MIME.get(mime, ".png")}')
            return raw, mime, name
        if 'data' in item and isinstance(item.get('data'), str):
            raw = _b64_decode_bounded(item['data'])
            if raw is None:
                return None
            mime = str(item.get('mime_type') or item.get('mime') or _sniff_image_mime(raw)).lower()
            name = str(item.get('name') or f'image-{index}{_EXT_BY_MIME.get(mime, ".png")}')
            return raw, mime, name
        return None
    if isinstance(item, Path):
        if not allow_paths:
            return None
        raw = _read_bounded_image_file(item)
        if raw is None:
            return None
        mime = _MIME_BY_EXT.get(item.suffix.lower(), _sniff_image_mime(raw))
        return raw, mime, item.name
    if isinstance(item, str):
        text = item.strip()
        if not text:
            return None
        match = _DATA_URI_RE.match(text)
        if match:
            mime = match.group(1).lower()
            raw = _b64_decode_bounded(match.group(2))
            if raw is None:
                return None
            return raw, mime, f'image-{index}{_EXT_BY_MIME.get(mime, ".png")}'
        if not allow_paths:
            return None
        if text.startswith('file://'):
            text = text[7:]
        path = Path(text)
        raw = _read_bounded_image_file(path)
        if raw is None:
            return None
        mime = _MIME_BY_EXT.get(path.suffix.lower(), _sniff_image_mime(raw))
        return raw, mime, path.name
    return None


def _stage_headless_images(
    images: list[Any],
    tmp_dir: str,
    *,
    allow_paths: bool = False,
) -> list[harness_attach.Attached]:
    """Write normalized images inside the headless empty ``tmp_dir`` (0o600)."""
    staged: list[harness_attach.Attached] = []
    root = Path(tmp_dir)
    for idx, item in enumerate(images, 1):
        decoded = _decode_headless_image(
            item,
            idx,
            allow_paths=(allow_paths or isinstance(item, Path)),
        )
        if decoded is None:
            continue
        raw, mime, name = decoded
        ext = _EXT_BY_MIME.get(mime, '.png')
        safe = harness_attach.safe_name(name, f'image-{idx}{ext}')
        if not Path(safe).suffix:
            safe += ext
        path = harness_attach._write(root, safe, raw)
        b64 = base64.b64encode(raw).decode('ascii') if mime in harness_attach.INLINE_IMAGE_TYPES else ''
        staged.append(harness_attach.Attached(path=str(path), mime=mime, name=name, data=b64))
    return staged


async def _stage_turn_inline_images(
    images: tuple[str, ...] | list[str],
    *,
    inline_images: bool = True,
    chat: str = '',
    folder: Path | None = None,
) -> list[harness_attach.Attached]:
    """Stage turn-local ``data:image/...`` URIs (strictly ``allow_paths=False``)
    into the chat's ``cli-attachments`` folder so CLI harnesses receive them
    inline and/or via ``localImage``."""
    data_uris = [u for u in (images or ()) if isinstance(u, str) and u.strip().startswith('data:image/')]
    if not data_uris:
        return []

    def _write_all() -> list[harness_attach.Attached]:
        target_dir = folder if folder is not None else harness_attach._new_turn_folder(chat or 'chat')
        created_dir = folder is None
        staged: list[harness_attach.Attached] = []
        try:
            for idx, uri in enumerate(data_uris, 1):
                decoded = _decode_headless_image(uri, idx, allow_paths=False)
                if decoded is None:
                    continue
                raw, mime, _name = decoded
                ext = _EXT_BY_MIME.get(mime, '.jpg')
                fname = f'screenshot-{idx}{ext}'
                path = harness_attach._write(target_dir, fname, raw)
                b64 = (
                    base64.b64encode(raw).decode('ascii')
                    if (inline_images and mime in harness_attach.INLINE_IMAGE_TYPES)
                    else ''
                )
                staged.append(harness_attach.Attached(path=str(path), mime=mime, name=fname, data=b64))
        except Exception:
            if created_dir:
                shutil.rmtree(target_dir, ignore_errors=True)
            else:
                for item in staged:
                    try:
                        os.unlink(item.path)
                    except OSError:
                        pass
            raise
        if not staged and created_dir:
            shutil.rmtree(target_dir, ignore_errors=True)
        return staged

    return await asyncio.to_thread(_write_all)


def _flatten_headless_prompt(
    prompt: str | list[dict[str, Any]],
    *,
    system: str = '',
    explicit_images: list[Any] | tuple[Any, ...] | None = None,
) -> tuple[str, str, list[Any]]:
    """Return ``(system_text, body_text, all_images)`` from a string or message list.

    When multimodal ``image_url`` / ``image`` blocks are present, extracts them
    for staging instead of collapsing them to literal ``'[an image]'``.
    """
    images: list[Any] = list(explicit_images or ())
    if isinstance(prompt, str):
        return system.strip(), prompt.strip(), images

    system_parts: list[str] = [system.strip()] if system.strip() else []
    non_system: list[tuple[str, str]] = []
    for msg in prompt:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get('role') or 'user').strip().lower()
        content = msg.get('content')
        msg_images = _extract_message_images(content)
        if msg_images:
            images.extend(msg_images)
        text = _text(content, staging_images=bool(msg_images or images)).strip()
        if not text:
            continue
        if role == 'system':
            system_parts.append(text)
        else:
            non_system.append((role, text))

    has_multi_roles = len(non_system) > 1 and any(r != 'user' for r, _ in non_system)
    if has_multi_roles:
        labels = {'user': 'User', 'assistant': 'Assistant', 'tool': 'Tool'}
        body = '\n\n'.join(f'{labels.get(r, r.title())}: {t}' for r, t in non_system)
    else:
        body = '\n\n'.join(t for _, t in non_system)
    return '\n\n'.join(p for p in system_parts if p), body.strip(), images


def _compose_headless_stdin_text(
    system_text: str,
    body_text: str,
    *,
    guard: str | None = None,
    json_mode: bool = False,
    referenced_images: list[harness_attach.Attached] = (),  # type: ignore[assignment]
) -> str:
    effective_guard = _DEFAULT_HEADLESS_GUARD if guard is None else guard.strip()
    header_parts: list[str] = []
    if system_text.strip():
        header_parts.append(system_text.strip())
    if effective_guard:
        header_parts.append(effective_guard)
    if json_mode:
        header_parts.append(_JSON_MODE_INSTRUCTION)
    header = '\n\n'.join(header_parts).strip()

    body = body_text.strip()
    if referenced_images:
        lines = [f'- {item.path}' for item in referenced_images]
        img_note = 'Attached image file(s) staged for this request:\n' + '\n'.join(lines)
        body = f'{body}\n\n{img_note}'.strip() if body else img_note

    if header and body:
        return f'{header}\n\n{body}'
    return body or header


_HEADLESS_TOOL_DENIED = 'Tools are disabled in headless mode.'


async def _headless_deny_all_approver(name: str, params: dict[str, Any]) -> tuple[bool, str]:
    _ = (name, params)
    return False, _HEADLESS_TOOL_DENIED


async def _headless_reject_question(_spec: Any) -> Any:
    from cognitrix.questions.broker import QuestionChannelUnavailable

    raise QuestionChannelUnavailable('headless completion cannot ask interactive questions')


async def complete_acp_headless(
    provider: str,
    model: str,
    prompt: str | list[dict[str, Any]],
    *,
    system: str = '',
    json_mode: bool = False,
    images: list[Any] | tuple[Any, ...] | None = None,
    timeout: float = 120.0,
    max_chars: int = 200_000,
    guard: str | None = None,
    reject_on_error: bool = False,
    temp_prefix: str | None = None,
    on_delta: Callable[[str], Awaitable[None]] | None = None,
) -> LLMResponse:
    """Run a single-turn, isolated, zero-tool ACP headless completion in a fresh
    empty temporary directory with NO MCP bridge, NO workspace mount, NO lent
    tools, and a deny-all permission approver.

    Supports custom ``acp:*`` harnesses (and built-in ACP harnesses), native
    ACP ``image`` content blocks, incremental ``on_delta`` streaming,
    ``max_chars`` truncation, usage accounting, and clean ``harness_rpc`` /
    ``harness_pool`` teardown.
    """
    from cognitrix import usage as usage_log
    from cognitrix.providers.base import record_usage
    from cognitrix.usage import chat as chat_usage

    key = harness_key(provider)
    if not key or not harness_rpc.is_acp_key(key):
        ok_msg = f'{provider or "This provider"} does not support headless ACP completion.'
        if provider and acp_registry.is_custom_acp_provider(provider):
            _ok, ok_msg = can_complete_headless(provider, strict_tool_free=False)
        return LLMResponse(llm_response='', error=ok_msg, finish_reason='error')
    ok, program_or_why = can_complete_headless(key, strict_tool_free=False)
    if not ok:
        return LLMResponse(llm_response='', error=program_or_why, finish_reason='error')
    program = program_or_why
    harness = get_harness(key)
    if harness is None:
        return LLMResponse(
            llm_response='',
            error=f'{provider or key} is not configured or is disabled.',
            finish_reason='error',
        )
    clean_model = str(model or '').strip()
    if clean_model in ('default', 'auto') and key != 'copilot-cli':
        clean_model = ''

    system_text, body_text, all_images = _flatten_headless_prompt(
        prompt, system=system, explicit_images=images,
    )

    safe_key = key.replace(':', '-')
    prefix = temp_prefix or f'cognitrix-headless-{safe_key}-'
    tmp_dir = await asyncio.to_thread(tempfile.mkdtemp, prefix=prefix)
    try:
        os.chmod(tmp_dir, 0o700)
    except OSError:
        pass

    proc: subprocess.Popen | None = None
    peer: Any = None
    driver: Any = None
    reading: asyncio.Task | None = None
    drive_task: asyncio.Task | None = None
    pooled: harness_pool.PooledProcess | None = None
    succeeded = False

    try:
        staged: list[harness_attach.Attached] = []
        if all_images:
            staged = await asyncio.to_thread(_stage_headless_images, all_images, tmp_dir)
        inline_images = [item for item in staged if item.inline]
        referenced_images = [item for item in staged if not item.inline]

        composed_text = _compose_headless_stdin_text(
            system_text,
            body_text,
            guard=guard,
            json_mode=json_mode,
            referenced_images=referenced_images,
        )

        argv, env_extra, _servers = rpc_command(
            key,
            program,
            model=clean_model,
            effort='',
            cwd=tmp_dir,
            tools_url=None,
            extra_dirs=(),
            fast=False,
            prompt_file=None,
            read_files=(),
            mode='read_only',
        )
        if key == 'opencode':
            env_extra = {
                **env_extra,
                'OPENCODE_CONFIG_CONTENT': json.dumps({
                    'permission': {
                        '*': 'deny',
                        'edit': 'deny',
                        'bash': 'deny',
                        'webfetch': 'deny',
                        'external_directory': 'deny',
                    },
                    'mcp': {},
                }),
            }

        custom_spec = acp_registry.get_custom_harness(key) if acp_registry.is_custom_acp_provider(key) else None
        custom_auth_method = (custom_spec.auth_method if custom_spec is not None else '').strip()

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        events: asyncio.Queue = asyncio.Queue()

        def _emit_rpc(batch: list[Event]) -> None:
            if batch:
                events.put_nowait(batch)

        driver = harness_rpc.driver_for(
            key,
            label=harness.label,
            emit=_emit_rpc,
            approve=_headless_deny_all_approver,
            lent=frozenset(),
            event_type=Event,
            mode='read_only',
            mcp_bridge=None,
            ask_question=_headless_reject_question,
            enable_mcp_over_acp=False,
            auth_method=custom_auth_method,
            supports_elicitation=False,
        )

        pool_key: harness_pool.PoolKey | None = None
        if harness_pool.pool.can_pool(key, rpc=True):
            try:
                pool_env = _pool_env_for_hash(env_extra)
                if custom_auth_method:
                    pool_env['COGNITRIX_ACP_AUTH_METHOD'] = custom_auth_method
                pool_key = _make_pool_key(
                    key=key,
                    program=harness_pool.norm_program(program),
                    cwd=tmp_dir,
                    extra_dirs=(),
                    model=clean_model,
                    effort='',
                    env_hash=harness_pool.env_hash(pool_env),
                    argv_hash=harness_pool.argv_hash(argv[1:] if argv else ()),
                    mode='headless',
                    mcp_enabled=False,
                    caller_id='',
                    tools_hash='',
                )
            except Exception:  # noqa: BLE001
                pool_key = None

        proc = _spawn(argv, None, tmp_dir, env_extra, loop, queue, keep_open=False)
        peer = harness_rpc.Peer(
            proc,
            queue,
            jsonrpc=True,
            on_request=driver.on_request,
            on_notification=driver.on_notification,
        )
        driver.peer = peer
        reading = loop.create_task(peer.run())

        if pool_key is not None and bool(getattr(proc, '_poolable', isinstance(proc, subprocess.Popen))):
            pooled = harness_pool.pool.register_active(harness_pool.PooledProcess(
                pool_key=pool_key,
                proc=proc,
                queue=queue,
                peer=peer,
                bridge=None,
                session_id='',
                loop=loop,
                peer_task=reading,
            ))

        async def _drive() -> None:
            try:
                running = loop.create_task(driver.run(
                    peer,
                    cwd=tmp_dir,
                    extra_dirs=[],
                    model=clean_model,
                    effort='',
                    resume=None,
                    text=composed_text,
                    full_text=composed_text,
                    mcp_servers=[],
                    images=inline_images,
                ))
                try:
                    await asyncio.wait({running, reading}, return_when=asyncio.FIRST_COMPLETED)
                    if not running.done():
                        await asyncio.wait({running}, timeout=2)
                    if not running.done():
                        raise harness_rpc.Closed('the CLI ended before the turn finished')
                    await running
                finally:
                    if not running.done():
                        running.cancel()
                        try:
                            await running
                        except BaseException:
                            pass
            except (harness_rpc.RpcError, harness_rpc.Closed) as exc:
                hint = _stderr_hint(proc) if isinstance(exc, harness_rpc.Closed) else ''
                events.put_nowait([Event(error=_short(hint or str(exc), 400))])
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning('Headless ACP completion (%s) driver failed', harness.label, exc_info=True)
                hint = _stderr_hint(proc)
                events.put_nowait([Event(error=_short(hint or f'{type(exc).__name__}: {exc}'.rstrip(': '), 400))])
            finally:
                events.put_nowait(None)

        drive_task = loop.create_task(_drive())

        emit_delta = on_delta if (on_delta is not None and not json_mode) else None
        cap = max(1, int(max_chars)) if max_chars else 0
        streamed_parts: list[str] = []
        streamed_len = 0
        emitted_delta_len = 0
        usage: dict[str, int] | None = None
        errors: list[str] = []
        deadline = time.monotonic() + max(0.05, float(timeout))

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f'{harness.label} headless completion timed out after {timeout}s')
            batch = await asyncio.wait_for(events.get(), timeout=remaining)
            if batch is None:
                break
            for event in batch:
                if event.usage:
                    if event.usage_step and usage is not None:
                        usage = {k: usage.get(k, 0) + event.usage.get(k, 0) for k in {*usage, *event.usage}}
                    else:
                        usage = dict(event.usage)
                if event.error:
                    errors.append(event.error)
                if event.text:
                    if not cap or streamed_len < cap + 4096:
                        streamed_parts.append(event.text)
                        streamed_len += len(event.text)
                    if emit_delta is not None:
                        chunk = event.text
                        if cap:
                            remaining_cap = cap - emitted_delta_len
                            if remaining_cap <= 0:
                                chunk = ''
                            elif len(chunk) > remaining_cap:
                                chunk = chunk[:remaining_cap]
                        if chunk:
                            emitted_delta_len += len(chunk)
                            res = emit_delta(chunk)
                            if inspect.isawaitable(res):
                                await res

        if usage:
            with chat_usage.side_call():
                usage_log.note_model(key, clean_model)
                record_usage(usage)

        output_text = ''.join(streamed_parts).strip()
        if cap and len(output_text) > cap:
            output_text = output_text[:cap]

        if errors and (reject_on_error or not output_text):
            detail = errors[-1]
            logger.warning('Headless ACP completion (%s) failed: %s', harness.label, detail)
            return LLMResponse(error=detail, usage=usage, finish_reason='error')

        succeeded = True
        return LLMResponse(
            chunks=[output_text] if output_text else [],
            error=None,
            usage=usage,
            finish_reason='stop',
        )
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        logger.warning('Headless ACP completion (%s) timed out after %ss', harness.label, timeout)
        raise
    except Exception as exc:
        logger.exception('Headless ACP completion (%s) failed', harness.label)
        return LLMResponse(error=str(exc) or type(exc).__name__, finish_reason='error')
    finally:
        try:
            if driver is not None and not succeeded:
                try:
                    await driver.cancel()
                except BaseException:
                    pass
            if drive_task is not None and not drive_task.done():
                drive_task.cancel()
                try:
                    await drive_task
                except BaseException:
                    pass
            if peer is not None and hasattr(peer, 'unbind_handlers'):
                peer.unbind_handlers()
            if pooled is not None:
                # Fresh throwaway tmp_dir is deleted right below, so never park
                # a process whose cwd is about to disappear.
                await asyncio.to_thread(
                    harness_pool.pool.release,
                    pooled,
                    session_id='',
                    reusable=False,
                )
            else:
                if reading is not None and not reading.done():
                    reading.cancel()
                if peer is not None and hasattr(peer, 'close'):
                    peer.close('headless turn finished')
                if proc is not None:
                    proc.detached = True  # type: ignore[attr-defined]
                    await asyncio.to_thread(_stop, proc)
            if reading is not None:
                try:
                    await reading
                except BaseException:
                    pass
            if proc is not None:
                try:
                    await asyncio.to_thread(proc.wait, 2)
                except Exception:
                    pass
        finally:
            await asyncio.to_thread(shutil.rmtree, tmp_dir, ignore_errors=True)


async def complete_headless(
    provider: str,
    model: str,
    prompt: str | list[dict[str, Any]],
    *,
    system: str = '',
    json_mode: bool = False,
    images: list[Any] | tuple[Any, ...] | None = None,
    timeout: float = 120.0,
    max_chars: int = 200_000,
    strict_tool_free: bool = False,
    guard: str | None = None,
    reject_on_error: bool = False,
    temp_prefix: str | None = None,
    on_delta: Callable[[str], Awaitable[None]] | None = None,
) -> LLMResponse:
    """Run a one-shot, isolated, tool-restricted headless CLI completion across
    all 5 built-in harnesses (``claude-code``, ``codex``, ``copilot-cli``,
    ``opencode``, ``antigravity-cli``) and registered custom ``acp:*`` harnesses.

    Always runs inside a fresh empty temporary directory with NO MCP bridge, NO
    workspace mount, and non-blocking process + tempdir cleanup in ``finally``.
    When ``strict_tool_free=True``, only harnesses in
    ``STRICT_TOOL_FREE_HARNESSES`` (``claude-code``, ``opencode``) are allowed.
    When ``on_delta`` is provided and ``not json_mode``, invokes
    ``await on_delta(chunk_text)`` incrementally as text chunks arrive while
    still returning the complete final ``LLMResponse`` with usage metadata.
    """
    from cognitrix import usage as usage_log
    from cognitrix.providers.base import record_usage
    from cognitrix.usage import chat as chat_usage

    key = harness_key(provider)
    if acp_registry.is_custom_acp_provider(key) and not strict_tool_free:
        return await complete_acp_headless(
            key,
            model,
            prompt,
            system=system,
            json_mode=json_mode,
            images=images,
            timeout=timeout,
            max_chars=max_chars,
            guard=guard,
            reject_on_error=reject_on_error,
            temp_prefix=temp_prefix,
            on_delta=on_delta,
        )
    ok, program_or_why = can_complete_headless(key or provider, strict_tool_free=strict_tool_free)
    if not ok:
        return LLMResponse(llm_response='', error=program_or_why, finish_reason='error')
    program = program_or_why
    harness = HARNESSES[key]
    clean_model = str(model or '').strip()
    if clean_model in ('default', 'auto') and key != 'copilot-cli':
        clean_model = ''

    system_text, body_text, all_images = _flatten_headless_prompt(
        prompt, system=system, explicit_images=images,
    )

    prefix = temp_prefix or f'cognitrix-headless-{key}-'
    tmp_dir = await asyncio.to_thread(tempfile.mkdtemp, prefix=prefix)
    try:
        os.chmod(tmp_dir, 0o700)
    except OSError:
        pass

    proc: subprocess.Popen | None = None
    try:
        staged: list[harness_attach.Attached] = []
        if all_images:
            staged = await asyncio.to_thread(_stage_headless_images, all_images, tmp_dir)

        emit_delta = on_delta if (on_delta is not None and not json_mode) else None
        inline_claude = key == 'claude-code' and any(item.inline for item in staged)
        if key in ('codex', 'copilot-cli', 'opencode'):
            cli_image_paths = [item.path for item in staged]
            referenced_images: list[harness_attach.Attached] = []
        elif key == 'claude-code':
            cli_image_paths = []
            referenced_images = [item for item in staged if not item.inline]
        else:
            # antigravity-cli has no --image/--attachment flag: reference staged paths in tmp_dir.
            cli_image_paths = []
            referenced_images = list(staged)

        if strict_tool_free and not cli_image_paths and not inline_claude and emit_delta is None:
            built = build_background_summary_command(key, program, model=clean_model, cwd=tmp_dir)
            if built is None:
                return LLMResponse(
                    llm_response='',
                    error=f'{harness.label} has no strict tool-free headless mode.',
                    finish_reason='error',
                )
            argv, env_extra = built
        else:
            argv, env_extra = build_headless_command(
                key,
                program,
                model=clean_model,
                cwd=tmp_dir,
                image_paths=cli_image_paths,
                stream_input=inline_claude,
                include_partial=(key == 'claude-code' and emit_delta is not None),
            )

        composed_text = _compose_headless_stdin_text(
            system_text,
            body_text,
            guard=guard,
            json_mode=json_mode,
            referenced_images=referenced_images,
        )
        if inline_claude:
            stdin_payload = stdin_message('claude-code', composed_text, staged)
        elif key == 'antigravity-cli':
            stdin_payload = stdin_message('antigravity-cli', composed_text)
        else:
            stdin_payload = composed_text

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        proc = _spawn(argv, stdin_payload, tmp_dir, env_extra, loop, queue, keep_open=False)

        whole = key in WHOLE_MESSAGES
        streamed_parts: list[str] = []
        streamed_len = 0
        cap = max(1, int(max_chars)) if max_chars else 0
        emitted_delta_len = 0
        emitted_non_ws = False
        pending_sep = ''
        last_whole_text = ''
        final_text = ''
        usage: dict[str, int] | None = None
        used_model = ''
        errors: list[str] = []
        ended_on_result = False
        deadline = time.monotonic() + max(0.05, float(timeout))

        async def _send_delta(text: str) -> None:
            nonlocal emitted_delta_len
            if emit_delta is None or not text:
                return
            chunk = text
            if cap:
                remaining_cap = cap - emitted_delta_len
                if remaining_cap <= 0:
                    return
                if len(chunk) > remaining_cap:
                    chunk = chunk[:remaining_cap]
            if not chunk:
                return
            emitted_delta_len += len(chunk)
            res = emit_delta(chunk)
            if inspect.isawaitable(res):
                await res

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f'{harness.label} headless completion timed out after {timeout}s')
            line = await asyncio.wait_for(queue.get(), timeout=remaining)
            if line is None:
                break
            for event in parse_line(key, line):
                if event.model:
                    used_model = event.model
                elif not used_model and event.by_model:
                    used_model = next(iter(event.by_model))
                if event.usage:
                    if event.usage_step and usage is not None:
                        usage = {k: usage.get(k, 0) + event.usage.get(k, 0) for k in {*usage, *event.usage}}
                    else:
                        usage = dict(event.usage)
                if event.error:
                    errors.append(event.error)
                if event.final_text:
                    final_text = event.final_text
                if event.text:
                    if whole:
                        if event.text.strip():
                            last_whole_text = event.text
                            if emit_delta is not None:
                                piece = event.text.strip()
                                delta = f'\n\n{piece}' if emitted_non_ws else piece
                                if not cap or streamed_len < cap + 4096:
                                    streamed_parts.append(delta)
                                    streamed_len += len(delta)
                                emitted_non_ws = True
                                await _send_delta(delta)
                    else:
                        if event.text_separator:
                            if emitted_non_ws:
                                pending_sep = event.text
                        else:
                            if pending_sep:
                                if not cap or streamed_len < cap + 4096:
                                    streamed_parts.append(pending_sep)
                                    streamed_len += len(pending_sep)
                                await _send_delta(pending_sep)
                                pending_sep = ''
                            if not cap or streamed_len < cap + 4096:
                                streamed_parts.append(event.text)
                                streamed_len += len(event.text)
                            await _send_delta(event.text)
                            if event.text.strip():
                                emitted_non_ws = True
                if key == 'claude-code' and event.turn_end:
                    ended_on_result = True
            if ended_on_result:
                break

        code: int | None
        if ended_on_result:
            code = proc.poll()
        else:
            wait_for = max(0.1, min(10.0, deadline - time.monotonic()))
            try:
                code = await asyncio.to_thread(proc.wait, wait_for)
            except subprocess.TimeoutExpired:
                code = proc.poll()

        if usage:
            with chat_usage.side_call():
                usage_log.note_model(key, used_model or clean_model)
                record_usage(usage)

        if whole:
            if emit_delta is not None and streamed_parts:
                output_text = ''.join(streamed_parts).strip()
            else:
                output_text = last_whole_text.strip() or final_text.strip()
        else:
            output_text = ''.join(streamed_parts).strip() or final_text.strip()
        if cap and len(output_text) > cap:
            output_text = output_text[:cap]

        if errors and (reject_on_error or not output_text):
            detail = errors[-1]
            logger.warning('Headless CLI completion (%s) failed: %s', harness.label, detail)
            return LLMResponse(error=detail, usage=usage, finish_reason='error')
        if code not in (0, None) and (reject_on_error or not output_text):
            hint = _stderr_hint(proc) or f'exited with code {code}'
            logger.warning('Headless CLI completion (%s) failed: %s', harness.label, hint)
            return LLMResponse(error=hint, usage=usage, finish_reason='error')

        if emit_delta is not None and not emitted_non_ws and output_text:
            emitted_non_ws = True
            await _send_delta(output_text)

        resp = LLMResponse(
            chunks=[output_text] if output_text else [],
            error=None,
            usage=usage,
            finish_reason='stop',
        )
        return resp
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        logger.warning('Headless CLI completion (%s) timed out after %ss', harness.label, timeout)
        raise
    except Exception as exc:
        logger.exception('Headless CLI completion (%s) failed', harness.label)
        return LLMResponse(error=str(exc) or type(exc).__name__, finish_reason='error')
    finally:
        try:
            if proc is not None:
                proc.detached = True  # type: ignore[attr-defined]
                await asyncio.to_thread(_stop, proc)
                try:
                    await asyncio.to_thread(proc.wait, 2)
                except Exception:
                    pass
        finally:
            await asyncio.to_thread(shutil.rmtree, tmp_dir, ignore_errors=True)


async def stream_headless(
    provider: str,
    model: str,
    prompt: str | list[dict[str, Any]],
    *,
    system: str = '',
    json_mode: bool = False,
    images: list[Any] | tuple[Any, ...] | None = None,
    timeout: float = 120.0,
    max_chars: int = 200_000,
    strict_tool_free: bool = False,
    guard: str | None = None,
    reject_on_error: bool = False,
    temp_prefix: str | None = None,
) -> AsyncIterator[LLMResponse]:
    """Run ``complete_headless(..., on_delta=...)`` in a background task and
    yield incremental ``LLMResponse`` chunks live as deltas arrive, ending with
    a final accounting/metadata chunk.

    If the consumer breaks out early or cancels, the background completion task
    (and its underlying subprocess) is cancelled and cleaned up cleanly.
    """
    delta_queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

    async def _on_delta(chunk: str) -> None:
        if chunk:
            delta_queue.put_nowait(('delta', chunk))

    async def _runner() -> None:
        sent_terminal = False
        terminal_exc: BaseException | None = None
        try:
            fn = complete_headless
            kw: dict[str, Any] = {
                'system': system,
                'json_mode': json_mode,
                'images': images,
                'timeout': timeout,
                'max_chars': max_chars,
                'strict_tool_free': strict_tool_free,
                'guard': guard,
                'reject_on_error': reject_on_error,
                'temp_prefix': temp_prefix,
            }
            try:
                params = inspect.signature(fn).parameters
                if 'on_delta' in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                    kw['on_delta'] = _on_delta
            except (TypeError, ValueError):
                kw['on_delta'] = _on_delta
            resp = await fn(provider, model, prompt, **kw)
            delta_queue.put_nowait(('done', resp))
            sent_terminal = True
        except BaseException as exc:  # noqa: BLE001
            terminal_exc = exc
            if isinstance(exc, asyncio.CancelledError):
                raise
        finally:
            if not sent_terminal:
                delta_queue.put_nowait(('exc', terminal_exc if terminal_exc is not None else asyncio.CancelledError()))

    task = asyncio.create_task(_runner())
    accumulated_chunks: list[str] = []
    emitted_any = False
    try:
        while True:
            kind, payload = await delta_queue.get()
            if kind == 'delta':
                emitted_any = True
                accumulated_chunks.append(payload)
                yield LLMResponse(
                    chunks=[payload],
                    current_chunk=payload,
                    current_text=payload,
                    finish_reason=None,
                )
            elif kind == 'exc':
                raise payload
            elif kind == 'done':
                final_resp: LLMResponse = payload
                if not emitted_any:
                    final_resp.current_chunk = final_resp.llm_response or ''
                    final_resp.current_text = final_resp.current_chunk
                    yield final_resp
                else:
                    final_text = final_resp.llm_response or ''.join(accumulated_chunks)
                    meta = LLMResponse(
                        chunks=[final_text] if final_text else list(accumulated_chunks),
                        error=final_resp.error,
                        usage=final_resp.usage,
                        timing=final_resp.timing,
                        finish_reason=final_resp.finish_reason or ('error' if final_resp.error else 'stop'),
                    )
                    meta.current_chunk = ''
                    meta.current_text = ''
                    yield meta
                break
    finally:
        if not task.done():
            task.cancel()
        try:
            await task
        except BaseException:
            pass


def _background_summary_stdin(
    prompt: list[dict[str, Any]],
    *,
    guard: str | None = None,
) -> str:
    system_text, body_text, _ = _flatten_headless_prompt(prompt)
    effective_guard = _DEFAULT_BACKGROUND_SUMMARY_GUARD if guard is None else guard.strip()
    return _compose_headless_stdin_text(system_text, body_text, guard=effective_guard)


async def background_summarize(
    llm: Any,
    prompt: list[dict[str, Any]],
    *,
    timeout: float = 300.0,
    guard: str | None = None,
    reject_on_error: bool = False,
) -> str | None:
    """Backwards-compatible wrapper around ``complete_headless(..., strict_tool_free=True)``
    for isolated, strictly tool-free summarization on supported CLIs (Claude Code, OpenCode).

    Returns ``None`` without spawning when the provider has no verified
    tool-free mode (such as Codex CLI) or cannot run locally, so compaction
    cleanly falls back to the API summarizer.
    """
    key = str(getattr(llm, 'provider', '') or '').strip().lower()
    ok, program_or_why = can_background_summarize(key)
    if not ok:
        logger.warning('Background CLI compaction unavailable: %s', program_or_why)
        return None
    model = str(getattr(llm, 'model', '') or '').strip()
    if model in ('default', 'auto'):
        model = ''

    effective_guard = _DEFAULT_BACKGROUND_SUMMARY_GUARD if guard is None else guard
    result = await complete_headless(
        key,
        model,
        prompt,
        timeout=timeout,
        strict_tool_free=True,
        guard=effective_guard,
        reject_on_error=reject_on_error,
        temp_prefix=f'cognitrix-compact-{key}-',
    )
    if result.error:
        return ''
    return result.llm_response
