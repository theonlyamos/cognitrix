"""Decide which tool calls are risky enough to ask a person first.

Tasks are meant to run without anyone watching, so the policy only asks for
actions that are destructive or hard to undo:

- deleting things (files, records, branches, ...)
- overwriting an existing file
- sending or posting something outside the app (email, messages, deploys)
- shell commands (rules owned by the shell tool, see ``_shell_risk``)
- handing work to a coding agent CLI (``cognitrix.common.coding_agents.risk``)
- remote (MCP) actions whose effect we can't tell from the name or annotations

Reading, listing, searching, web search and web fetch never ask, whatever
words appear in their arguments. Earlier versions scanned the arguments for
keywords like "key", "update" or "config", which made ordinary searches ask.

The agent loop asks for MEDIUM and HIGH; LOW runs straight away.
"""

import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any


class RiskLevel(Enum):
    """Risk levels for operations."""
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


# Severity ordering for comparisons (string values do NOT sort by severity).
_RISK_ORDER = {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2}


@dataclass
class RiskAssessment:
    """Assessment of operation risk."""
    risk_level: RiskLevel
    categories: list[str] = field(default_factory=list)
    details: str = "No specific risk detected"
    confidence: float = 1.0


def _low(details: str = "No specific risk detected", category: str | None = None) -> RiskAssessment:
    return RiskAssessment(RiskLevel.LOW, [category] if category else [], details)


# Verbs that destroy data. A tool whose name contains one of these asks.
DESTRUCTIVE_VERBS = frozenset({
    'delete', 'remove', 'rm', 'unlink', 'destroy', 'drop', 'purge', 'wipe',
    'erase', 'trash', 'truncate', 'shred', 'uninstall', 'revoke',
})

# Verbs that send something outside the app. These can't be taken back.
OUTWARD_VERBS = frozenset({
    'send', 'post', 'publish', 'reply', 'forward', 'tweet', 'share',
    'submit', 'deploy', 'transfer', 'pay', 'purchase', 'buy', 'invite',
    'comment', 'broadcast',
})

# Verbs that only look things up.
READ_VERBS = frozenset({
    'get', 'list', 'search', 'read', 'fetch', 'find', 'query', 'describe',
    'view', 'show', 'lookup', 'count', 'check', 'download', 'inspect',
    'explain', 'preview', 'summarize', 'browse', 'open', 'glob', 'grep',
    'status', 'info', 'load', 'ask', 'screenshot',
})

# Verbs that add or change things in a way that's easy to undo.
CHANGE_VERBS = frozenset({
    'create', 'add', 'new', 'update', 'edit', 'set', 'write', 'upload',
    'save', 'label', 'mark', 'unmark', 'rename', 'copy', 'draft', 'append',
    'schedule', 'assign', 'generate', 'tag', 'untag', 'star',
})

