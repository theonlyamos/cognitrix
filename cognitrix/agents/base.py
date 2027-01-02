import asyncio
import contextlib
import json
import logging
import os
import re
import weakref
from collections.abc import Callable
from enum import Enum
from typing import TYPE_CHECKING, Any, Optional, TypeAlias

from cognitrix import audit
from cognitrix.agents.templates import ASSISTANT_SYSTEM_PROMPT
from cognitrix.app_settings import get as app_setting
from cognitrix.common.encoding import status_print
from cognitrix.computer import OWN_APP_BUSY, own_app_busy, remember_loop
from cognitrix.computer import apps as computer_apps
from cognitrix.errors import ExecutionControlError
from cognitrix.models import Agent, Message, Tool
from cognitrix.models.tool import MCPTool
from cognitrix.providers.base import LLM
from cognitrix.safety.approval_gate import OPERATION_BLOCKED_PREFIX, ApprovalGate, ToolCall
from cognitrix.safety.destructive_ops import (
    _RISK_ORDER,
    DestructiveOpDetector,
    RiskAssessment,
    RiskLevel,
    mcp_tool_risk,
)
from cognitrix.safety.permissions import (
    ToolDecision,
    apply_target_level,
    decide_tool_call,
    needs_person,
    read_only_block,
    read_only_run,
    visible_tools,
)
from cognitrix.tools.base import ToolManager
from cognitrix.tools.resilient_tool_wrapper import ResilientToolManager, ToolResult
from cognitrix.tools.utils import ToolCallResult, ToolOutcome
from cognitrix.utils import extract_json
from cognitrix.utils.llm_response import LLMResponse

if TYPE_CHECKING:
    from cognitrix.sessions.base import Session

logger = logging.getLogger('cognitrix.log')

AgentList: TypeAlias = list['Agent']

# Cap on a single tool result entering chat history. It was 8,000, well under
# what the tools themselves return (shell 30k, Read File 32k), so agents saw
# files and logs cut short. Older results are shortened by the prompt builder,
# so a larger one only costs while it is recent. A setting; 0 for no cap.
MAX_TOOL_RESULT_CHARS = 32_000


def tool_result_chars() -> int:
    raw = app_setting('COGNITRIX_TOOL_RESULT_CHARS')
    try:
        value = int(raw) if raw not in (None, '') else MAX_TOOL_RESULT_CHARS
    except (TypeError, ValueError):
        value = MAX_TOOL_RESULT_CHARS
    return max(0, value)

# Bound simultaneous executions without limiting how many calls a turn may
# make. The limiter is shared by every batch on the same event loop (the normal
# deployment model is one loop per server process).
# 0 means no limit (the default): every call in a batch runs at once.
_DEFAULT_MAX_CONCURRENT_TOOL_CALLS = 0


def _parse_max_concurrent_tool_calls(raw: str | None) -> int:
    try:
        value = int(raw) if raw not in (None, '') else _DEFAULT_MAX_CONCURRENT_TOOL_CALLS
    except (TypeError, ValueError):
        logger.warning(
            "Invalid COGNITRIX_MAX_CONCURRENT_TOOL_CALLS=%r; using no limit", raw,
        )
        return _DEFAULT_MAX_CONCURRENT_TOOL_CALLS
    return max(0, value)


MAX_CONCURRENT_TOOL_CALLS = _parse_max_concurrent_tool_calls(
    app_setting('COGNITRIX_MAX_CONCURRENT_TOOL_CALLS')
)

_TOOL_EXECUTION_LIMITERS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


_PATH_ARGUMENT_NAMES = ('file_path', 'path', 'filepath', 'filename', 'target_file')
_PATH_LOCKS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _path_lock_for(params: dict[str, Any]) -> asyncio.Lock | None:
    """One lock per file path, so calls on the same file run one at a time.

    Parallel Edit calls on one file each read the old content and wrote back
    their own version, so all but the last edit were lost while every call
    reported success. Calls on different files still run concurrently.
    """
    raw = next(
        (params[name] for name in _PATH_ARGUMENT_NAMES
         if isinstance(params.get(name), str) and params[name].strip()),
        None,
    )
    if raw is None:
        return None
    # File tools resolve relative paths against the primary working folder.
    try:
        from cognitrix.common.folders import primary_folder
        base = str(primary_folder())
    except Exception:
        base = os.getcwd()
    key = os.path.normcase(os.path.abspath(os.path.join(base, os.path.expanduser(raw.strip()))))
    loop = asyncio.get_running_loop()
    locks = _PATH_LOCKS.get(loop)
    if locks is None:
        locks = weakref.WeakValueDictionary()
        _PATH_LOCKS[loop] = locks
    lock = locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        locks[key] = lock
    return lock


def _tool_execution_limiter(owner: str = '') -> asyncio.Semaphore | None:
    """Return the limiter shared by one agent's tool calls in one chat.

    It used to be one limiter for the whole server, so every chat, swarm
    worker and helper agent shared MAX_CONCURRENT_TOOL_CALLS slots: a few slow
    or hung calls anywhere left every other agent waiting on "running" tool
    calls that had not started. Batches of the same agent in the same chat
    still share one limit.
    """
    loop = asyncio.get_running_loop()
    configured = MAX_CONCURRENT_TOOL_CALLS
    if configured <= 0:
        return None  # no limit
    entry = _TOOL_EXECUTION_LIMITERS.get(loop)
    if entry is None or entry[0] != configured:
        entry = (configured, {})
        _TOOL_EXECUTION_LIMITERS[loop] = entry
    limiters: dict[str, asyncio.Semaphore] = entry[1]
    limiter = limiters.get(owner)
    if limiter is None:
        if len(limiters) >= _MAX_IDLE_LIMITERS:
            # Forget limiters nobody is using (all slots free, nobody waiting).
            for key in [k for k, sem in limiters.items()
                        if sem._value >= configured and not getattr(sem, '_waiters', None)]:
                limiters.pop(key, None)
        limiter = limiters[owner] = asyncio.Semaphore(configured)
    return limiter


_MAX_IDLE_LIMITERS = 256

# A tool call that holds a slot longer than this is stopped, so one hung call
# (a site that never answers, a stuck program) can't hold the reply forever.
_DEFAULT_TOOL_TIMEOUT_SECONDS = 900


def tool_timeout_seconds() -> float | None:
    """Most seconds one tool call may run; None for no limit (setting 0)."""
    raw = app_setting('COGNITRIX_TOOL_TIMEOUT')
    try:
        value = float(raw) if raw not in (None, '') else _DEFAULT_TOOL_TIMEOUT_SECONDS
    except (TypeError, ValueError):
        value = _DEFAULT_TOOL_TIMEOUT_SECONDS
    return value if value > 0 else None



async def _limit_for(tool: Any, params: Any, agent: Any, app_limit: float | None) -> float | None:
    """Most seconds this call may run: an MCP server's own limit wins over the app's.

    Covers a server's own tools, the same tools wrapped for a task run, and
    Run Mcp Tool (which names its server in the arguments). The server's
    saved setting is read now, so a changed or cleared limit applies at once.
    The MCP client stops the call at the server's limit and says so; the few
    seconds added here let that answer through before this outer limit.

    This outer limit also covers connecting to the server first (starting a
    command, a handshake), so the time the server may take to connect is
    added: the tool's own limit starts once it is connected.
    """
    inner = getattr(tool, '__dict__', {}).get('_delegate') or tool
    key = getattr(inner, '_mcp_server', None)
    own: float | None = None
    connect = 0.0
    try:
        from cognitrix.mcp import registry
        from cognitrix.mcp.client import connect_timeout

        name = _normal_tool_key(getattr(inner, 'name', ''))
        if key:
            own = await registry.tool_limit(str(key), getattr(inner, '_mcp_time_limit', None))
            connect = await registry.connect_allowance(str(key))
        elif getattr(inner, 'category', None) == 'mcp' and name == 'run_mcp_tool' and isinstance(params, dict):
            server = str(params.get('server') or '')
            config = next((c for c in await registry.agent_servers(agent) if registry.matches(c, server)), None)
            own = float(config.tool_timeout) if config is not None and config.tool_timeout else None
            connect = connect_timeout(config) if config is not None else 0.0
    except Exception:
        logger.exception("Could not read an MCP server's tool time limit")
    if own:
        return own + connect + 10
    return app_limit + connect if app_limit else app_limit


def _normal_tool_key(name: Any) -> str:
    return re.sub(r'[\s\-_]+', '_', str(name or '').strip()).lower()

