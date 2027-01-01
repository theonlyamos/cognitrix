"""Tool calls a coding agent CLI makes, as the chat's usual tool cards.

Every CLI reports its tool calls in its own shape (Claude Code's tool_use
blocks, Codex items, ACP tool_call updates, ...). The readers in harness.py
and harness_rpc.py turn each into one plain dict:

    {'id', 'name', 'server', 'params', 'status', 'result'}

with ``status`` 'started', 'done' or 'error', and a ``name`` people can read
("Run command", "Read file", "github create_issue"), so the chat shows the
same cards it shows for any other model instead of raw log lines.
"""
from __future__ import annotations

import json
import re
from typing import Any

from cognitrix.providers.harness_bridge import SERVER_NAME

RESULT_CHARS = 4000
"""How much of a tool's output a card keeps."""

_LABELS = {
    # Commands
    'bash': 'Run command', 'shell': 'Run command', 'run_shell_command': 'Run command',
    'command_execution': 'Run command', 'commandexecution': 'Run command', 'execute': 'Run command',
    'powershell': 'Run command', 'exec_command': 'Run command', 'local_shell': 'Run command',
    'bashoutput': 'Read command output', 'bash_output': 'Read command output',
    'read_bash': 'Read command output', 'write_bash': 'Send to command',
    'killshell': 'Stop command', 'killbash': 'Stop command', 'stop_bash': 'Stop command',
    # Files
    'read': 'Read file', 'read_file': 'Read file', 'view': 'Read file', 'read_many_files': 'Read files',
    'notebookread': 'Read notebook',
    'write': 'Write file', 'write_file': 'Write file', 'create': 'Create file',
    'edit': 'Edit file', 'multiedit': 'Edit file', 'replace': 'Edit file', 'str_replace': 'Edit file',
    'str_replace_editor': 'Edit file', 'notebookedit': 'Edit notebook',
    'apply_patch': 'Edit files', 'patch': 'Edit files', 'file_change': 'Edit files', 'filechange': 'Edit files',
    'delete': 'Delete file', 'move': 'Move file',
    'glob': 'Find files', 'list': 'List folder', 'ls': 'List folder', 'list_directory': 'List folder',
    'grep': 'Search files', 'search_file_content': 'Search files', 'search': 'Search files',
    # Web
    'webfetch': 'Fetch page', 'web_fetch': 'Fetch page', 'fetch': 'Fetch page',
    'websearch': 'Web search', 'web_search': 'Web search', 'google_web_search': 'Web search',
    # Antigravity CLI
    'run_command': 'Run command', 'view_file': 'Read file', 'write_to_file': 'Write file',
    'replace_file_content': 'Edit file', 'multi_replace_file_content': 'Edit file', 'list_dir': 'List folder',
    'grep_search': 'Search files', 'find_by_name': 'Find files', 'read_url_content': 'Fetch page',
    'search_web': 'Web search',
    # The CLI's own bookkeeping
    'task': 'Sub-agent', 'agent': 'Sub-agent',
    # Codex sub-agents (collab tool calls)
    'spawn_agent': 'Start sub-agent', 'send_input': 'Message sub-agent', 'wait': 'Wait for sub-agents',
    'close_agent': 'Close sub-agent',
    'todowrite': 'Update to-do list', 'todoread': 'Read to-do list', 'write_todos': 'Update to-do list',
    'todo_list': 'Update to-do list', 'update_plan': 'Update plan', 'exitplanmode': 'Finish plan',
    'save_memory': 'Save memory', 'skill': 'Use skill', 'think': 'Think',
}

# ACP tool kinds (Copilot CLI, OpenCode and agy in 'ask' mode).
KIND_LABELS = {
    'read': 'Read file', 'edit': 'Edit file', 'delete': 'Delete file', 'move': 'Move file',
    'search': 'Search files', 'execute': 'Run command', 'think': 'Think', 'fetch': 'Fetch page',
}

HIDDEN = frozenset({'report_intent'})
"""Calls that are the CLI talking to itself, not work worth a card."""


def _safe(text: str) -> str:
    """A name that also works as a model's tool name when the chat goes on
    with another model (letters, digits, spaces, _ and -; 64 at most)."""
    text = re.sub(r'[^A-Za-z0-9 _-]+', ' ', str(text or '')).strip()
    return re.sub(r'\s+', ' ', text)[:64] or 'Tool'