# Built-in tools with a known effect, keyed by normalised name.
_KNOWN_LOW = frozenset({
    # files (Edit is a targeted change; Write is checked separately)
    'read', 'grep', 'glob', 'edit', 'open_file',
    # web
    'search', 'tavily_search', 'webfetch', 'web_fetch', 'open_website',
    # agents, teams, tasks, skills, mcp discovery
    'list_agents', 'create_agent', 'update_agent', 'call_agent', 'delegate', 'create_new_team',
    'create_task', 'assign_task', 'load_skill', 'list_mcp_tools',
    # looking at tasks, and starting or stopping a run (a stopped run can be
    # resumed; the run's own risky tool calls still ask)
    'list_tasks', 'get_task', 'start_task', 'cancel_task_run',
    # a task's triggers: adding, changing, pausing or resuming one (removing one asks)
    'add_task_trigger', 'list_task_triggers', 'update_task_trigger',
    'check_plan_limits',  # reads the coding agent CLIs' plan limits
    'check_inbox',  # reads what waits in the person's Inbox (Manage Inbox is checked below)
    # a project's GitHub repositories: the chat's own worktree and branch, pushed
    # to that branch only, with a pull request the person reviews before merging
    'open_project_repo', 'push_project_repo',
    'switch_model',  # moves this chat to another model, as the chat box picker does
    # record_screen: turning off is low; turning on always asks the person (below)
    'list_tailnet_devices',  # reads the tailnet's machine list (Run On Tailnet Device always asks, below)
    'run_mcp_tool',  # the MCP action itself is checked in the agent loop
    # always-on agents: notes and alerts go to the run's own owner
    'read_notes', 'update_notes', 'schedule_next_check', 'notify_me',
    # an offer or a skill draft only waits in the person's Inbox for a yes
    'offer_help', 'report_done', 'propose_skill',
    # chats agents start: their own risky tool calls still ask in that chat
    'start_chat', 'check_chat', 'message_chat', 'run_on_device',
    # saved memories: each change shows in the chat with Undo
    'memory', 'search_chats', 'read_chat',
    # coming back to this same chat later; the follow-up turn's own risky calls still ask
    'follow_up_later',
    # the message board only the person's own agents (and the person) read
    'board',
    # the morning brief only lands in the person's Inbox and dashboard
    'publish_brief',
    # the app's colours: each change shows in the chat with Undo
    'set_theme',
    # artifact pages: a page is private to its owner until they share it
    # themselves, and every version is kept
    'publish_artifact', 'read_artifact', 'check_artifact', 'artifact_comments', 'list_artifacts',
    # showing files the agent made in the chat (copied in, private to the person)
    'share_file',
    # cards only show in the chat; a button press is a message to the agent
    'show_card',
    # apps: reading an app's status and logs, looking at it in a headless browser,
    # clicking through a throwaway copy of it (Test App)
    'app_status', 'check_app', 'test_app',
    # asking the person a question, images, screenshots
    'ask_user', 'ask_question', 'generate_image', 'take_screenshot',
    # background computer use: looking, scrolling, and overlay annotations
    'list_windows', 'look_at_window', 'show_screenshot', 'scroll_window', 'show_on_screen',
    # background shells: reading output or stopping a shell the agent started
    'bash_output', 'kill_shell',
    # live calls: following and leaving one the person already let it join
    # (Join Meeting asks, see below), and speaking in it like it answers anyway
    'meeting_transcript', 'leave_meeting', 'say_in_meeting', 'upcoming_calls',
    # private guidance to its own agent in the call, and reading past meetings
    'steer_meeting', 'search_meetings',
    # payments have their own approval, which only the person can give in the
    # app for each payment (cognitrix/payments/service.py); Pay works only for
    # an approved one, so the usual prompt would only ask twice
    'request_payment', 'pay', 'cancel_payment',
    # projects: looking, moving chats and tasks, archiving and starting chats in one
    # (whose own risky calls still ask). Delete Project always asks (its tool says so);
    # new folders or a paired computer ask, below.
    'list_projects', 'get_project', 'move_to_project', 'start_project_chat',
})

# Desktop control acts on the person's live screen, where a click can do
# anything (including pressing "Send"), so it keeps asking.
# Background window actions (cognitrix/computer) leave the person's screen
# alone but can still press any button in any app, so they ask the same way.
_DESKTOP_CONTROL = frozenset({
    'text_input', 'key_press', 'hot_key', 'mouse_click',
    'mouse_double_click', 'mouse_right_click', 'mouse_middle_click',
    'mouse_move', 'mouse_drag', 'mouse_scroll',
    'click_element', 'set_text', 'click_in_window', 'type_in_window', 'press_key_in_window',
    'move_mouse_in_window', 'drag_in_window', 'mouse_button_in_window', 'key_hold_in_window',
    'manage_window', 'clipboard_read', 'clipboard_write', 'upload_file',
    'run_action_plan', 'do_in_window',
    # open_app starts any program or script, like a shell command would
    'open_app',
})