class ToolBatchCancelled(asyncio.CancelledError):
    """Cancellation carrying the completed and still-outstanding batch state."""

    def __init__(
        self,
        completed_result: dict[str, Any],
        unresolved_tool_calls: list[dict[str, Any]],
        completed_results_by_index: dict[int, dict[str, Any]],
    ):
        super().__init__("Tool batch cancelled")
        self.completed_result = completed_result
        self.unresolved_tool_calls = unresolved_tool_calls
        self.completed_results_by_index = completed_results_by_index


def _truncate_tool_result(content: str) -> str:
    limit = tool_result_chars()
    if not limit or len(content) <= limit:
        return content
    dropped = len(content) - limit
    return (
        content[:limit]
        + f"\n[truncated {dropped} chars — re-run the tool with a narrower range if you need more]"
    )


def _approval_owner(interface: str) -> str | None:
    """The person whose saved answers apply to this turn (None = the CLI)."""
    from cognitrix.safety.approval_gate import web_turn_ctx

    owner = (web_turn_ctx.get(None) or {}).get('user_key')
    if not owner and interface == 'task':
        from cognitrix.tasks.approvals import task_turn_ctx

        owner = (task_turn_ctx.get(None) or {}).get('user_id')
    return str(owner) if owner else None


def _coords_normalized_for(llm: Any) -> bool:
    """Whether desktop tools read the model's x/y as Gemini's 0-1000 grid
    (tools/misc.py coords_normalized): direct Gemini providers, OpenRouter
    Gemini, and Gemini models served through CLI/ACP harnesses."""
    if llm is None:
        return False
    from cognitrix.providers.base import uses_gemini_coords

    return uses_gemini_coords(getattr(llm, 'provider', ''), getattr(llm, 'model', None))


_DESKTOP_TOOL_NAMES = frozenset({
    'take_screenshot', 'text_input', 'key_press', 'hot_key', 'mouse_click',
    'mouse_double_click', 'mouse_right_click', 'mouse_middle_click', 'mouse_move', 'mouse_drag', 'mouse_scroll',
    # background computer use (cognitrix/computer): one at a time, in order
    'list_windows', 'list_monitors', 'open_app', 'look_at_window', 'show_screenshot', 'click_element', 'set_text',
    'click_in_window', 'move_mouse_in_window', 'drag_in_window', 'mouse_button_in_window',
    'type_in_window', 'press_key_in_window', 'key_hold_in_window', 'scroll_window', 'manage_window',
    'clipboard_read', 'clipboard_write', 'wait_in_window', 'upload_file', 'run_page_script',
    'run_action_plan', 'show_on_screen', 'do_in_window',
    'ask_to_take_over',
})


def _tool_outcome(value: Any) -> ToolOutcome:
    """Normalize legacy tool values into the stable public result contract."""
    if isinstance(value, ToolCallResult) and value.outcome:
        return value.outcome
    return ToolOutcome.success(str(value))


async def _watch_opened_pull_requests(tool: Any, params: dict[str, Any], outcome: ToolOutcome) -> ToolOutcome:
    """A tool call that opened a GitHub pull request starts watching it
    (cognitrix/tasks/pr_autowatch.py); the agent is told in the result."""
    from cognitrix.tasks import pr_autowatch

    name = str(getattr(tool, 'name', '') or '')
    note = await pr_autowatch.after_tool(name, params, outcome.text)
    if not note:
        return outcome
    return outcome.model_copy(update={'text': f'{outcome.text}\n\n{note}'})


async def _hide_saved_secrets(outcome: ToolOutcome) -> ToolOutcome:
    """Scrub the person's saved credential values out of a tool result.

    A site, a file or a shell command can echo a token back; the model must
    never see it. Values show up as ``[NAME hidden]`` instead.
    """
    from cognitrix.credentials import redact, redaction_map_for
    from cognitrix.tools.utils import current_execution_context

    owner = current_execution_context().user_id
    if not owner:
        return outcome
    try:
        secrets_map = await redaction_map_for(str(owner))
    except Exception:
        logger.exception("Could not load saved credentials to scrub a tool result")
        return outcome
    if not secrets_map:
        return outcome
    data = outcome.model_dump()
    data['text'] = redact(data['text'], secrets_map)
    data['warnings'] = [redact(w, secrets_map) for w in data.get('warnings') or []]
    if data.get('error'):
        data['error']['message'] = redact(data['error']['message'], secrets_map)
    if isinstance(data.get('page'), dict):
        data['page'] = {**data['page'], 'title': redact(str(data['page'].get('title') or ''), secrets_map),
                        'url': redact(str(data['page'].get('url') or ''), secrets_map)}
    return ToolOutcome.model_validate(data)


def _tool_result_entry(tool_call_id: str | None, outcome: ToolOutcome) -> dict[str, Any]:
    return {
        'tool_call_id': tool_call_id,
        # `data` remains the compact, provider-compatible model-facing text.
        'data': outcome.model_content(),
        # Preserve the legacy flag for callers that have not migrated to the
        # richer outcome contract yet.
        'success': outcome.status == 'success',
        'outcome': outcome.model_dump(),
    }

class MessagePriority(Enum):
    LOW = 1
    NORMAL = 2
    HIGH = 3
    URGENT = 4

CLI_READ_TOOLS = frozenset({'read', 'glob', 'grep', 'ls', 'list', 'notebookread', 'read_file', 'view',
                            'view_file', 'list_dir', 'list_directory', 'read_many_files', 'search_file_content',
                            'grep_search', 'find_by_name'})
"""Coding agent CLI tools that only read (Claude Code's and other CLIs' names)."""


_READ_TARGET_KEYS = frozenset({
    'file_path', 'filepath', 'notebook_path', 'notebookpath', 'path',
    'absolute_path', 'absolutepath', 'dir_path', 'dirpath', 'directory',
    'directory_path', 'directorypath', 'search_path', 'searchpath',
    'target_file', 'targetfile',
})
_READ_LIST_KEYS = frozenset({'paths', 'locations', 'file_paths', 'filepaths', 'files'})
_CLI_EDIT_TOOLS = frozenset({
    'edit', 'write', 'multiedit', 'notebookedit', 'delete',
    'edit_file', 'write_file', 'write_to_file', 'delete_file',
    'replace_file_content', 'multi_replace_file_content',
})


def _param_ci(params: dict[str, Any], *keys: str) -> Any:
    wanted = {k.lower() for k in keys}
    for key in keys:
        val = params.get(key)
        if val not in (None, '', [], {}):
            return val
    for k, v in params.items():
        if isinstance(k, str) and k.lower() in wanted and v not in (None, '', [], {}):
            return v
    return None


def cli_read_targets(params: dict[str, Any]) -> tuple[list[str], bool]:
    """(every path a CLI read names, whether it named any). ``paths`` and
    ``locations`` are lists; a ``paths`` key that is there but holds nothing
    usable means the CLI named targets that couldn't be made out."""
    params = params if isinstance(params, dict) else {}
    out: list[str] = []
    named = False
    for k, value in params.items():
        if not isinstance(k, str):
            continue
        low = k.lower()
        if low in _READ_TARGET_KEYS:
            if isinstance(value, str) and value.strip():
                text = value.strip()
                if text not in out:
                    out.append(text)
                named = True
        elif low in _READ_LIST_KEYS:
            named = True
            for item in value if isinstance(value, list) else [value]:
                path = _param_ci(item, 'path', 'file_path', 'filepath') if isinstance(item, dict) else item
                if isinstance(path, str) and path.strip():
                    text = path.strip()
                    if text not in out:
                        out.append(text)
    return out, named


def _cli_base(folders: tuple) -> Any:
    """The folder a coding agent CLI starts in: the chat's primary folder
    (providers/harness.py), else the engine's own primary folder (None)."""
    primary = next((f for f in folders if getattr(f, 'primary', False)), folders[0] if folders else None)
    return primary.root if primary is not None else None


def _path_within(path: Any, root: Any) -> bool:
    import os

    try:
        p, r = os.path.normcase(os.path.abspath(path)), os.path.normcase(os.path.abspath(root))
        return os.path.commonpath([p, r]) == r
    except ValueError:
        return False