def label(name: Any, server: Any = '', kind: Any = '') -> str:
    """What the card calls this tool."""
    name, server = str(name or '').strip(), str(server or '').strip()
    if not server and name.startswith('mcp__'):
        parts = name.split('__', 2)
        if len(parts) == 3:
            server, name = parts[1], parts[2]
    if server:
        return _safe(f'{server} {name}')
    known = _LABELS.get(name.lower())
    if known:
        return known
    if not name and kind:
        return KIND_LABELS.get(str(kind).lower(), 'Tool')
    return _safe(name)


def is_lent(name: Any, server: Any = '', lent: frozenset[str] | set[str] = frozenset()) -> bool:
    """Whether this is one of the agent's own Cognitrix tools, lent to the CLI
    for the turn (harness_bridge.py). Those show their own card when they run."""
    name, server = str(name or ''), str(server or '')
    if server:
        return server == SERVER_NAME
    # Claude Code mcp__cognitrix__x, some mcp_cognitrix_x, others cognitrix.x and the like.
    for prefix in (f'mcp__{SERVER_NAME}__', f'mcp_{SERVER_NAME}_', f'{SERVER_NAME}__', f'{SERVER_NAME}_', f'{SERVER_NAME}-',
                   f'{SERVER_NAME}.', f'{SERVER_NAME}/', f'{SERVER_NAME}:'):
        if name.startswith(prefix):
            return True
    return bool(lent) and name in lent


def result_text(value: Any, limit: int = RESULT_CHARS) -> str:
    """A tool's output as text for its card."""
    if value is None:
        return ''
    if isinstance(value, str):
        text = value
    elif isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict):
                inner = item.get('content') if item.get('type') == 'content' else None
                if isinstance(inner, dict):
                    item = inner
                if item.get('type') == 'text' or 'text' in item:
                    parts.append(str(item.get('text') or ''))
                elif item.get('type') == 'diff' and item.get('path'):
                    parts.append(f"Changed {item['path']}")
                elif item.get('type') == 'image':
                    parts.append('[image]')
                else:
                    parts.append(result_text(item, limit))
            else:
                parts.append(str(item))
        text = '\n'.join(p for p in parts if p)
    elif isinstance(value, dict):
        if not value:
            return ''
        for key in ('content', 'output', 'aggregated_output', 'aggregatedOutput', 'stdout', 'text', 'result',
                    'error', 'stderr', 'message', 'detail'):
            if value.get(key) not in (None, '', []):
                return result_text(value[key], limit)
        try:
            text = json.dumps(value, ensure_ascii=False, indent=2)
        except (TypeError, ValueError):
            text = str(value)
    else:
        text = str(value)
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + f'\n… ({len(text) - limit} more characters)'