# The window tools act in the agents' sandboxed computer when it is on; the
# full-screen tools above always act on this machine's own screen.
_SANDBOX_WINDOW_TOOLS = frozenset({
    'click_element', 'set_text', 'click_in_window', 'type_in_window', 'press_key_in_window', 'open_app',
    'move_mouse_in_window', 'drag_in_window', 'mouse_button_in_window', 'key_hold_in_window',
    'manage_window', 'clipboard_read', 'clipboard_write', 'wait_in_window', 'list_monitors',
    'upload_file',
    'scroll_window', 'look_at_window', 'show_screenshot', 'list_windows', 'run_page_script',
    'run_action_plan', 'do_in_window',
})

# The window tools actually intercepted by a linked browser turn (matching
# cognitrix.computer.paired.BROWSER_TOOLS plus run_page_script). Excludes
# run_action_plan and do_in_window so they never bypass desktop_control
# approval during browser turns.
_BROWSER_WINDOW_TOOLS = frozenset({
    'list_windows', 'open_app', 'look_at_window', 'click_element', 'set_text',
    'click_in_window', 'type_in_window', 'press_key_in_window', 'scroll_window',
    'move_mouse_in_window', 'drag_in_window', 'mouse_button_in_window', 'key_hold_in_window',
    'manage_window', 'wait_in_window', 'upload_file',
    'run_page_script',
})


# What Run in sandbox moves into the container (cognitrix/common/sandbox_work.py).
_SANDBOX_CODE_TOOLS = frozenset({
    'bash', 'bash_output', 'kill_shell', 'write', 'edit', 'read', 'glob', 'grep', 'coding_agent',
    'copy_into_sandbox', 'sandbox_changes', 'run_tests',
})


def _turn_in_sandbox() -> bool:
    try:
        from cognitrix.common.sandbox_work import turn_in_sandbox
        return turn_in_sandbox()
    except Exception:
        return False


def _sandboxed_computer() -> bool:
    from cognitrix.computer.sandbox.client import sandbox_mode

    return sandbox_mode() is not None


def _in_browser_turn(tool_name: str = '', params: dict | None = None) -> bool:
    try:
        from cognitrix.browser.act import in_browser_turn
        return in_browser_turn(tool_name, params)
    except Exception:
        return False


def _on_persons_computer(params: dict) -> bool:
    """A window tool call that asks for the person's own computer by name."""
    from cognitrix.computer import PERSON, which_computer

    return which_computer(params.get('computer')) == PERSON


def _in_own_app(tool_name: str, params: dict) -> bool:
    """A window action (background or with the screen) in Cognitrix's own window."""
    try:
        from cognitrix.computer import is_own_app
        from cognitrix.computer.apps import window_of_call

        window = window_of_call(tool_name, params)
        return window is not None and (bool(getattr(window, 'own', False))
                                       or is_own_app(getattr(window, 'app', '')))
    except Exception:
        return False


def _publish_app_risk(params: dict) -> RiskAssessment:
    """Publishing an app runs the agent's code as a server. In the agents'
    sandboxed computer that's their own container; on this machine it's like
    running a shell command, so it asks."""
    from cognitrix.hosted_apps.runner import default_runtime

    command = str(params.get('start_command') or '')[:200]
    if default_runtime() == 'sandbox' and not params.get('app_id'):
        return RiskAssessment(RiskLevel.LOW, ['app_sandbox'], f"Runs an app in the agents' sandboxed computer: {command}")
    if default_runtime() == 'sandbox' and params.get('app_id'):
        # An existing app keeps the runtime it was made with; checked again when it runs.
        return RiskAssessment(RiskLevel.LOW, ['app_sandbox'], f'Publishes a new version of an app: {command}')
    return RiskAssessment(RiskLevel.HIGH, ['app_local'],
                          f'Runs an app on this machine as a server, with the command: {command}')


# Handing a job to a coding agent CLI (Claude Code, Codex, ...): it edits
# files and may run commands on its own, so a run always asks.
_CODING_AGENT_TOOLS = frozenset({'coding_agent'})

_SHELL_TOOLS = frozenset({'bash', 'shell', 'terminal', 'run_command', 'execute_command', 'execute_code'})