class AgentManager:
    """Handles the business logic for agents."""

    detector = DestructiveOpDetector()
    approval_gate = ApprovalGate()

    def __init__(self, agent: Agent):
        self.agent = agent

    def add_notification_callback(self, callback: Callable[[Message], None]):
        self.agent.notification_callbacks.append(callback)

    def notify(self, message: Message):
        for callback in self.agent.notification_callbacks:
            callback(message)

    async def receive_message(self, message: Message, session: Optional['Session'] = None): # type: ignore
        self.agent.inbox.append(message)
        self.notify(message)
        await self.process_messages(session)

    async def process_messages(self, session: Optional['Session'] = None): # type: ignore
        # Sort messages by priority (higher priority first)
        self.agent.inbox.sort(key=lambda m: m.priority.value, reverse=True)

        while self.agent.inbox:
            message = self.agent.inbox.pop(0)
            response = await self.process_message(message, session)
            self.agent.response_list.append((message, response))
            message.read = True

    async def process_message(self, message: Message, session: Optional['Session'] = None): # type: ignore
        content = f"{message.sender}: {message.content}"

        new_llm = LLM.load_llm(self.agent.llm.provider)
        if new_llm:
            new_llm.temperature = self.agent.llm.temperature
            self.agent.llm = new_llm

        from cognitrix.sessions.runs import NON_ANSWER_STREAM_TYPES

        result: str = ''

        async def generate_response(data: dict[str, Any]):
            nonlocal result
            # Only the reply's text: skip thinking, status, tool and other
            # non-answer session events.
            if isinstance(data, dict) and data.get('type') in NON_ANSWER_STREAM_TYPES:
                return
            content = data.get('content') if isinstance(data, dict) else None
            if isinstance(content, str):
                result += content

        if session:
            await session(message.content, self.agent, 'task', True, generate_response, {'type': 'start_task', 'action': 'process_message'})
        else:
            async for response in self.agent.generate(content):
                result += response.result # type: ignore

        status_print(f"\n{self.agent.name} responded: {result}")
        response = LLMResponse()
        response.add_chunk(result)

        return response

    @property
    def available_tools(self) -> list[str]:
        return [tool.name for tool in self.agent.tools]

    def formatted_system_prompt(self):
        tools_str = self._format_tools_string()
        subagents_str = self._format_subagents_string()
        llms_str = self._format_llms_string()
        skills_str = self._format_skills_string()

        from cognitrix.common.clock import date_line

        prompt = self.agent.system_prompt
        prompt = prompt.replace("{name}", self.agent.name)

        if not self.agent.llm.supports_tool_use:
            prompt = prompt.replace("{tools}", tools_str)

        prompt = prompt.replace("{subagents}", subagents_str)
        prompt = prompt.replace("{llms}", llms_str)

        if skills_str:
            prompt += "\n\n" + skills_str

        # Today's date goes last: it changes daily, and everything before it
        # stays the same from day to day, so the provider's prompt cache (a
        # prefix) survives midnight. Per-turn notes (memories) follow it.
        prompt += "\n\n" + date_line()

        return prompt

    def _format_tools_string(self) -> str:
        return "You have access to the following Tools:\n" + "\n".join([f"{tool.name}: {tool.description}" for tool in visible_tools(self.agent, self.agent.tools)])

    def _format_subagents_string(self) -> str:
        if not len(self.agent.sub_agents):
            return ''
        subagents_str = "Available Subagents:\n"
        subagents_str += "\n".join([f"-- {agent.name}" for agent in self.agent.sub_agents])
        subagents_str += "\nYou should always use a subagent for a task if there is one specifically created for that task."
        subagents_str += "\nWhen creating a sub agent, it's description should be a comprehensive prompt of the agent's behavior, capabilities and example tasks."
        return subagents_str

    def _format_llms_string(self) -> str:
        return (
            "Provider is configured via env (AI_PROVIDER, PROVIDER_BASE_URL, PROVIDER_API_KEY, PROVIDER_MODEL) "
            "or CLI (--provider, --api-base, --api-key, --model). Choose provider for each subagent."
        )

    def _format_skills_string(self) -> str:
        """Build skill awareness section for system prompt."""
        try:
            # Listing skills to an agent that can't load them only invites
            # failed tool calls (the starter specialists have short tool lists).
            tool_names = {str(getattr(t, 'name', '')).lower() for t in (getattr(self.agent, 'tools', None) or [])}
            if tool_names and 'load skill' not in tool_names:
                return ''
            import asyncio

            from cognitrix.skills.manager import get_skill_manager
            manager = get_skill_manager()

            # Use cached data if available (pre-warmed at startup). Inside a
            # running event loop the shared skills can't be read from here, so
            # the person's own skills are still listed and the shared ones
            # appear once the cache is warm.
            if not manager._cache:
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    asyncio.run(manager.discover_all())

            summaries = manager.get_skill_summaries()
            try:
                from cognitrix.skills.personal import personal_skills_ctx

                own = personal_skills_ctx.get()
            except Exception:
                own = ()
            if not summaries and not own:
                return ''
            lines = ["Available Skills — invoke by calling the load_skill tool with the skill name "
                     "(e.g. load_skill(skill_name='<name>')) when a request matches one:"]
            own_names = {s['name'] for s in own}
            for s in own:
                lines.append(f"  - /{s['name']}: {s['description'][:100]} [the person's own]")
            for s in summaries:
                if s['name'] in own_names:
                    continue
                hint = f" {s['argument_hint']}" if s.get('argument_hint') else ""
                invocable = "" if s.get('user_invocable') == 'True' else " [auto-only]"
                lines.append(f"  - /{s['name']}{hint}: {s['description'][:100]}{invocable}")
            return '\n'.join(lines)
        except Exception:
            logger.exception("Failed to build skills section for system prompt")
            return ''

    def process_prompt(self, query: str | dict, role: str = 'User') -> dict:
        processed_query = self._process_query(query)
        prompt: dict[str, Any] = {'role': role, 'type': 'text'}

        if isinstance(processed_query, dict):
            if processed_query.get('type') == 'tool_calls_result':
                results = processed_query.get('result', [])
                if isinstance(results, list):
                    # Build tool result messages with role: tool
                    tool_messages = []
                    for r in results:
                        if isinstance(r, dict):
                            tool_call_id = r.get('tool_call_id')
                            content = str(r.get('data', ''))
                            outcome = r.get('outcome')
                        else:
                            tool_call_id = None
                            content = str(r)
                            outcome = None
                        truncated = _truncate_tool_result(content)
                        message = {
                            'role': 'tool',
                            'tool_call_id': tool_call_id,
                            'content': truncated,
                        }
                        # Extra structured data is ignored by provider formatters
                        # but keeps session reloads/UI transports artifact-aware.
                        if outcome:
                            if isinstance(outcome, dict) and isinstance(outcome.get('text'), str):
                                text = outcome['text']
                                if text == content:
                                    if truncated != text:
                                        outcome = {**outcome, 'text': truncated}
                                else:
                                    capped_text = _truncate_tool_result(text)
                                    if capped_text != text:
                                        outcome = {**outcome, 'text': capped_text}
                            message['outcome'] = outcome
                        tool_messages.append(message)
                    # Return list of tool messages instead of single prompt
                    return tool_messages
                else:
                    return [{
                        'role': 'tool',
                        'tool_call_id': None,
                        'content': _truncate_tool_result(str(results))
                    }]
            elif 'result' in processed_query.keys():
                result = processed_query['result']
                if isinstance(result, list):
                    if len(result) >= 2 and result[0] == 'image':
                        prompt['type'] = 'image'
                        prompt['content'] = result[1]
                    elif len(result) >= 3 and result[0] == 'agent':
                        new_agent: Agent = result[1]
                        new_agent.parent_id = self.agent.id
                        self.add_sub_agent(new_agent) # type: ignore

                        prompt['content'] = result[2]
                    elif len(result) >= 3:
                        prompt['content'] = result[2]
                    else:
                        prompt['content'] = '\n\n'.join(str(r) for r in result) if result else ''
                else:
                    prompt['content'] = result
            else:
                prompt['content'] = query if isinstance(query, str) else json.dumps(processed_query)
        else:
            prompt['content'] = processed_query

        return prompt

    def _process_query(self, query: str | dict) -> str | dict:
        if not isinstance(query, str):
            return query
        # Only a message that is itself a structured result is unpacked. Text
        # that merely contains JSON (a pasted payload, a task retry prompt with
        # reviewer feedback) must reach the model unchanged; unpacking it used
        # to drop the whole message and send an empty user turn.
        stripped = query.strip()
        if not (stripped.startswith('{') and stripped.endswith('}')):
            return query
        parsed = extract_json(stripped)
        if isinstance(parsed, dict) and (
            'result' in parsed or parsed.get('type') == 'tool_calls_result'
        ):
            return parsed
        return query

    def add_sub_agent(self, agent: Agent):
        self.agent.sub_agents.append(agent)

    def get_sub_agent_by_name(self, name: str) -> Agent | None:
        return next((agent for agent in self.agent.sub_agents if agent.name.lower() == name.lower()), None)

    def get_tool_by_name(self, name: str) -> Tool | None:
        normalized = name.casefold().replace('_', ' ')
        return next((tool for tool in self.agent.tools
                     if tool.name.casefold().replace('_', ' ') == normalized), None)

    async def approve_cli_action(
        self,
        label: str,
        tool_name: str,
        params: dict[str, Any],
        interface: str = 'cli',
        folders: tuple = (),
        on_grant: Any = None,
        turn_reads: list | None = None,
        base: Any = None,
    ) -> tuple[bool, str]:
        """Ask about something a coding agent CLI wants to do with its own tools.

        Reading outside the chat's folders gets a folder access card: allow
        it once (for the rest of this turn, kept in ``turn_reads``) or add the
        folder to the chat (``on_grant(folder)``). ``base`` is the
        folder the CLI was started in, where relative paths start.

        The CLI (providers/harness.py, 'ask' mode) only sends what its own
        rules don't already allow. File changes inside a writable working
        folder run; commands always go to a person, like Cognitrix's own full
        shell; anything else the CLI asks about is asked as medium risk.
        """
        import os
        from pathlib import Path

        from cognitrix.common.folders import folder_for, is_blocked, lexical_path
        from cognitrix.common.shell import mentions_secret

        params = params if isinstance(params, dict) else {}
        name = str(tool_name or '').strip()
        kind = name.casefold()
        command = _param_ci(params, 'command', 'cmd', 'command_line', 'commandline')
        target = _param_ci(params, 'file_path', 'filepath', 'notebook_path', 'notebookpath',
                           'path', 'absolute_path', 'absolutepath', 'target_file', 'targetfile')
        person_only = False
        if isinstance(command, str) and command.strip():
            person_only = True
            risk = RiskAssessment(
                RiskLevel.HIGH if mentions_secret(command) else RiskLevel.MEDIUM, ['shell'],
                f'{label} wants to run this command with its own shell',
            )
            shown = {'command': command}
        elif kind in CLI_READ_TOOLS:
            return await self._approve_cli_read(label, name, params, interface, folders,
                                                on_grant, turn_reads, base)
        elif kind in _CLI_EDIT_TOOLS and isinstance(target, str):
            # Like folders.resolve_path: the path as written and the place it
            # really leads (through any links) must both be writable folders.
            inside, read_only = False, False
            try:
                lexical = lexical_path(target, base if base is not None else _cli_base(folders))
                resolved = Path(os.path.realpath(os.fspath(lexical)))
                folder = folder_for(lexical, folders or None)
                real_folder = folder_for(resolved, folders or None)
                if folder is not None and real_folder is not None:
                    read_only = not (folder.writable and real_folder.writable)
                    protected = is_blocked(resolved) and not is_blocked(real_folder.root)
                    inside = not read_only and not protected
            except Exception:  # noqa: BLE001 - an odd path is asked about
                inside = False
            if inside:
                return True, ''
            if read_only:
                # A turn that may only look (a limited caller's): refused, with no card to ask.
                return False, ("This turn may only look at that folder, so it can't be changed. "
                               "Don't try again another way; say so if the change is needed.")
            where = 'outside the working folders'
            risk = RiskAssessment(RiskLevel.MEDIUM, ['file_write'], f'{label} wants to change a file {where}')
            shown = {'file_path': target}
        else:
            risk = RiskAssessment(RiskLevel.MEDIUM, ['coding_agent'], f"{label} wants to use its '{name}' tool")
            shown = {k: v for k, v in params.items() if isinstance(v, (str, int, float, bool))}

        from cognitrix.safety import action_reviewer

        reviewer_token = action_reviewer.agent_settings.set(dict(getattr(self.agent, 'reviewer', None) or {}))
        try:
            approval = await self.approval_gate.check_approval(
                tool_call=ToolCall(tool_name=f'{label}: {name}', params=shown),
                risk=risk,
                interface=interface,
                scope=str(self.agent.id),
                person_only=person_only,
            )
        finally:
            action_reviewer.agent_settings.reset(reviewer_token)
        if approval.approved:
            return True, ''
        if approval.error == 'approval_required':
            return False, 'This needs a person to approve it, and nobody is here to ask. Do not try it again.'
        return False, "The person said no. Don't try it again another way."

    async def _approve_cli_read(self, label: str, name: str, params: dict[str, Any], interface: str,
                                folders: tuple, on_grant: Any, turn_reads: list | None,
                                base: Any = None) -> tuple[bool, str]:
        """A coding agent CLI wants to read: fine inside the chat's folders,
        otherwise the person gets a folder access card for each folder outside
        them. Every target the CLI named is checked; with none named the read
        is of the folder the CLI runs in, and a request that names targets
        nobody can make out (``paths`` empty) is refused, never granted."""
        import os
        from pathlib import Path

        from cognitrix.common.folders import folder_for, is_blocked, lexical_path

        targets, known = cli_read_targets(params)
        if not known:
            targets = ['.']  # Glob / Grep / LS with no path: where the CLI runs
        if not targets:
            return False, "It isn't clear which files this read is for, so it can't be allowed. Name the path."
        start = base if base is not None else _cli_base(folders)
        outside: list[Any] = []
        for target in targets:
            try:
                lexical = lexical_path(target, start)
                resolved = Path(os.path.realpath(os.fspath(lexical)))
            except Exception:  # noqa: BLE001 - an odd path is refused
                return False, f"'{target}' isn't a path that can be read here."
            if is_blocked(resolved):
                return False, f"'{target}' is a protected location and can't be read. Don't try again another way."
            if all(folder_for(p, folders or None) is not None
                   or any(_path_within(p, Path(d)) for d in (turn_reads or ())) for p in (lexical, resolved)):
                continue
            # The folder to ask for: the path itself when it is a folder, else the one it is in.
            place = resolved if resolved.is_dir() else resolved.parent
            if not any(_path_within(place, p) for p in outside):
                outside.append(place)
        if not outside:
            return True, ''
        if not getattr(self.agent, 'can_request_folders', True):
            return False, ("This agent isn't allowed to ask for folders outside this chat, so it can't read "
                           f"{', '.join(str(p) for p in outside)}. Say so if you need it.")
        for place in outside:
            allowed, why = await self._ask_cli_folder(label, name, place, interface, on_grant, turn_reads)
            if not allowed:
                return False, why
        return True, ''

    async def _ask_cli_folder(self, label: str, name: str, place: Any, interface: str, on_grant: Any,
                              turn_reads: list | None) -> tuple[bool, str]:
        """The folder card for one folder outside the chat."""
        from cognitrix.common.folders import READ, FolderError, validate_folder

        try:
            folder = validate_folder(str(place), READ)
        except FolderError as exc:
            return False, f"{exc}. Don't try again another way; say so if you need it."

        from cognitrix.tools.access import Target, card_for

        who = str(getattr(self.agent, 'name', '') or 'The agent')
        card = card_for(Target(kind='folder', name=folder.path, label=folder.path,
                               description=f"Allow once lets {who} read the files in this folder with {label}'s "
                                           'own tools for this turn. Adding it to the chat makes it one of the '
                                           "chat's folders: files in it can then be read and changed."),
                        f'{label} wants to look in it with its {name} tool.', can_add=on_grant is not None)
        card['agent'] = who
        risk = RiskAssessment(RiskLevel.MEDIUM, ['access_request', 'file_read'],
                              f'{label} wants to read a folder outside this chat: {folder.path}')
        approval = await self.approval_gate.check_approval(
            tool_call=ToolCall(tool_name=f'{label}: {name}', params={'path': folder.path}, access=card),
            risk=risk, interface=interface, scope=str(self.agent.id),
        )
        if not approval.approved:
            if approval.error == 'approval_required':
                return False, ('Reading that folder needs a person to allow it, and nobody is here to ask. '
                               'Do not try it again.')
            return False, "The person didn't allow reading that folder. Don't try again another way."
        # Saved on the chat only when the person picked "Add to this chat".
        if approval.grant == 'chat' and on_grant is not None and not (approval.auto or approval.standing):
            on_grant(folder)
        elif turn_reads is not None:
            turn_reads.append(folder.path)
        return True, ''

    async def call_tools(
        self,
        tool_calls: dict[str, Any] | list[dict[str, Any]],
        interface: str = 'cli',
    ) -> dict[str, Any] | str:
        """Execute tool calls with safety checks and retry logic."""
        agent_tool_calls = tool_calls if isinstance(tool_calls, list) else [tool_calls]
        results_by_index: dict[int, dict[str, Any]] = {}
        jobs: list[tuple[int, Tool, dict[str, Any], int, bool, bool]] = []
        worker_tasks: list[asyncio.Task] = []
        # Per call: (tool name, arguments as the model gave them, risk, approved
        # by a person) for the audit log.
        audit_info: dict[int, tuple[str, dict[str, Any], str, bool]] = {}

        def completed_result() -> dict[str, Any]:
            return {
                'type': 'tool_calls_result',
                'result': [results_by_index[i] for i in sorted(results_by_index)],
            }

        async def cancel_workers() -> None:
            for task in worker_tasks:
                if not task.done():
                    task.cancel()
            if worker_tasks:
                await asyncio.gather(*worker_tasks, return_exceptions=True)

        try:
            if not tool_calls:
                return ''

            resilient_manager = ResilientToolManager(llm=self.agent.llm)

            # Results keyed by original position so every call gets exactly one
            # answer (required by the tool-call protocol) and a missing tool or a
            # denied approval does NOT abort the other calls in the batch.
            for i, t in enumerate(agent_tool_calls):
                tc_id = t.get('tool_call_id')
                name = t.get('name')
                args = t.get('arguments', {}) or {}

                if not name:
                    results_by_index[i] = _tool_result_entry(
                        tc_id, ToolOutcome.failure('malformed_tool_call', 'Error: malformed tool call (no name)')
                    )
                    continue

                if t.get('arguments_error'):
                    results_by_index[i] = _tool_result_entry(
                        tc_id, ToolOutcome.failure('malformed_arguments', str(t['arguments_error']))
                    )
                    continue

                # A tool being registered makes it discoverable to the app, not
                # automatically available to every agent.  Resolve exclusively
                # from the agent's assigned allowlist before doing any safety
                # checks or execution.
                assigned_tool = self.get_tool_by_name(name)
                if not assigned_tool:
                    hint = (" If you need it, ask the person for it with Request Access."
                            if self.get_tool_by_name('Request Access') else '')
                    results_by_index[i] = _tool_result_entry(
                        tc_id,
                        ToolOutcome.failure(
                            'tool_not_assigned', f"Error: Tool '{name}' is not assigned to this agent.{hint}",
                            denied=True,
                        ),
                    )
                    continue

                tool = assigned_tool if isinstance(assigned_tool, MCPTool) else (
                    ToolManager.get_by_name(name) or assigned_tool
                )

                if assigned_tool.supported_interfaces and interface not in assigned_tool.supported_interfaces:
                    results_by_index[i] = _tool_result_entry(
                        tc_id,
                        ToolOutcome.failure(
                            'unsupported_interface',
                            f"Tool '{tool.name}' is not available from the {interface} interface",
                            denied=True,
                        ),
                    )
                    continue

                # Noted before it runs, so a Memory save in the same batch
                # as a web read is held for approval too (memory/guard.py).
                from cognitrix.memory import guard as memory_guard
                memory_guard.note_tool(tool)

                # Safety check
                # Work on a copy: `args` is the dict stored in the assistant
                # message, and runtime-only values (like the agent object)
                # must never end up in history, where they break JSON
                # serialisation on the next model call.
                internal_params = set(getattr(tool, 'internal_params', None) or [])
                args = {k: v for k, v in dict(args).items() if k not in internal_params}
                tool_call = ToolCall(tool_name=assigned_tool.name, params=args)
                # Set only when a person approved this exact call (not auto
                # approval); Bash needs it before using the full shell.
                person_approved = False
                # Request Access: what the person allowed ('chat' / 'agent').
                access_grant = None
                # The signed-in device whose card a person answered on ('' otherwise).
                approval_sid = ''
                if _normal_tool_key(assigned_tool.name) == 'request_access':
                    from cognitrix.tools import access as access_mod

                    checked = await access_mod.precheck(self.agent, args)
                    if checked.answer is not None:
                        # Nothing to ask (already has it, unknown, ruled out).
                        results_by_index[i] = _tool_result_entry(tc_id, checked.answer)
                        continue
                    tool_call.access = checked.card
                if _normal_tool_key(assigned_tool.name) == 'ask_to_take_over':
                    # A take over just to type a sign-in goes back to the
                    # agent once, with how to use saved sign-ins instead.
                    from cognitrix.safety.approval_gate import web_turn_ctx
                    from cognitrix.tools.computer import takeover_precheck
                    from cognitrix.tools.utils import current_execution_context

                    chat_id = ((web_turn_ctx.get(None) or {}).get('session_id')
                               or current_execution_context().session_id)
                    sent_back = takeover_precheck(args, chat_id)
                    if sent_back is not None:
                        results_by_index[i] = _tool_result_entry(
                            tc_id, ToolOutcome.failure('use_saved_sign_in', sent_back))
                        continue
                risk = self.detector.analyze(assigned_tool.name, args)
                mcp_risk = await self._mcp_write_risk(assigned_tool, args)
                if mcp_risk is not None and _RISK_ORDER[mcp_risk.risk_level] > _RISK_ORDER[risk.risk_level]:
                    risk = mcp_risk

                # Per-agent and per-tool permission levels, on top of the
                # default risk policy (see cognitrix/safety/permissions.py).
                decision = decide_tool_call(
                    self.agent, assigned_tool, args, risk, runtime_tool=tool, interface=interface)
                # Run Mcp Tool runs some other tool: that tool's own setting
                # (agent page, Connections) wins over the default policy.
                target_level, target_name = await self._mcp_target_level(assigned_tool, args)
                if target_level != 'auto' and decision.action != 'block':
                    decision = apply_target_level(
                        decision, target_level, target_name, risk, interface=interface)
                # A standing assistant's check-in may look but not change.
                mcp_reads = None
                if read_only_run.get() and getattr(assigned_tool, 'category', None) in ('mcp', 'mcp_dynamic'):
                    mcp_reads = await self._mcp_only_reads(assigned_tool, args)
                decision = read_only_block(
                    decision, assigned_tool, args, runtime_tool=tool, mcp_reads=mcp_reads)
                if decision.action == 'block':
                    audit.record_tool(self.agent, assigned_tool.name, args, 'blocked',
                                      risk=risk.risk_level.value, note=str(decision.reason or ''))
                    if decision.handoff:
                        await self._hand_off(assigned_tool, args, interface)
                    results_by_index[i] = _tool_result_entry(
                        tc_id,
                        ToolOutcome.failure(
                            'permission_denied',
                            f"{OPERATION_BLOCKED_PREFIX}: {decision.reason}. Don't try it again.",
                            denied=True,
                        ),
                    )
                    continue

                # Background computer use: the person's standing answer for
                # the app the action is in ("always allow Notepad", "never
                # in Outlook"). "Never" wins over every other setting.
                app = computer_apps.app_of_call(assigned_tool.name, args)
                if app:
                    app_level = await computer_apps.level(_approval_owner(interface), app)
                    if app_level == 'deny':
                        audit.record_tool(self.agent, assigned_tool.name, args, 'blocked',
                                          risk=risk.risk_level.value,
                                          note=f'{computer_apps.app_label(app)} is set to never')
                        results_by_index[i] = _tool_result_entry(
                            tc_id,
                            ToolOutcome.failure(
                                'permission_denied',
                                f"{OPERATION_BLOCKED_PREFIX}: the person set {computer_apps.app_label(app)} "
                                "to never be used by agents. Don't try it again.",
                                denied=True,
                            ),
                        )
                        continue
                    if decision.action == 'ask' and decision.source == 'policy':
                        if app_level == 'allow':
                            decision = ToolDecision(
                                'run', risk, 'app',
                                f"{computer_apps.app_label(app)} is always allowed for background actions")
                        else:
                            tool_call.app = app
                if 'own_app' in (decision.risk.categories or []):
                    # Cognitrix's own window: never while a card only the
                    # person may answer is open, and each action is theirs
                    # to approve unless they always allow Cognitrix.
                    remember_loop(asyncio.get_running_loop())
                    busy = own_app_busy()
                    if busy is None:
                        from cognitrix.tasks.approvals import any_waiting

                        busy = OWN_APP_BUSY if await any_waiting() else None
                    if busy:
                        audit.record_tool(self.agent, assigned_tool.name, args, 'blocked',
                                          risk=risk.risk_level.value, note='a card is waiting for the person')
                        results_by_index[i] = _tool_result_entry(
                            tc_id, ToolOutcome.failure('computer_use', f"Can't control Cognitrix right now: {busy}."))
                        continue
                    if decision.action == 'run' and decision.source != 'app':
                        decision = ToolDecision('ask', decision.risk, decision.source, decision.reason)
                        if app:
                            tool_call.app = app

                # A full-shell Bash command runs only when a person approved
                # it (now, or for this session, or by their own "Auto-approve
                # everything" setting), so it always goes to the gate.
                full_shell = needs_person((assigned_tool, tool), args)
                if full_shell and decision.action == 'run':
                    decision = ToolDecision('ask', risk, decision.source, decision.reason)
                # So does anything that takes over the person's screen, and a
                # request for the person to take over the agent's computer
                # (they press Take over or Skip; "always allow" can't do it).
                # Request Access too: only a person gives an agent more access.
                # And a step in the person's browser that sends, pays or deletes.
                if decision.action == 'run' and {'screen_takeover', 'person_takeover', 'access_request',
                                                 'browser_commit', 'browser_script', 'screen_record'} & set(
                        decision.risk.categories or []):
                    decision = ToolDecision('ask', decision.risk, decision.source, decision.reason)
                # A check-in acting on its own never messages someone the
                # person hasn't written to: that waits for them.
                from cognitrix.assistant import contacts as _contacts

                message_names = (str(assigned_tool.name), str(target_name or ''))
                new_people = await _contacts.new_people(
                    str(getattr(self.agent, 'owner_id', '') or ''), message_names, args, decision.risk)
                if new_people:
                    risk = _contacts.asking(decision.risk, new_people)
                    decision = ToolDecision('ask', risk, decision.source, decision.reason)

                if decision.action == 'ask':
                    risk = decision.risk
                    status_print(f"\n⚠️  Risk detected: {risk.risk_level.value}")
                    status_print(f"   Details: {risk.details}")

                    from cognitrix.safety import action_reviewer

                    reviewer_token = action_reviewer.agent_settings.set(
                        dict(getattr(self.agent, 'reviewer', None) or {}))
                    try:
                        approval = await self.approval_gate.check_approval(
                            tool_call=tool_call,
                            risk=risk,
                            interface=interface,
                            scope=str(self.agent.id),
                            person_only=full_shell or _normal_tool_key(assigned_tool.name) == 'upload_file',
                        )
                    finally:
                        action_reviewer.agent_settings.reset(reviewer_token)

                    if not approval.approved:
                        denial_code = (
                            'approval_required'
                            if approval.error == 'approval_required'
                            else 'approval_denied'
                        )
                        reason = (
                            f"{tool.name} was {approval.error}"
                            if getattr(approval, 'reviewed', False) and approval.error
                            else f"user denied approval for {tool.name}"
                        )
                        if 'person_takeover' in (risk.categories or []) and denial_code == 'approval_denied':
                            reason = ("the person skipped taking over your computer"
                                      + (f" ({approval.error})" if approval.error else '')
                                      + ". Don't ask again; tell them in the chat what you still need")
                        audit.record_tool(
                            self.agent, assigned_tool.name, args, 'denied', risk=risk.risk_level.value,
                            note=('refused by the action reviewer' if getattr(approval, 'reviewed', False)
                                  else 'needed approval; nobody was asked' if denial_code == 'approval_required'
                                  else 'refused by a person'))
                        results_by_index[i] = _tool_result_entry(
                            tc_id,
                            ToolOutcome.failure(
                                denial_code,
                                f"{OPERATION_BLOCKED_PREFIX}: {reason}",
                                denied=True,
                            ),
                        )
                        continue

                    if approval.cached:
                        status_print("   (Using cached approval)")
                    # A remembered approval was for the same text, which can mean
                    # something else after a `cd`, so the full shell needs a fresh one.
                    # For the full shell the gate only uses a session approval
                    # a person gave for this exact command (never auto or the
                    # permanent cache), so that counts as the person's answer.
                    person_approved = not getattr(approval, "auto", False) and (
                        full_shell or not getattr(approval, "cached", False)
                    )
                    access_grant = getattr(approval, 'grant', None)
                    if person_approved and not getattr(approval, 'standing', False):
                        approval_sid = str(getattr(approval, 'sid', '') or '')
                    if 'browser_commit' in (risk.categories or []):
                        # The yes goes with this call, for the step it was asked about.
                        from cognitrix.browser import act as _browser_act
                        if not _browser_act.approve_step(tool.name, args) and _normal_tool_key(tool.name) == 'upload_file':
                            if _browser_act.in_browser_turn(tool.name, args):
                                from cognitrix.tools.utils import current_execution_context
                                device_id = _browser_act.browser_now(current_execution_context()) or _browser_act.routed_browser(tool.name, args)
                                if device_id:
                                    sid = str(_browser_act.turn_key())
                                    ckey = _browser_act._call_key(tool.name, args)
                                    _browser_act._approved[(sid, ckey)] = (risk.details[:600] or 'Upload File', str(device_id))
                    if 'browser_script' in (risk.categories or []):
                        # The yes is for this page script, this once.
                        from cognitrix.browser import act as _browser_act
                        _browser_act.approve_script(tool.name, args)

                # Who a message went to while the person was there (their own
                # chat, or a card they answered): a check-in may write to them.
                try:
                    from cognitrix.assistant import contacts as _contacts
                    from cognitrix.safety.permissions import acting_checkin, is_unattended

                    attended = not is_unattended(interface) and not acting_checkin.get()
                    if (attended or person_approved) and _contacts.is_message(
                            (str(assigned_tool.name), str(target_name or '')), risk):
                        await _contacts.remember(str(getattr(self.agent, 'owner_id', '') or ''),
                                                 _contacts.recipients(args))
                except Exception:
                    logger.debug('Could not record message recipients', exc_info=True)

                status_print(f"\nRunning tool '{tool.name.title()}' with parameters: {args}")

                audit_info[i] = (assigned_tool.name, dict(args), risk.risk_level.value, person_approved)

                # Runtime-filled parameters. Delegation inherits the caller's
                # interface so a sub-agent's risky tools are gated by the same
                # channel (never a model-supplied value).
                if 'parent' in internal_params:
                    args['parent'] = self.agent
                if 'interface' in internal_params:
                    args['interface'] = interface
                if 'approved' in internal_params:
                    args['approved'] = person_approved
                if 'access_grant' in internal_params:
                    args['access_grant'] = access_grant
                if 'approval_sid' in internal_params:
                    args['approval_sid'] = approval_sid

                jobs.append(
                    (
                        i,
                        tool,
                        args,
                        assigned_tool.max_attempts,
                        assigned_tool.retryable,
                        tool.occupies_execution_slot,
                    )
                )

            # A fixed worker pool avoids creating one asyncio.Task per model-
            # supplied ordinary call. Interactive wait tools are deliberately
            # detached so parked questions consume neither a worker nor one of
            # the process-wide execution slots.
            slot_jobs = [job for job in jobs if job[5]]
            detached_jobs = [job for job in jobs if not job[5]]
            next_job = 0
            from cognitrix.tools.utils import current_execution_context
            _ctx = current_execution_context()
            execution_slots = _tool_execution_limiter(
                f'{self.agent.id}:{getattr(_ctx, "session_id", None) or ""}'
            )
            time_limit = tool_timeout_seconds()

            # One lock per MCP server used by 2+ calls in this batch: they run
            # in the order given (asyncio.Lock wakes waiters first-in first-out).
            server_counts: dict[str, int] = {}
            for job in slot_jobs:
                key = getattr(job[1], '_mcp_server', None)
                if key:
                    server_counts[key] = server_counts.get(key, 0) + 1
            server_locks = {k: asyncio.Lock() for k, n in server_counts.items() if n > 1}

            async def run_job(
                job: tuple[int, Tool, dict[str, Any], int, bool, bool],
                *, constrained: bool,
            ) -> None:
                i, tool, params, max_retries, attempt_recovery, _ = job
                tc_id = agent_tool_calls[i].get('tool_call_id')
                path_lock = _path_lock_for(params)
                server_lock = server_locks.get(getattr(tool, '_mcp_server', None))
                lock_held = False
                server_held = False
                # Another agent of a swarm or team may be changing this file:
                # wait for it before taking the path lock, or the holder could
                # not finish with the file (common/file_turns.py).
                from cognitrix.common import file_turns
                busy = await file_turns.before_change(tool.name, params)
                if busy:
                    results_by_index[i] = _tool_result_entry(
                        tc_id, ToolOutcome.failure('file_busy', f'Error: {busy}', retryable=False))
                    return
                from cognitrix.tools import misc as _misc
                image_source_token = _misc.set_image_source(i)
                try:
                    if server_lock is not None:
                        await server_lock.acquire()
                        server_held = True
                    if path_lock is not None:
                        await path_lock.acquire()
                        lock_held = True
                    if constrained:
                        async with execution_slots or contextlib.nullcontext():
                            # A worker thread can't be stopped: cancelling only
                            # its awaiter would free the slot and path lock while
                            # it still runs, so sync tools keep their own limits.
                            limit = (None if getattr(tool, 'runs_in_thread', False)
                                     else await _limit_for(tool, params, self.agent, time_limit))
                            try:
                                async with asyncio.timeout(limit):
                                    result = await resilient_manager.run_tool(
                                        tool=tool,
                                        params=params,
                                        max_retries=max_retries,
                                        attempt_recovery=attempt_recovery,
                                    )
                            except TimeoutError:
                                logger.warning("Tool %s ran past %ss and was stopped", tool.name, limit)
                                minutes = round((limit or 0) / 60, 1)
                                result = ToolResult(
                                    success=False,
                                    error=(
                                        f"{tool.name} was still running after {minutes:g} minutes and was "
                                        "stopped. It may have hung (a site or program that never "
                                        "answered). Try a smaller step, or another way"
                                    ),
                                )
                    else:
                        result = await resilient_manager.run_tool(
                            tool=tool,
                            params=params,
                            max_retries=max_retries,
                            attempt_recovery=attempt_recovery,
                        )
                    if result.success:
                        outcome = _tool_outcome(result.data)
                    else:
                        outcome = ToolOutcome.failure(
                            'tool_execution_error',
                            f"Error: {result.error} (attempted {result.attempts} times)",
                            retryable=False,
                        )
                except asyncio.CancelledError:
                    raise
                except ExecutionControlError:
                    raise
                except Exception as exc:
                    outcome = ToolOutcome.failure(
                        'tool_execution_error',
                        f"Error: {exc}",
                        retryable=False,
                    )
                finally:
                    _misc.reset_image_source(image_source_token)
                    if lock_held:
                        path_lock.release()
                    if server_held:
                        server_lock.release()
                if outcome.error is None:
                    outcome = await _watch_opened_pull_requests(tool, params, outcome)
                results_by_index[i] = _tool_result_entry(tc_id, await _hide_saved_secrets(outcome))
                if i in audit_info:
                    name_, args_, risk_, approved_ = audit_info[i]
                    audit.record_tool(
                        self.agent, name_, args_, 'failed' if outcome.error is not None else 'ok', risk=risk_,
                        note='approved by a person' if approved_ else '')

            async def worker() -> None:
                nonlocal next_job
                while next_job < len(slot_jobs):
                    job_index = next_job
                    next_job += 1
                    await run_job(slot_jobs[job_index], constrained=True)

            worker_count = (
                min(MAX_CONCURRENT_TOOL_CALLS, len(slot_jobs))
                if MAX_CONCURRENT_TOOL_CALLS > 0 else len(slot_jobs)
            )
            coords_token = None
            # Desktop actions (click, type, screenshot) must run one at a time
            # and in the order the model gave them: "click the field, then
            # type" breaks when run in parallel, and Xlib connections aren't
            # thread-safe.
            if any(
                str(job[1].name).strip().lower().replace(' ', '_') in _DESKTOP_TOOL_NAMES
                for job in slot_jobs
            ):
                worker_count = min(worker_count, 1)
                from cognitrix.tools import misc as _misc
                # Set before the worker tasks start so they inherit it.
                coords_token = _misc.coords_normalized.set(_coords_normalized_for(self.agent.llm))
            worker_tasks = [
                asyncio.create_task(worker()) for _ in range(worker_count)
            ]
            worker_tasks.extend(
                asyncio.create_task(run_job(job, constrained=False))
                for job in detached_jobs
            )
            try:
                if worker_tasks:
                    await asyncio.gather(*worker_tasks)
            finally:
                if coords_token is not None:
                    _misc.coords_normalized.reset(coords_token)

            results = [results_by_index[i] for i in range(len(agent_tool_calls))]
            return {
                'type': 'tool_calls_result',
                'result': results
            }

        except asyncio.CancelledError as exc:
            await cancel_workers()
            unresolved = [
                call for i, call in enumerate(agent_tool_calls)
                if i not in results_by_index
            ]
            raise ToolBatchCancelled(
                completed_result(), unresolved, dict(results_by_index)
            ) from exc
        except ExecutionControlError:
            await cancel_workers()
            raise
        except Exception as e:
            logger.exception("Tool execution error")
            # Preserve the assistant/tool protocol even for an unexpected
            # preprocessing/worker failure: every unresolved call gets an
            # explicit error result in its original position.
            for i, call in enumerate(agent_tool_calls):
                if i not in results_by_index:
                    results_by_index[i] = _tool_result_entry(
                        call.get('tool_call_id'),
                        ToolOutcome.failure(
                            'tool_execution_error', f"Error: {e}", retryable=False
                        ),
                    )
            return completed_result()

    async def _mcp_write_risk(self, tool: Any, args: dict) -> Any:
        """Risk for an MCP action that should ask first, else None.

        Read-only tools, and ones whose name or server annotations show an
        undoable change, run without asking. Deletes, outward sends, and
        tools we can't classify ask (see ``mcp_tool_risk``).
        """
        category = getattr(tool, 'category', None)
        if category == 'mcp_dynamic':
            # The wrapper was classified when it was built.
            if getattr(tool, 'approval_mode', None) != 'always':
                return None
            return RiskAssessment(
                risk_level=RiskLevel.MEDIUM,
                categories=['mcp_write'],
                details=f"'{tool.name}' may delete data or send something outside the app",
            )
        name = str(getattr(tool, 'name', '') or '').strip().lower().replace(' ', '_')
        if category != 'mcp' or name != 'run_mcp_tool':
            return None
        server = str(args.get('server') or '')
        tool_name = str(args.get('tool_name') or '')
        annotations = None
        try:
            from cognitrix.mcp import apps
            from cognitrix.mcp.client import get_dynamic_client
            from cognitrix.mcp.registry import agent_servers, matches

            config = next((c for c in await agent_servers(self.agent) if matches(c, server)), None)
            if config is None:
                return None  # the tool itself refuses servers the agent can't use
            client = await get_dynamic_client()
            annotations = await apps.annotations(client, config, tool_name)
        except Exception:
            logger.exception("Could not check MCP tool annotations")
        risk = mcp_tool_risk(tool_name, annotations)
        if risk.risk_level == RiskLevel.LOW:
            return None
        risk.details = f"{risk.details} (MCP server '{server}')"
        return risk

    async def _mcp_only_reads(self, tool: Any, args: dict) -> bool:
        """Whether an action on a connected app only reads (for read-only runs)."""
        from cognitrix.safety.destructive_ops import mcp_only_reads

        name = str(getattr(tool, 'name', '') or '').strip().lower().replace(' ', '_')
        if getattr(tool, 'category', None) == 'mcp_dynamic':
            # A wrapper built as "always ask" deletes or sends.
            return getattr(tool, 'approval_mode', None) != 'always' and mcp_only_reads(name, None)
        if name != 'run_mcp_tool':
            return False
        server = str(args.get('server') or '')
        tool_name = str(args.get('tool_name') or '')
        annotations = None
        try:
            from cognitrix.mcp import apps
            from cognitrix.mcp.client import get_dynamic_client
            from cognitrix.mcp.registry import agent_servers, matches

            config = next((c for c in await agent_servers(self.agent) if matches(c, server)), None)
            if config is None:
                return False
            client = await get_dynamic_client()
            annotations = await apps.annotations(client, config, tool_name)
        except Exception:
            logger.exception("Could not check MCP tool annotations")
        return mcp_only_reads(tool_name, annotations)

    async def _hand_off(self, tool: Any, args: dict, interface: str) -> None:
        """Leave a "hand off to me" action in the person's Inbox, ready to do."""
        try:
            from cognitrix.safety.approval_gate import web_turn_ctx
            from cognitrix.tasks.automation import create_notification
            from cognitrix.tools.utils import current_execution_context

            ctx = current_execution_context()
            owner = _approval_owner(interface) or ctx.user_id
            if not owner:
                return
            name = str(getattr(tool, 'name', '') or 'an action')
            from cognitrix.credentials import redact, redaction_map_for

            shown = redact(
                json.dumps(args, indent=2, default=str, ensure_ascii=False),
                await redaction_map_for(str(owner)))
            session_id = (web_turn_ctx.get(None) or {}).get('session_id') or ctx.session_id
            await create_notification(
                str(owner),
                f'Yours to do: {name}',
                f"{getattr(self.agent, 'name', 'Your agent')} prepared this but you chose to do "
                f"'{name}' yourself.\n\n{shown}",
                task_id=ctx.task_id, run_id=ctx.run_id,
                session_id=None if ctx.task_id else session_id,
                link=None if ctx.task_id or not session_id else f'/home?chat={session_id}',
            )
        except Exception:
            logger.exception('Could not leave a hand-off in the Inbox')

    async def _mcp_target_level(self, tool: Any, args: dict) -> tuple[str, str]:
        """The person's Allow / Ask / Off setting for the app tool a Run Mcp Tool call runs.

        Returns (level, the tool's name in permission settings); level is
        ``auto`` when nothing is set or the call isn't Run Mcp Tool.
        """
        name = str(getattr(tool, 'name', '') or '').strip().lower().replace(' ', '_')
        key = getattr(tool, '_mcp_server', None)
        if getattr(tool, 'category', None) == 'mcp_dynamic' and key:
            # An app tool given to the agent directly: only its connection's setting is
            # applied here (the agent's own was applied by decide_tool_call).
            try:
                from cognitrix.mcp.registry import agent_servers
                from cognitrix.safety.permissions import tool_level, with_connection_level

                config = next((c for c in await agent_servers(self.agent) if c.key == key), None)
                access = getattr(config, 'access', 'auto') if config is not None else 'auto'
                own = tool_level(self.agent, str(tool.name))
                level = with_connection_level(own, access)
                return ('auto' if level == own else level), str(tool.name)
            except Exception:
                logger.exception("Could not read the connection's permission level")
                return 'auto', ''
        if getattr(tool, 'category', None) != 'mcp' or name != 'run_mcp_tool':
            return 'auto', ''
        try:
            from cognitrix.mcp.registry import agent_servers, matches
            from cognitrix.mcp.tools import wrapper_name
            from cognitrix.safety.permissions import tool_level, with_connection_level

            server = str(args.get('server') or '')
            config = next((c for c in await agent_servers(self.agent) if matches(c, server)), None)
            if config is None:
                return 'auto', ''
            target = wrapper_name(config.name, str(args.get('tool_name') or ''))
            # The connection's own Allow / Ask / Off (Settings, Connections) comes first.
            return with_connection_level(tool_level(self.agent, target), getattr(config, 'access', 'auto')), target
        except Exception:
            logger.exception("Could not read the app tool's permission level")
            return 'auto', ''

    def add_tool(self, tool: Tool):
        if tool not in self.agent.tools:
            self.agent.tools.append(tool)

    def add_mcp_server(self, server: str):
        if server not in self.agent.mcp_servers:
            self.agent.mcp_servers.append(server)

    def remove_mcp_server(self, server: str):
        if server in self.agent.mcp_servers:
            self.agent.mcp_servers.remove(server)

    async def generate(self, prompt: str):
        # This assumes the context manager will be used by the session/caller
        # to construct the full prompt before calling the LLM.
        processed_prompt = self.process_prompt(prompt)
        # Handle both single dict and list of dicts (for tool results)
        messages = processed_prompt if isinstance(processed_prompt, list) else [processed_prompt]
        async for response in self.agent.llm(messages):
            yield response

    def call_sub_agent(self, agent_name: str, task_description: str):
        pass

    async def init_mcp_tools(self):
        """Add tool wrappers for every MCP server this agent may use."""
        from cognitrix.mcp.tools import sync_mcp_tools_for_agent

        for tool in await sync_mcp_tools_for_agent(self.agent):
            self.add_tool(tool)

    async def import_mcp_tools(self, server: str):
        """Import tools from one of this agent's MCP servers (id or name)."""
        try:
            from cognitrix.mcp.client import get_dynamic_client
            from cognitrix.mcp.registry import agent_servers, ensure_connected, matches
            from cognitrix.mcp.tools import create_mcp_tool_wrapper

            config = next((c for c in await agent_servers(self.agent) if matches(c, server)), None)
            if config is None:
                logger.warning("MCP server '%s' isn't available to this agent; skipping tool import", server)
                return
            client = await get_dynamic_client()
            if not await ensure_connected(client, config):
                logger.warning("MCP server '%s' is not connected; skipping tool import", server)
                return
            from cognitrix.mcp import apps

            # Through apps.list_tools so built-in app tools (Outlook) come too.
            tools_list = await apps.list_tools(client, config)
            for tool_def in (tools_list or []):
                self.add_tool(create_mcp_tool_wrapper(config.name, tool_def, config.key, config.tool_timeout))
        except Exception as e:
            logger.error(f"Failed to import tools from MCP server '{server}': {e}")

    @staticmethod
    async def create_agent(name: str, system_prompt: str, provider: str | dict[str, Any] = 'groq',
                           model: str | None = '', temperature: float | None = 0.0,  tools: list[str] = None,
                           mcp_servers: list[str] = None,
                           is_sub_agent: bool = False, parent_id=None,
                           ephemeral: bool = False) -> Agent | None:
        if mcp_servers is None:
            mcp_servers = []
        if tools is None:
            tools = []
        llm = LLM.load_llm(provider)
        if not llm:
            return None

        # Empty model / None temperature = keep the provider's default (from load_llm).
        if model:
            llm.model = model
        if temperature is not None:
            llm.temperature = temperature

        loaded_tools: list[Tool] = []
        if tools:
            if 'all' in tools:
                loaded_tools = ToolManager.list_all_tools()
            else:
                for cat in tools:
                    cat_tools = ToolManager.get_tools_by_category(cat.strip().lower())
                    loaded_tools.extend(cat_tools)

                    tool_by_name = ToolManager.get_by_name(cat.strip().lower())
                    if tool_by_name:
                        loaded_tools.append(tool_by_name)

        agent = Agent(
            name=name,
            llm=llm,
            system_prompt=system_prompt or ASSISTANT_SYSTEM_PROMPT,
            tools=loaded_tools,
            mcp_servers=mcp_servers,
            is_sub_agent=is_sub_agent,
            parent_id=parent_id
        )

        if not ephemeral:
            await agent.save()
        return agent

    @staticmethod
    async def list_agents(parent_id: str | None = None) -> list[Agent]:
        if parent_id:
            return await Agent.find({'parent_id': parent_id})
        return await Agent.find({'is_sub_agent': False})

    @staticmethod
    async def load_agent(agent_name: str) -> Agent | None:
        return await Agent.find_one({'name': agent_name})

    # -------------------------------------------------------------------
    # Public convenience aliases
    # -------------------------------------------------------------------

    @staticmethod
    async def create(*args, **kwargs) -> Agent | None:  # noqa: D401, ANN001
        """Alias for :py:meth:`create_agent` so users can call
        ``assistant = await AgentManager.create(...)`` uniformly.
        """
        return await AgentManager.create_agent(*args, **kwargs)