def params_of(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return {'input': value} if value else {}
        return parsed if isinstance(parsed, dict) else {'input': parsed}
    return {} if value in (None, '', [], {}) else {'input': value}


def call(call_id: Any, name: Any, params: Any = None, *, status: str = 'started', result: Any = None,
         server: Any = '', kind: Any = '') -> dict[str, Any]:
    """One tool card update."""
    return {
        'id': str(call_id or ''),
        'raw_name': str(name or ''),
        'server': str(server or ''),
        'name': label(name, server, kind),
        'params': params_of(params),
        'status': status if status in ('started', 'done', 'error') else 'done',
        'result': result_text(result),
    }


def codex_collab(item: dict[str, Any]) -> tuple[str, dict[str, Any], bool, str]:
    """(tool, input, failed?, result) of a Codex sub-agent call: a
    ``collab_tool_call`` item (codex exec) or ``collabAgentToolCall`` (app-server)."""
    tool = str(item.get('tool') or 'agent')
    prompt = item.get('prompt')
    agents = item.get('receiver_thread_ids') or item.get('receiverThreadIds') or []
    params: dict[str, Any] = {}
    if prompt:
        params['prompt'] = prompt
    if agents:
        params['agents'] = agents
    states = item.get('agents_states') or item.get('agentsStates') or {}
    lines = []
    if isinstance(states, dict):
        for agent, state in states.items():
            if isinstance(state, dict):
                said = state.get('message')
                lines.append(f"{agent}: {state.get('status') or ''}" + (f' - {said}' if said else ''))
    failed = str(item.get('status') or '') == 'failed'
    return tool, params, failed, '\n'.join(lines)


def mcp_result(item: dict[str, Any]) -> tuple[bool, Any]:
    """(failed?, what to show) for a Codex MCP tool call item. A failed call may
    explain itself in ``result.content`` with ``error`` empty."""
    err = item.get('error')
    result = item.get('result')
    is_error = isinstance(result, dict) and bool(result.get('isError') or result.get('is_error'))
    failed = item.get('status') == 'failed' or bool(err) or is_error
    if failed and err:
        return True, err.get('message') if isinstance(err, dict) else err
    return failed, result


def line(card: dict[str, Any]) -> str:
    """The card as one line, for places without cards (the command line)."""
    params = card.get('params') or {}
    for key in ('command', 'cmd', 'CommandLine', 'file_path', 'filePath', 'path', 'AbsolutePath', 'TargetFile',
                'pattern', 'url', 'query', 'description', 'title'):
        if params.get(key):
            text = ' '.join(str(params[key]).split())
            return f"› {card['name']}: {text[:160] + '…' if len(text) > 160 else text}"
    return f"› {card['name']}"


CHECKLIST_TOOLS: frozenset[str] = frozenset({
    'update_steps',
    'todowrite',
    'todo_write',
    'write_todos',
    'todo_list',
    'update_plan',
    'update_to_do_list',
    'update_todo_list',
    'update to-do list',
    'update plan',
})
"""Tool names / card labels that update a live task checklist."""

_STEP_STATUS_MAP: dict[str, str] = {
    'pending': 'pending',
    'todo': 'pending',
    'queued': 'pending',
    'not_started': 'pending',
    'in_progress': 'in_progress',
    'running': 'in_progress',
    'active': 'in_progress',
    'started': 'in_progress',
    'working': 'in_progress',
    'done': 'done',
    'completed': 'done',
    'complete': 'done',
    'finished': 'done',
    'success': 'done',
    'succeeded': 'done',
    'skipped': 'skipped',
    'skip': 'skipped',
    'cancelled': 'skipped',
    'canceled': 'skipped',
    'failed': 'failed',
    'fail': 'failed',
    'error': 'failed',
    'errored': 'failed',
}

_MAX_STEP_TITLE_CHARS = 140
_MAX_STEPS = 20


def _norm_checklist_name(value: Any) -> str:
    s = str(value or '').strip().lower()
    if s.startswith('mcp__'):
        parts = s.split('__', 2)
        if len(parts) == 3:
            s = parts[2]
    return s


def is_checklist_tool(name: Any, raw_name: Any = '') -> bool:
    """Whether ``name`` or ``raw_name`` represents a checklist/plan update tool."""
    for candidate in (name, raw_name):
        norm = _norm_checklist_name(candidate)
        if not norm:
            continue
        if norm in CHECKLIST_TOOLS or re.sub(r'[\s-]+', '_', norm) in CHECKLIST_TOOLS:
            return True
    return False


def _normalize_step_status(raw_status: Any) -> str:
    key = str(raw_status or '').strip().lower().replace('-', '_').replace(' ', '_')
    return _STEP_STATUS_MAP.get(key, 'pending')


def extract_steps(name: Any, params: Any, raw_name: Any = '') -> list[dict[str, str]] | None:
    """Normalize Antigravity, Claude Code, or Codex checklist/plan payloads.

    Returns up to 20 ``{'title': str, 'status': str}`` entries, or ``None`` if
    this is not a checklist tool or contains no valid non-blank steps.
    """
    if not is_checklist_tool(name, raw_name):
        return None

    parsed = params_of(params)
    raw_items: Any = None
    for key in ('steps', 'todos', 'items', 'plan'):
        if key in parsed and parsed[key] is not None:
            raw_items = parsed[key]
            break
    if raw_items is None and isinstance(params, list):
        raw_items = params
    if isinstance(raw_items, str):
        try:
            raw_items = json.loads(raw_items)
        except ValueError:
            return None
    if not isinstance(raw_items, list):
        return None

    steps: list[dict[str, str]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        raw_title = ''
        for key in ('title', 'content', 'step', 'task', 'activeForm'):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                raw_title = val
                break
        title = raw_title.strip()
        if not title:
            continue
        if len(title) > _MAX_STEP_TITLE_CHARS:
            title = title[:_MAX_STEP_TITLE_CHARS].rstrip()
        if not title:
            continue
        status = _normalize_step_status(item.get('status'))
        steps.append({'title': title, 'status': status})
        if len(steps) >= _MAX_STEPS:
            break

    return steps or None