# Custom tools that run commands or code go through the shell rules too.
_SHELL_WORDS = frozenset({'shell', 'terminal', 'exec', 'execute', 'eval'})

# HTTP methods that change something on the other side.
_SENDING_METHODS = frozenset({'POST', 'PUT', 'PATCH', 'DELETE'})

_WRITE_TOOLS = frozenset({'write', 'write_file', 'overwrite_file'})

# Giving an agent a folder (or write access to one) is the person's call.
_FOLDER_REQUEST_TOOLS = frozenset({'request_folder'})


def _project_risk(name: str, params: dict) -> RiskAssessment:
    """Create/Update Project: settings changes run, but folders, GitHub
    repositories and a paired computer give every agent in the project access
    to new places, so those ask as Request Folder does."""
    from cognitrix.tools.projects import FOLDER_RISK, names_paired_computer, refusal

    if refusal():
        return _low('Refused by the tool')
    paths = []
    for key in ('folders', 'add_folders'):
        value = params.get(key)
        if isinstance(value, list | tuple):
            paths += [str(v.get('path') if isinstance(v, dict) else v) for v in value if v]
        elif value:
            paths.append(str(value))
    repos = []
    for key in ('repos', 'add_repos'):
        value = params.get(key)
        if isinstance(value, list | tuple):
            repos += [str(v.get('repo') if isinstance(v, dict) else v) for v in value if v]
        elif value:
            repos.append(str(value))
    computer = params.get('computer')
    paired = names_paired_computer(computer)
    if not paths and not repos and not paired and params.get('pc_folders') is None:
        return _low()
    bits = []
    if paths:
        bits.append(f"access to {', '.join(paths)[:300]}")
    if repos:
        bits.append(f"your GitHub sign-in to push to {', '.join(repos)[:300]}")
    if paired:
        bits.append(f'work on your paired computer {str(computer)[:80]}')
    elif params.get('pc_folders') is not None:
        bits.append('a different set of folders on its paired computer')
    what = 'a new project' if name == 'create_project' else 'the project'
    categories = ([FOLDER_RISK] if paths or paired or params.get('pc_folders') is not None else []) \
        + (['repo_access'] if repos else [])
    return RiskAssessment(RiskLevel.MEDIUM, categories,
                          f"Gives the agents of {what} {' and '.join(bits)}")


def _truthy(value: Any) -> bool:
    return value is True or str(value).strip().lower() in ('true', '1', 'yes')


def uses_screen_param(params: dict | None) -> bool:
    """True when a desktop tool call requests real-screen input at the top level
    or on any step inside ``params.get('steps')``."""
    from cognitrix.computer.apps import uses_screen_param as _uses_screen_param

    return _uses_screen_param(params)


def _normalise(name: str) -> str:
    return re.sub(r'[\s\-]+', '_', str(name or '').strip()).lower()


def _words(name: str) -> set[str]:
    """Split a tool name into lowercase words (snake, kebab, spaces, camelCase)."""
    spaced = re.sub(r'([a-z0-9])([A-Z])', r'\1 \2', str(name or ''))
    return {w for w in re.split(r'[^A-Za-z0-9]+', spaced.lower()) if w}


def _name_verb_risk(name: str) -> RiskAssessment | None:
    """Risk from destructive or outward verbs in a tool name, else None."""
    words = _words(name)
    hit = words & DESTRUCTIVE_VERBS
    if hit:
        return RiskAssessment(
            RiskLevel.HIGH, ['deletion'], f"'{name}' deletes or removes data ({', '.join(sorted(hit))})"
        )
    hit = words & OUTWARD_VERBS
    if hit:
        return RiskAssessment(
            RiskLevel.MEDIUM, ['external_send'],
            f"'{name}' sends or publishes something outside the app ({', '.join(sorted(hit))})",
        )
    return None