# ---------------------------------------------------------------------------
# Attach the manager interface to the Agent model to centralise management
# logic while keeping backward-compatibility with existing call-sites that
# invoke `Agent.create_agent(...)`, etc.
# ---------------------------------------------------------------------------

# Instance-level manager
def _agent_manager(self: Agent) -> 'AgentManager':  # type: ignore[name-defined]
    """Return an `AgentManager` bound to this Agent instance."""
    return AgentManager(self)

# Add property dynamically (avoids circular import at class definition time)
Agent.manager = property(_agent_manager)

# Add process_prompt method to Agent model (delegates to manager)
Agent.process_prompt = lambda self, query, role='User': AgentManager(self).process_prompt(query, role)  # type: ignore[attr-defined]


async def _agent_call_tools(self, tool_calls, interface='cli'):
    """Delegate call_tools to AgentManager."""
    return await AgentManager(self).call_tools(tool_calls, interface=interface)


Agent.call_tools = _agent_call_tools  # type: ignore[attr-defined]

# Class-level convenience methods that delegate to AgentManager
Agent.create_agent = staticmethod(AgentManager.create_agent)  # type: ignore[attr-defined]
Agent.list_agents = staticmethod(AgentManager.list_agents)  # type: ignore[attr-defined]
Agent.load_agent = staticmethod(AgentManager.load_agent)  # type: ignore[attr-defined]

# Add formatted_system_prompt to Agent model (delegates to manager)
# This is a regular method that calls the manager's method
def _formatted_system_prompt(self):
    return AgentManager(self).formatted_system_prompt()

Agent.formatted_system_prompt = _formatted_system_prompt