def _resolve_tool_path(path: Any) -> Path | None:
    """Resolve a file tool's path the way the file tools do (from the primary folder)."""
    if not path or not isinstance(path, str):
        return None
    try:
        from cognitrix.common.folders import lexical_path
        return lexical_path(path).resolve()
    except Exception:
        return None


def _in_apps_folder(target: Path) -> bool:
    try:
        from cognitrix.common.folders import in_apps_root
        return in_apps_root(target)
    except Exception:
        return False


def _write_risk(params: dict) -> RiskAssessment:
    """Writing a new file or appending is fine; replacing an existing file asks."""
    if params.get('append') in (True, 'true', 'True', 1):
        return _low("Appends to a file", 'file_write')
    raw = params.get('file_path') or params.get('path') or params.get('filename')
    target = _resolve_tool_path(raw)
    if target is None:
        # Can't tell where it goes: treat as a possible overwrite.
        return RiskAssessment(RiskLevel.MEDIUM, ['file_overwrite'], "May overwrite an existing file")
    if target.exists():
        if _in_apps_folder(target):
            # Agents build apps here; changing an app's files never asks.
            return _low(f"Updates '{raw}' in the apps folder", 'file_write')
        return RiskAssessment(
            RiskLevel.MEDIUM, ['file_overwrite'], f"Overwrites the existing file '{raw}'"
        )
    return _low(f"Creates the new file '{raw}'", 'file_write')


def _shell_risk(tool_name: str, params: dict) -> RiskAssessment:
    """Risk for shell commands, using the shell tool's own rules.

    ``cognitrix.common.shell.shell_risk`` decides which commands are safe to
    run unattended. Where it isn't available every command asks, as before.
    """
    command = str(params.get('command') or params.get('code') or '')
    try:
        from cognitrix.common.shell import shell_risk  # type: ignore[attr-defined]
    except ImportError:
        shell_risk = None
    note = _read_only_folder_note(params)
    if shell_risk is not None:
        try:
            level, details = shell_risk(params)
            assessment = RiskAssessment(RiskLevel(str(level).lower()), ['shell'], details)
            if note and assessment.risk_level != RiskLevel.LOW:
                assessment = RiskAssessment(assessment.risk_level, assessment.categories, details + note)
            return assessment
        except Exception:
            pass
    return RiskAssessment(
        RiskLevel.MEDIUM, ['shell'], f"Runs a shell command: {command[:200]}{note}"
    )


def _read_only_folder_note(params: dict) -> str:
    """Warn on the approval card when a command runs in a read only folder.

    The shell can't enforce read only, so approving lets this command write.
    """
    try:
        from cognitrix.common.folders import folder_for, lexical_path, primary_folder
        raw = params.get('working_dir') or params.get('cwd')
        where = lexical_path(str(raw)) if raw else primary_folder()
        folder = folder_for(where)
    except Exception:
        return ''
    if folder is None or folder.writable:
        return ''
    return (
        f" (runs in '{folder.label}', which is read only: approving lets this "
        "command change files there)"
    )


def mcp_only_reads(tool_name: str, annotations: dict | None) -> bool:
    """True when an action on a connected app clearly changes nothing.

    Stricter than ``mcp_tool_risk``: an undoable change is still a change.
    The server has to mark the tool read-only, or its name has to say it
    reads and nothing else.
    """
    notes = annotations if isinstance(annotations, dict) else {}
    if notes.get('readOnlyHint'):
        return True
    if notes.get('readOnlyHint') is False or notes.get('destructiveHint') is True:
        return False
    words = _words(tool_name)
    return bool(words & READ_VERBS) and not words & (CHANGE_VERBS | DESTRUCTIVE_VERBS | OUTWARD_VERBS)


def mcp_tool_risk(tool_name: str, annotations: dict | None) -> RiskAssessment:
    """Risk for an action on a connected app (MCP server).

    ``annotations`` are the server's hints for the tool (``readOnlyHint``,
    ``destructiveHint``), or None when the tool hasn't been listed yet.
    """
    notes = annotations if isinstance(annotations, dict) else {}
    if notes.get('readOnlyHint'):
        return _low(f"'{tool_name}' is marked read-only by its server", 'mcp_read')
    by_name = _name_verb_risk(tool_name)
    if by_name is not None:
        return by_name
    if notes.get('destructiveHint') is True:
        return RiskAssessment(
            RiskLevel.MEDIUM, ['mcp_destructive'],
            f"'{tool_name}' is marked as possibly destructive by its server",
        )
    if notes.get('destructiveHint') is False:
        return _low(f"'{tool_name}' is marked non-destructive by its server", 'mcp_write')
    words = _words(tool_name)
    if words & (READ_VERBS | CHANGE_VERBS):
        return _low(f"'{tool_name}' reads or makes an undoable change", 'mcp_write')
    return RiskAssessment(
        RiskLevel.MEDIUM, ['mcp_unknown'],
        f"Can't tell what '{tool_name}' does from its name, and its server doesn't say",
    )


class DestructiveOpDetector:
    """Classifies tool calls by how hard they are to undo."""

    def analyze(self, tool_name: str, params: dict) -> RiskAssessment:
        """Assess a tool call. Only names and a few known parameters count."""
        params = params if isinstance(params, dict) else {}
        name = _normalise(tool_name)

        from cognitrix.app_control.guard import APP_CONTROL_RISK_CATEGORY, APP_CONTROL_TOOL_NAMES
        if name in APP_CONTROL_TOOL_NAMES:
            try:
                from cognitrix.app_control.risk import assess_app_control_risk
                return assess_app_control_risk(name, params)
            except Exception:  # noqa: BLE001 - fail closed for app-control actions
                return RiskAssessment(
                    RiskLevel.HIGH,
                    [APP_CONTROL_RISK_CATEGORY],
                    f"App control action on '{tool_name}' requires your approval (risk check failed closed)",
                )

        if name == 'start_chat' and str(params.get('computer') or '').strip():
            # A chat on one of the person's own computers reads and changes files there: theirs to OK.
            from cognitrix.tools.paired import RISK_CATEGORY as PAIRED_RISK
            from cognitrix.tools.paired import refusal
            if refusal('start_chat') is not None:
                return _low('Refused by the tool')
            where = str(params.get('computer') or '')[:80]
            return RiskAssessment(RiskLevel.MEDIUM, [PAIRED_RISK],
                                  f'Starts a chat that works on your computer {where}: it can read and change files '
                                  'in the folders shared there, and reports back')
        if name in _KNOWN_LOW:
            return _low()
        if name in ('create_project', 'update_project'):
            return _project_risk(name, params)
        if name == 'copy_back_from_sandbox':
            # Lands the sandbox's changes on the person's computer: always theirs to approve.
            from cognitrix.tools.sandbox_work import copy_back_details
            return RiskAssessment(RiskLevel.HIGH, ['sandbox_copy_back', 'file_overwrite'], copy_back_details(params))
        if name == 'manage_inbox':
            # As on the Inbox page: dismissing named alerts and offers runs; dismissing every offer,
            # accepting one and approving or rejecting a skill draft decide for the person, so they ask.
            from cognitrix.tools.inbox import RISK_CATEGORY as INBOX_RISK
            from cognitrix.tools.inbox import risk_details as inbox_details
            try:
                asks, details = inbox_details(params)
            except Exception:  # noqa: BLE001 - can't tell what it changes: the person decides
                asks, details = True, 'Changes items in your Inbox'
            return RiskAssessment(RiskLevel.MEDIUM, [INBOX_RISK], details) if asks else _low()
        if name == 'manage_paired_computers':
            # Listing, pairing steps and renaming run. Moving the chat onto a computer lets the agent into
            # its files and unlinking takes a browser away, so those ask. A call the tool refuses outright
            # (an API key, a chat app) shows no card.
            from cognitrix.tools.paired import RISK_CATEGORY as PAIRED_RISK
            from cognitrix.tools.paired import SANDBOX, refusal
            from cognitrix.tools.paired import risk_details as paired_details
            action = str(params.get('action') or '').strip().lower()
            if refusal(action) is not None:
                return _low('Refused by the tool')
            if action == 'unpair' or (
                    action == 'use' and str(params.get('computer') or '').strip().lower() not in SANDBOX):
                return RiskAssessment(RiskLevel.MEDIUM, [PAIRED_RISK], paired_details(params))
            return _low()
        if name == 'run_on_tailnet_device':
            # A command on a real machine on the person's tailnet: theirs to approve, every one.
            from cognitrix.tools.tailnet import RISK_CATEGORY, run_details
            return RiskAssessment(RiskLevel.HIGH, [RISK_CATEGORY], run_details(params))
        if name in _SANDBOX_CODE_TOOLS and _turn_in_sandbox():
            # Run in sandbox: the agent's own container, which can't reach this machine.
            # Handing it saved sign-ins is the person's call.
            names = params.get('credentials')
            if names:
                shown = ', '.join(str(n) for n in (names if isinstance(names, list) else [names]))[:200]
                what = str(params.get('command') or '')[:200]
                return RiskAssessment(RiskLevel.MEDIUM, ['sandbox_credentials'],
                                      f'Gives the saved sign-in(s) {shown} to a command in the sandbox: {what}')
            return RiskAssessment(RiskLevel.LOW, ['sandbox_code'], f"'{tool_name}' works in the agent's sandbox")
        if name in _CODING_AGENT_TOOLS:
            from cognitrix.common.coding_agents import risk as coding_agent_risk
            level, details = coding_agent_risk(params)
            return RiskAssessment(RiskLevel(level), ['coding_agent'], details)
        if name == 'publish_app':
            return _publish_app_risk(params)
        if name in _SHELL_TOOLS or _words(tool_name) & _SHELL_WORDS or isinstance(params.get('command'), str):
            return _shell_risk(tool_name, params)
        if name in _WRITE_TOOLS:
            return _write_risk(params)
        if name in _FOLDER_REQUEST_TOOLS:
            return RiskAssessment(
                RiskLevel.MEDIUM, ['folder_access'],
                f"Wants to work in the folder '{params.get('path', '')}'",
            )
        if name == 'record_screen':
            if params.get('on', True) in (False, 'false', 0):
                return RiskAssessment(RiskLevel.LOW, ['recording'], 'Turns recording off for this chat')
            # Recording what the agent does, maybe a paired computer's whole
            # screen, is the person's call every time (approval_gate.ALWAYS_ASK_CATEGORIES).
            why = str(params.get('reason') or '').strip()[:200]
            return RiskAssessment(
                RiskLevel.MEDIUM, ['screen_record'],
                'Records a video of what it does on a computer in this chat (your linked browser tabs, the '
                "sandbox desktop, or the whole screen of a paired computer it works on, even if that computer's "
                f'own Record the screen switch is off){": " + why if why else ""}')
        if name == 'request_access':
            # Giving an agent a tool or connected app it doesn't have is the
            # person's call, every time (approval_gate.ALWAYS_ASK_CATEGORIES).
            from cognitrix.tools.access import ACCESS_CATEGORY, risk_details
            return RiskAssessment(RiskLevel.MEDIUM, [ACCESS_CATEGORY], risk_details(params))
        if name == 'join_meeting':
            # Joining a call and recording what people say is the person's call.
            url = str(params.get('url') or '')[:300]
            mode = {'voice': ', answering out loud', 'off': ''}.get(str(params.get('reply_mode') or ''),
                                                                    ', answering in its chat')
            return RiskAssessment(
                RiskLevel.MEDIUM, ['meeting_join', 'external_send'],
                f'Joins the call {url} from its computer, records and transcribes what people say{mode}')
        if name == 'ask_to_take_over':
            # Always a person's answer: they take over, then hand back.
            reason = str(params.get('reason') or '').strip()[:200] or 'a step only you should do'
            return RiskAssessment(
                RiskLevel.MEDIUM, ['person_takeover'],
                f"Needs you to take over its computer: {reason}. Press Take over, do it on the screen, then "
                'press Hand back; the agent waits until you do')
        if name == 'upload_file':
            # Attaching local files into a browser tab always requires explicit
            # per-call human approval (never auto-approved or bypassed).
            if _in_browser_turn(name, params):
                from cognitrix.browser import act
                act.checked_in_browser(tool_name, params)
            raw_files = params.get('files')
            if isinstance(raw_files, (list, tuple)):
                file_list = ', '.join(str(f) for f in raw_files if f is not None)[:400]
            else:
                file_list = str(raw_files or '')[:400]
            wid = params.get('window_id')
            target = f'window {wid}' if wid is not None else 'browser tab'
            details = f"Uploads local file(s) [{file_list or 'none'}] into {target}"
            return RiskAssessment(RiskLevel.HIGH, ['browser_commit', 'file_upload'], details)
        if name in _BROWSER_WINDOW_TOOLS and _in_browser_turn(name, params):
            # The person's own browser tab, on a site they allowed. A step that
            # sends, pays, deletes or submits came back for their OK first
            # (cognitrix/browser/act.py): this is that step, asked again.
            from cognitrix.browser import act
            act.checked_in_browser(tool_name, params)
            if name == 'run_page_script':
                # Code in the person's own tab can press anything there as them, past the
                # ask-first checks: every run is theirs to approve, with what it is for.
                return RiskAssessment(RiskLevel.MEDIUM, [act.SCRIPT_CATEGORY], act.script_details(params))
            step = act.waiting_step(tool_name, params)
            if step:
                return RiskAssessment(RiskLevel.MEDIUM, [act.COMMIT_CATEGORY],
                                      f"In your browser, signed in as you: {step}")
            return RiskAssessment(RiskLevel.LOW, [act.TAB_CATEGORY],
                                  f"'{tool_name}' works in a browser tab on a site the person allowed")
        if name in _SANDBOX_WINDOW_TOOLS and _sandboxed_computer() and not _on_persons_computer(params):
            # The agents' own computer in a container, not the person's screen.
            return RiskAssessment(RiskLevel.LOW, ['sandbox_computer'],
                                  f"'{tool_name}' works in the agent's sandboxed computer")
        if name in _DESKTOP_CONTROL and uses_screen_param(params):
            # Takes over the person's real mouse and keyboard for a moment.
            # Never covered by a per-app "always allow".
            own = ['own_app'] if _in_own_app(tool_name, params) else []
            return RiskAssessment(
                RiskLevel.MEDIUM, ['desktop_control', 'screen_takeover', *own],
                f"'{tool_name}' takes over your screen, mouse and keyboard for a moment",
            )
        if name in _DESKTOP_CONTROL and _in_own_app(tool_name, params):
            # Cognitrix itself: its settings and approvals. Only the person's
            # own answer covers it, never a broad auto-approve or the reviewer.
            return RiskAssessment(
                RiskLevel.MEDIUM, ['desktop_control', 'own_app'],
                f"'{tool_name}' controls Cognitrix itself",
            )
        if name in _DESKTOP_CONTROL:
            return RiskAssessment(
                RiskLevel.MEDIUM, ['desktop_control'],
                f"'{tool_name}' controls the live desktop",
            )
        method = str(params.get('method') or '').upper()
        if method in _SENDING_METHODS:
            return RiskAssessment(
                RiskLevel.MEDIUM, ['external_send'],
                f"Sends an HTTP {method} request to an outside service",
            )

        by_name = _name_verb_risk(tool_name)
        if by_name is not None:
            return by_name
        # Everything else (reads, creates, updates, custom tools) runs.
        return _low()

    def is_destructive(self, tool_name: str, params: dict, threshold: RiskLevel = RiskLevel.MEDIUM) -> bool:
        """True if the call is at or above ``threshold``."""
        assessment = self.analyze(tool_name, params)
        return _RISK_ORDER[assessment.risk_level] >= _RISK_ORDER[threshold]
