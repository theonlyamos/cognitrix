import asyncio
import copy
import json
import logging
import re
import time
from collections.abc import Callable
from contextvars import ContextVar
from datetime import UTC, datetime, timezone
from typing import TYPE_CHECKING, Any, Literal, Optional, Self

from pydantic import Field, field_validator

from cognitrix.app_settings import get as app_setting
from cognitrix.common.encoding import status_print
from cognitrix.db import Model
from cognitrix.errors import ExecutionControlError
from cognitrix.providers.base import LLMResponse
from cognitrix.safety.approval_gate import OPERATION_BLOCKED_PREFIX
from cognitrix.sessions.runs import NON_ANSWER_STREAM_TYPES
from cognitrix.utils.llm_response import THINKING_ENTRY

# from cognitrix.teams.base import Team

if TYPE_CHECKING:
    from cognitrix.agents.base import Agent
    from cognitrix.teams.base import Team

logger = logging.getLogger('cognitrix.log')

# A chat's own choices, picked in the chat box or by an agent and saved on their own
# (sessions/base.py Session.save keeps a newer stored value over a stale copy).
CHAT_CHOICES = ('computer', 'run_in_sandbox', 'folders', 'record', 'record_whole_screen')


class CardState(Model):
    """Per-(session, card) interactive state snapshot persisted across reloads/devices."""

    session_id: str
    card_id: str
    user_id: str = ''
    state: dict[str, Any] = Field(default_factory=dict)

    @field_validator('session_id', 'card_id', 'user_id', mode='before')
    @classmethod
    def _coerce_text(cls, value: Any) -> str:
        return '' if value is None else str(value)

    @field_validator('state', mode='before')
    @classmethod
    def _coerce_state(cls, value: Any) -> dict[str, Any]:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                return {}
        return value if isinstance(value, dict) else {}

# The chat whose turn is running, so a tool that changes one of its fields
# (Manage Paired Computers 'use') changes the copy the turn saves at its end too.
live_session: ContextVar[Any] = ContextVar('live_session', default=None)

# Per-turn single-flight cache for swarms.service.get_settings(user_key), bound
# only while setup_tasks and context_tasks run so _lookup_swarm_rules,
# _lookup_swarm_category, and _team_note read the row at most once per turn.
_turn_swarm_settings: ContextVar[dict[str, asyncio.Task[Any]] | None] = ContextVar(
    '_turn_swarm_settings', default=None,
)


def format_duration(seconds: float) -> str:
    """Format duration in human-readable format."""
    if seconds < 1:
        return f"{int(seconds * 1000)}ms"
    elif seconds < 60:
        return f"{seconds:.2f}s"
    else:
        mins = int(seconds // 60)
        secs = seconds % 60
        return f"{mins}m {secs:.1f}s"


def _computer_timing() -> dict[str, Any]:
    """This turn's computer-action summary for its turn_timing record
    (computer/timing.py): {'computer': {actions, looks, action_s, gap_s}}, or
    nothing when the turn did no computer actions."""
    from cognitrix.computer import timing as computer_timing

    summary = computer_timing.turn_summary()
    return {'computer': summary} if summary else {}


def _log_turn(
    session: Any,
    agent: Any,
    duration: float,
    rounds: int,
    computer: dict[str, Any],
    *,
    templated_reply: bool = False,
    speculative_lookups: dict[str, int] | None = None,
    service_tier: str | None = None,
) -> None:
    from cognitrix.common import timing_log

    extra: dict[str, Any] = {}
    if templated_reply:
        extra['templated_reply'] = True
    if speculative_lookups:
        extra['speculative_lookups'] = speculative_lookups
    if service_tier:
        extra['service_tier'] = service_tier
    timing_log.emit(
        'turn', session=getattr(session, 'id', None), agent=getattr(agent, 'id', None),
        turn_s=round(duration, 3), tool_rounds=rounds, computer=computer.get('computer'),
        **extra)


def _turn_user_text(message: Any) -> str:
    """Extract plain user request text for speculative lookups and templated replies."""
    if isinstance(message, str):
        return message.strip()
    if isinstance(message, dict):
        for key in ('content', 'text', 'message', 'query'):
            val = message.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ''

# Max tool-call rounds in a single turn before the loop stops (guards against a
# model that never stops calling tools). 10 was too low for build-style steps
# (creating several files is >10 tool calls), which cut steps off mid-work;
# 100 fits long multi-file/agentic turns while still bounding runaway loops. Configurable.
# 0 (the default) means no limit on tool rounds in one reply.
MAX_TOOL_ROUNDS = int(app_setting('COGNITRIX_MAX_TOOL_ROUNDS', '0') or 0)

# Compaction lives in cognitrix/sessions/compaction.py; re-exported here so
# existing callers and tests share the same constants and state dicts.
from cognitrix.sessions.compaction import (  # noqa: E402, F401
    _COMPACT_FAILED_AT,
    _COMPACTING,
    _PROGRESS_SUMMARY_PROMPT,
    _READY_COMPACTIONS,
    _SIDE_USAGE,
    COMPACT_HARD_THRESHOLD,
    COMPACT_KEEP_TURNS,
    COMPACT_RETRY_AFTER_S,
    COMPACT_THRESHOLD,
    COMPACT_TIMEOUT_S,
    MAX_READY_COMPACTIONS,
    TURN_COMPACT_THRESHOLD,
    TURN_KEEP_ROUNDS,
    TURN_MIN_FOLD_SHARE,
    _compact_trigger,
    _has_compact_window,
    _history_fingerprint,
    _prompt_history_tokens,
)

# Work after the reply is written (files made, sandbox review) holds the
# turn open under "Still working…": each step gets at most this long.
AFTER_REPLY_STEP_TIMEOUT_S = 60.0
# How long the folder comparison waits for a coding agent CLI that answered
# to close down (its stop hooks may still write in the chat's folders).
CLI_HOOKS_WAIT_S = 5.0
BROWSER_LET_GO_TIMEOUT_S = 15.0

# A reply cut off by the output-token limit is continued this many times
# before the turn ends with what it has.
MAX_CUTOFF_CONTINUES = 3

# Cap tool param/result previews streamed to the browser. A search tool can
# return hundreds of KB; the chat UI only shows a preview in the collapsible.
_TOOL_PREVIEW_MAX = 4000
_MALFORMED_TOOL_LABEL = 'Malformed tool call'
_STOPPED_TOOL_TEXT = 'Stopped by user.'


def _tool_preview(data: Any) -> str:
    """Stringify and cap for the chat UI.

    Pretty-print genuine dict/list; otherwise use str() — matching how tool
    results are persisted (process_prompt does str(data)). Using json.dumps with
    default=str on a string-like object would double-quote and escape newlines.
    """
    if isinstance(data, str):
        s = data
    elif isinstance(data, dict | list):
        try:
            s = json.dumps(data, default=str, indent=2)
        except Exception:
            s = str(data)
    else:
        s = str(data)
    if len(s) > _TOOL_PREVIEW_MAX:
        return s[:_TOOL_PREVIEW_MAX] + f"\n… (truncated, {len(s)} chars total)"
    return s


class _CliSteering:
    """Hands messages the person sends while a coding agent CLI turn runs to the
    CLI itself, mid-turn (providers/harness.py ``TurnInfo.steer``).

    ``take`` holds what waits apart (still counted and shown as waiting) while
    the CLI is handed it. Once the CLI shows it read them, ``confirm`` saves them
    in the chat where it did, after the words it showed before, saves the chat
    and tells the page; ``refuse`` (it didn't take them, or the turn ended
    first) lets them wait again, so the turn's end returns them as before."""

    def __init__(self, session: 'Session', agent: 'Agent', interface: str, output: Callable,
                 wsquery: dict[str, str] | None, shown_text: '_ShownText | None',
                 checkpoint: Callable[[], Any] | None = None) -> None:
        self.session = session
        self.agent = agent
        self.interface = interface
        self.output = output
        self.wsquery = wsquery
        self.shown_text = shown_text
        self.checkpoint = checkpoint
        self.run = session._steering_run()

    def _live(self):
        run = self.run
        return run if run is not None and run.running else None

    def waiting(self) -> bool:
        run = self._live()
        return bool(run is not None and run.inbox)

    def take(self) -> tuple[list[Any], str] | None:
        """(the messages, the text to hand the CLI), or None when nothing waits."""
        from cognitrix.providers.base import STEER_NOTE

        run = self._live()
        if run is None or not run.inbox:
            return None
        messages = run.reserve()
        return messages, STEER_NOTE + '\n\n'.join(m.content for m in messages)

    def refuse(self, messages: list[Any]) -> None:
        if self.run is not None:
            self.run.put_back(messages)

    async def confirm(self, messages: list[Any]) -> None:
        if self.run is not None:
            self.run.confirm(messages)
        if self.shown_text is not None and self.shown_text.has_content():
            # The words shown before the message go in before it, as shown.
            before = self.shown_text.take_entry()
            if before['content'].strip():
                self.session.update_history({'role': 'assistant', 'name': self.agent.name,
                                             'type': 'text', **before})
            elif before.get('reasoning'):
                self.session.update_history({'role': 'assistant', 'name': self.agent.name,
                                             'type': THINKING_ENTRY, **before})
            if (
                self.interface != 'cli'
                and (before.get('words_only') or before.get('reasoning'))
                and (before['content'].strip() or before.get('reasoning'))
            ):
                await self.output(_saved_reply_event(before))
        await self.session._record_steering(messages, self.interface, self.output, self.wsquery,
                                            saved=self.checkpoint)


class _ShownText:
    """What a coding agent CLI turn has shown in the chat since its last tool card.

    The live chat shows the CLI's words and tool cards in the order they come.
    Each card is saved as it starts, so the words shown before it go into its
    saved entry (the reply's preamble), and only the words after the last card
    are saved as the final reply. Reloaded, the chat keeps the live order."""

    _TAG = re.compile(r'</?think>')

    def __init__(self) -> None:
        self.parts: list[str] = []
        self._text_parts: list[str] = []
        self._reasoning_blocks: list[list[str]] = []
        self._separated = False
        self.taken = False
        # How long the CLI thought, timed here as its reasoning streams in
        # (it reports no time of its own): the open block's start (None when
        # it can't be timed), the time of the blocks closed since the last
        # take, whether any was timed, and whether one just closed.
        self._depth = 0
        self._started: float | None = None
        self._known: int | None = None
        self._ms = 0
        self._timed = False
        self._closed = False

    def has_content(self) -> bool:
        return bool(self.parts or self._text_parts or any(self._reasoning_blocks))

    def add_reasoning(self, chunk: str | None, done: bool = False, done_ms: int | None = None) -> None:
        """Record reasoning separately from answer text (never scans for <think>)."""
        self._separated = True
        if self._depth == 0:
            self._started = None if done else time.monotonic()
            self._known = max(1, int(done_ms)) if done and done_ms is not None else None
            self._depth = 1
            self._reasoning_blocks.append([])
        if not chunk:
            return
        if not self._reasoning_blocks:
            self._reasoning_blocks.append([])
        self._reasoning_blocks[-1].append(chunk)
        self.parts.append(chunk)

    def close_reasoning(self) -> None:
        """Close any open reasoning block in separated mode."""
        if not self._separated:
            return
        if self._depth:
            self._depth = 0
            if self._started is not None:
                self._ms += self._elapsed(self._started)
            elif self._known is not None:
                self._ms += self._known
            else:
                return
            self._started = self._known = None
            self._timed = self._closed = True

    def add_text(self, chunk: str | None) -> None:
        """Record answer text separately from reasoning (literal <think> stays text)."""
        self._separated = True
        self.close_reasoning()
        if not chunk:
            return
        self._text_parts.append(chunk)
        self.parts.append(chunk)

    def _take_separated_parts(self) -> tuple[str, str, int | None]:
        ms = self._take_ms()
        raw_text = ''.join(self._text_parts)
        self._text_parts = []
        self.parts = []
        self.taken = True
        blocks = [''.join(b).strip() for b in self._reasoning_blocks]
        self._reasoning_blocks = [[]] if self._depth else []
        thought = '\n\n'.join(b for b in blocks if b)
        words = re.sub(r'^(?:[ \t]*\r?\n)+', '', raw_text).rstrip() if raw_text.strip() else ''
        return words, thought, ms

    def add(self, chunk: str | None, done: bool = False, done_ms: int | None = None) -> None:
        """``done``: the chunk opening a block is a summary of reasoning that
        had already finished (Codex reports it when its reasoning item
        completes), so the wait until the next card or word isn't thinking:
        the block counts ``done_ms`` (its own time, when the CLI gave one)
        or stays untimed."""
        if not chunk:
            return
        self.parts.append(chunk)
        for m in self._TAG.finditer(chunk):
            if m.group() == '<think>':
                if self._depth == 0:
                    self._started = None if done else time.monotonic()
                    self._known = max(1, int(done_ms)) if done and done_ms is not None else None
                self._depth += 1
            elif self._depth:
                self._depth -= 1
                if self._depth == 0:
                    if self._started is not None:
                        self._ms += self._elapsed(self._started)
                    elif self._known is not None:
                        self._ms += self._known
                    else:
                        continue
                    self._started = self._known = None
                    self._timed = self._closed = True

    @staticmethod
    def _elapsed(started: float) -> int:
        # One rounding for the live time and the saved one: a measured block
        # is at least 1 ms, so it never reads as untimed after a reload.
        return max(1, int((time.monotonic() - started) * 1000))

    def closed_ms(self) -> int | None:
        """Once per finished, timed thinking block: how long the row being
        shown has thought so far, for the live "Thought for" line."""
        if not self._closed:
            return None
        self._closed = False
        return self._ms

    def take(self) -> str:
        """The text shown since the last take, with its reasoning tags balanced."""
        if self._separated:
            words, thought, _ms = self._take_separated_parts()
            if thought:
                return (f'<think>{thought}\n</think>\n' + words).strip()
            return words
        text, self.parts, self.taken = ''.join(self.parts), [], True
        return self.balanced(text)

    def _take_ms(self) -> int | None:
        ms, timed = self._ms, self._timed
        if self._started is not None:
            # A block still open when its words are saved counts up to now.
            ms += self._elapsed(self._started)
            timed = True
            self._started = time.monotonic()
        elif self._known is not None:
            ms += self._known
            timed = True
            self._known = None
        self._ms, self._timed, self._closed = 0, False, False
        return ms if timed else None

    def take_entry(self) -> dict[str, Any]:
        """take() as a saved entry's fields: separated words + reasoning when
        recorded via add_reasoning/add_text, else inline <think> for legacy add()."""
        if self._separated:
            words, thought, ms = self._take_separated_parts()
            entry: dict[str, Any] = {'content': words, 'words_only': True}
            if thought:
                entry['reasoning'] = thought
                if ms:
                    entry['reasoning_ms'] = ms
            return entry
        ms = self._take_ms()
        content = self.take()
        return {'content': content, **({'reasoning_ms': ms} if ms and '<think>' in content else {})}

    def take_reasoning(self) -> dict[str, Any]:
        """The reasoning shown since the last take, as display-only fields
        for a reply whose words are saved as the CLI gave them (a reply with
        no tool card before it): what a reload shows, never sent back."""
        if self._separated:
            _words, thought, ms = self._take_separated_parts()
            out: dict[str, Any] = {'words_only': True}
            if thought:
                out['reasoning'] = thought
                if ms:
                    out['reasoning_ms'] = ms
            return out
        ms = self._take_ms()
        text = self.take()
        thought = '\n\n'.join(p.strip() for p in re.findall(r'<think>(.*?)</think>', text, re.S) if p.strip())
        if not thought:
            return {}
        return {'reasoning': thought, **({'reasoning_ms': ms} if ms else {})}

    @classmethod
    def balanced(cls, text: str) -> str:
        out: list[str] = []
        depth, last = 0, 0
        for m in cls._TAG.finditer(text):
            out.append(text[last:m.start()])
            last = m.end()
            if m.group() == '<think>':
                if depth == 0:
                    out.append('<think>')
                depth += 1
            elif depth:
                depth -= 1
                if depth == 0:
                    out.append('</think>')
            # A close with nothing open ended a block saved with the card before.
        out.append(text[last:])
        joined = ''.join(out)
        if depth:
            joined = joined.rstrip() + '\n</think>'
        return re.sub(r'<think>\s*</think>', '', joined).strip()


def _should_emit_saved_reply(entry: dict[str, Any], *, service_tier: str | None = None) -> bool:
    """Whether ``entry`` carries separated words/reasoning or a served tier that
    warrants a ``reply_saved`` event (never for legacy inline-<think> replies)."""
    tier = service_tier or entry.get('service_tier')
    return bool(
        entry.get('words_only')
        or entry.get('reasoning')
        or (isinstance(tier, str) and tier.strip())
    )


def _saved_reply_event(entry: dict[str, Any], *, service_tier: str | None = None) -> dict[str, Any]:
    """Tells a live chat window the step it is showing was saved, as saved:
    the words apart from the thinking (which streamed inline in <think> tags).
    It closes that step's row, so the next words start a new one. No
    'content' key, so collectors of reply text pass it by."""
    event: dict[str, Any] = {
        'type': 'reply_saved',
        'words': str(entry.get('content') or ''),
        'plain': bool(entry.get('words_only') or entry.get('reasoning')),
    }
    if entry.get('reasoning'):
        event['thinking'] = entry['reasoning']
    if entry.get('reasoning_ms'):
        event['ms'] = entry['reasoning_ms']
    if entry.get('ui_blocks'):
        event['ui_blocks'] = entry['ui_blocks']
    tier = service_tier or entry.get('service_tier')
    if isinstance(tier, str) and tier.strip():
        event['service_tier'] = tier.strip()
    return event


def _stopped_tool_messages(tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build terminal results for tool calls left unresolved by cancellation."""
    stopped = []
    for tool_call in tool_calls:
        stopped.append({
            'role': 'tool',
            'tool_call_id': tool_call.get('tool_call_id'),
            'content': _STOPPED_TOOL_TEXT,
            'outcome': {
                'status': 'stopped',
                'text': _STOPPED_TOOL_TEXT,
                'artifacts': [],
                'entities': [],
                'warnings': [],
                'error': None,
            },
        })
    return stopped


_CODE_TOOLS = frozenset({'bash', 'read', 'write', 'edit', 'glob', 'grep', 'coding agent', 'run tests'})


def _turn_helper_names(names: set[str]) -> tuple[str, ...]:
    """Tools that come along for a turn with the (lowercase) tools an agent has."""
    helpers: tuple[str, ...] = ()
    if names & {'bash', 'coding agent'}:
        helpers += ('bash_output', 'kill_shell')
    if 'look at window' in names:
        helpers += ('show_screenshot',)
    if 'type in window' in names or 'set text' in names:
        # Signing in on its own computer: type a saved sign-in, or ask the
        # person to save one, instead of asking them to take over.
        helpers += ('list_credentials', 'ask_for_sign_in')
    return helpers


def _code_tool_names(agent: Any) -> set[str]:
    """The shell, file and coding tools the agent has itself."""
    return {str(getattr(t, 'name', '')).lower() for t in getattr(agent, 'tools', None) or []} & _CODE_TOOLS


def _with_folder_prompt(prompt, folders, sandbox: tuple | None = None, session_id: Any = None,
                        agent: Any = None) -> Any:
    """The turn's additions to the system message: working folders, what
    open connected-app screens told the agent, and the Swarm switch when the
    person sent this message with it on."""
    prompt = _with_folder_block(prompt, folders, sandbox)
    prompt = _with_app_screens(prompt, session_id)
    prompt = _with_computer_note(prompt)
    try:
        from cognitrix.tools.swarm import mode_note, swarm_requested

        if not swarm_requested.get() or not isinstance(prompt, list):
            return prompt
        note = mode_note(agent)
    except Exception:
        return prompt
    if prompt and isinstance(prompt[0], dict) and prompt[0].get('role') == 'system' \
            and isinstance(prompt[0].get('content'), str):
        return [{**prompt[0], 'content': prompt[0]['content'] + '\n\n' + note}, *prompt[1:]]
    return [{'role': 'system', 'content': note}, *prompt]


async def _gather_named(tasks: dict[str, Any]) -> dict[str, Any]:
    """Run independent named coroutines concurrently with return_exceptions=True.

    Non-Exception BaseExceptions (such as CancelledError) propagate immediately,
    while each Exception stays isolated under its own key.
    """
    if not tasks:
        return {}
    keys = list(tasks)
    results = await asyncio.gather(*(tasks[k] for k in keys), return_exceptions=True)
    for res in results:
        if isinstance(res, BaseException) and not isinstance(res, Exception):
            raise res
    return dict(zip(keys, results, strict=True))


def _team_on(session: Any) -> bool:
    from cognitrix.projects.team import team_on

    return team_on(session)


async def _team_ready() -> bool:
    """This turn's project can still run as a team."""
    from cognitrix.projects.context import get as turn_project
    from cognitrix.projects.team import can_lead, team_agents

    project = turn_project()
    if project is None:
        return False
    try:
        return can_lead(project, await team_agents(project, project.user_id))
    except Exception:
        logger.debug('Could not read the project team', exc_info=True)
        return False


async def _load_turn_swarm_settings(user_key: str) -> Any:
    """Read swarm settings, sharing one in-flight/cached lookup per user_key during turn setup."""
    from cognitrix.swarms.service import get_settings as swarm_settings

    key = str(user_key or '')
    cache = _turn_swarm_settings.get()
    if cache is None:
        return await swarm_settings(key)
    task = cache.get(key)
    if task is None:
        task = asyncio.create_task(swarm_settings(key))
        cache[key] = task
    try:
        return await task
    except Exception:
        if cache.get(key) is task:
            cache.pop(key, None)
        raise


async def _team_note(agent: Any) -> str:
    """Project team: the lead is told who its team is and how to run a feature."""
    from cognitrix.projects.context import get as turn_project
    from cognitrix.projects.team import can_lead, team_agents, team_note

    project = turn_project()
    if project is None:
        return ''
    agents = await team_agents(project, project.user_id)
    if not can_lead(project, agents):
        return ''
    if not (await _load_turn_swarm_settings(project.user_id)).enabled:
        return ('## Project team\nProject team is on, but swarms are turned off in Settings > Swarms, so you '
                'cannot hand work to the other project agents. Do the work yourself and tell the person once.')
    return team_note(project, agents, agent)


def _with_app_screens(prompt, session_id: Any) -> Any:
    """Add what connected-app screens beside the chat reported (MCP Apps
    ``ui/update-model-context``) to the system message."""
    if not isinstance(prompt, list) or not session_id:
        return prompt
    try:
        from cognitrix.mcp.app_views import context_note

        block = context_note(str(session_id))
    except Exception:
        return prompt
    if not block:
        return prompt
    if prompt and isinstance(prompt[0], dict) and prompt[0].get('role') == 'system' \
            and isinstance(prompt[0].get('content'), str):
        return [{**prompt[0], 'content': prompt[0]['content'] + '\n\n' + block}, *prompt[1:]]
    return [{'role': 'system', 'content': block}, *prompt]


# Window tools (lower case, spaces): an agent with any of them may be offered the person's browser.
_WINDOW_TOOL_NAMES = frozenset({'list windows', 'open app', 'look at window', 'click element', 'set text',
                                'click in window', 'type in window', 'press key in window', 'scroll window'})


def _browser_block(turn_browser, browser_turn, offer_note: str = '') -> str:
    """What the agent is told when the chat works in the person's linked browser.
    ``browser_turn`` is the key of the turn this session itself began there.
    ``offer_note``: what it is told about the browser it may switch to instead."""
    if not turn_browser or not browser_turn:
        return offer_note
    from cognitrix.browser import act
    return act.browser_prompt(turn_browser, act.turn_sites(browser_turn))


def _with_folder_block(prompt, folders, sandbox: tuple | None = None) -> Any:
    """Add the working-folders block to the system message. With Run in
    sandbox (``sandbox`` is (agent id, user id)), the block says the shell and
    files are in the sandbox and the folders can be copied in."""
    if not isinstance(prompt, list):
        return prompt
    if not folders and sandbox is None:
        # CLI and API turns work in the app's working folder: its AGENTS.md
        # still applies.
        block = _agents_md_block(())
        return _with_note(prompt, block) if block else prompt
    if isinstance(sandbox, dict) and sandbox.get('device'):
        # A paired PC: its own shared folders, not the chat's.
        from cognitrix.computer.paired.turn import device_prompt
        block = device_prompt(sandbox['device'])
    elif sandbox is not None:
        from cognitrix.common.sandbox_work import sandbox_prompt
        block = sandbox_prompt(folders, *sandbox)
        # The folders are copied into the sandbox: their AGENTS.md comes along.
        block = '\n\n'.join(b for b in (block, _agents_md_block(folders)) if b)
    else:
        from cognitrix.common.folders import folder_prompt
        block = '\n\n'.join(b for b in (folder_prompt(folders), _agents_md_block(folders)) if b)
    if not block:
        return prompt
    if prompt and isinstance(prompt[0], dict) and prompt[0].get('role') == 'system' \
            and isinstance(prompt[0].get('content'), str):
        return [{**prompt[0], 'content': prompt[0]['content'] + '\n\n' + block}, *prompt[1:]]
    return [{'role': 'system', 'content': block}, *prompt]


def _agents_md_block(folders) -> str:
    """AGENTS.md instructions from the turn's working folders (the app's
    working folder when the turn has none). A project's instructions that
    were read from the same file aren't repeated."""
    try:
        from cognitrix.common.agents_md import instructions_block
        from cognitrix.common.folders import legacy_default_folders
        from cognitrix.projects.context import get as _turn_project

        project = _turn_project()
        skip = [project.instructions] if project is not None and project.instructions else []
        return instructions_block(tuple(folders) or legacy_default_folders(), skip_texts=skip)
    except Exception:
        logger.debug('AGENTS.md unavailable', exc_info=True)
        return ''


def _with_computer_note(prompt) -> Any:
    """Tell the agent to do computer and browser work on its own sandboxed
    computer, not the person's, while it has one."""
    if not isinstance(prompt, list):
        return prompt
    try:
        from cognitrix.tools.computer import computer_note

        note = computer_note()
    except Exception:
        return prompt
    return _with_note(prompt, note)


def _with_note(prompt, note: str) -> Any:
    """Append a line to the system message (or add one)."""
    if not note:
        return prompt
    if prompt and isinstance(prompt[0], dict) and prompt[0].get('role') == 'system' \
            and isinstance(prompt[0].get('content'), str):
        return [{**prompt[0], 'content': prompt[0]['content'] + '\n\n' + note}, *prompt[1:]]
    return [{'role': 'system', 'content': note}, *prompt]


class Session(Model):
    chat: list[dict[str, Any]] = []
    """The chat history of the session"""

    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC).replace(tzinfo=None))
    """When the session was created (naive UTC in SQL)."""

    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC).replace(tzinfo=None))
    """Last real conversation activity (naive UTC in SQL, canonical ``...Z`` in JSON)."""

    # default_factory, not a plain default: a plain default is evaluated once at
    # import, giving every session created in a process the same timestamp.
    datetime: str = Field(default_factory=lambda: datetime.now(UTC).strftime("%a %b %d %Y %H:%M:%S"))
    """When the session was started"""

    agent_id: str | None = None
    """The id of the agent that started the session"""

    folders: list[dict[str, Any]] | None = None
    """Working folders for this chat ({path, access, name, primary}). None until
    the first turn copies the agent's defaults."""

    loaded_tools: list[str] | None = None
    """Tools Find Tools loaded in this chat (agents with tools on demand,
    tools/code_mode.py). Their schemas are sent on every later step."""

    granted_access: dict[str, Any] | None = None
    """What the person allowed with Request Access in this chat
    (cognitrix/tools/access.py): {'tools': [tool names], 'apps': [connection
    ids]}. Added to the agent on every turn of this chat."""

    run_in_sandbox: bool | None = None
    """Run in sandbox: this chat's shell, files and tests work in the person's
    sandboxed computer. None follows the agent's own setting."""

    caller_limit: str | None = None
    """Set when a turn here came from a chat app, email, a shared chat, a public
    link or an API key: chats this one starts, and turns the background runner
    runs here, keep that turn's limits (cognitrix/safety/caller_limits.py)."""

    computer: str | None = None
    """A paired PC's id (cognitrix/computer/paired): this chat's shell and
    file tools run on the person's own PC. None: the usual computer."""

    runs_on: str | None = None
    """The device of the person's device group that runs this chat's turns
    ("Runs on" in the chat box, cognitrix/devices/turns.py). None: the device
    the message is sent from."""

    turn_on: str | None = None
    turn_at: float | None = None
    """The device running a turn of this chat right now, and when it last
    said so (epoch seconds): another device doesn't start one meanwhile."""

    ran_on: dict[str, Any] | None = None
    """Where this chat's last turn ran, for the chat list's device chip and By
    device view: {kind: 'server'|'sandbox'|'paired'|'device', id, name, at},
    plus platform, role and form for a group device. Written on its own when a turn starts (set_ran_on); None for chats from
    before it was recorded."""

    project_id: str | None = None
    """The project this chat belongs to (cognitrix/projects): its
    instructions, folders, knowledge, memories and computer apply."""

    project_team: bool | None = None
    """Project team: this chat's agent leads the project's agents. It plans
    a feature, hands the parts to the other project agents as swarm workers
    and merges what they did (cognitrix/projects/team.py)."""

    user_id: str | None = None
    """Durable owner of an ordinary web/API chat (None for local/internal sessions)"""

    task_id: str | None = None
    """The id of the task that started the session"""

    team_id: str | None = None
    """The id of the team that started the session"""

    started_at: str | None = None
    """Started date of the task"""

    completed_at: str | None = None
    """Completion date of the task"""

    pid: str | None = None
    """Worker Id of task"""

    run_id: str | None = None
    """The TaskRun this session belongs to (task-run step sessions only)"""

    step_index: int | None = None
    """0-based plan step index within the run (None = synthesis/legacy)"""

    step_title: str | None = None
    """Plan step title, denormalized for display"""

    group_chat: bool | None = None
    """True for a team group chat (the user talking with every team member)"""

    incognito: bool | None = None
    """An incognito chat: agents don't read or change memory or search past
    chats in it, it's left out of chat lists and history search, and it's
    deleted when the person leaves it (or after a day)."""

    title: str | None = None
    """A name the person gave this chat. None: the list shows ``auto_title``,
    or the first message until there is one."""

    auto_title: str | None = None
    """A short title the model wrote after the first reply (sessions/titles.py)."""

    imported_from: str | None = None
    """Where an imported chat came from: chatgpt, claude, gemini or cognitrix
    (sessions/chat_import.py)."""

    imported_key: str | None = None
    """The conversation's id in that export, so importing a file twice adds nothing."""

    pinned: bool | None = None
    """Kept at the top of the chat list."""

    record: bool | None = None
    """Record what agents do on a computer in this chat's turns
    (cognitrix/recordings). Task runs are always recorded."""

    record_whole_screen: bool | None = None
    """The person allowed (on the Record Screen card) recording a paired
    computer's whole screen in this chat, even where that computer's own Record
    the screen switch is off. Cleared when recording is turned off."""

    archived: bool | None = None
    """Hidden from the chat list until the person looks at archived chats."""

    snoozed_until: str | None = None
    """ISO UTC timestamp until which the thread sits in the Snoozed group;
    once that time passes it automatically resurfaces in active threads."""

    settled: bool | None = None
    """Marked done and moved into the collapsible Settled group (reversible)."""

    settled_at: str | None = None
    """ISO UTC timestamp when the thread was marked settled, or None."""

    pending_messages: list[dict[str, Any]] | None = None
    """Messages sent while the last turn ran that it never read. The next
    turn clears them; a page that reopens the chat sends them."""

    started_by: dict[str, Any] | None = None
    """Set when an agent started this chat: {agent_id, agent_name, session_id
    (the chat it was started from), depth, report_back, exchanges}"""

    public_link_id: str | None = None
    """Set for a visitor's chat on an agent's public link (cognitrix/public_agents).
    ``user_id`` is still the agent's owner (usage and limits count there), but
    the chat is not the owner's: it has none of their memories, skills or
    tools, and it never shows in their chat list."""

    visitor_key: str | None = None
    """Hash of the visitor token that may read and continue a public-link chat."""

    chat_model: dict[str, Any] | None = None
    """The model this chat runs on when it isn't the agent's own:
    {provider, model, agent_id}, picked in the chat box or by the agent
    (Switch Model). {} once set back to the agent's own; None when never set.
    See cognitrix/providers/chat_model.py."""

    token_usage: dict[str, Any] | None = None
    """Tokens this chat's turns used, by model, for the chat's side panel:
    {models, last_turn, context}. See cognitrix/usage/chat.py."""

    @field_validator('created_at', 'updated_at', mode='after')
    @classmethod
    def _normalize_updated_at(cls, value: datetime) -> datetime:
        if value.tzinfo is not None:
            return value.astimezone(UTC).replace(tzinfo=None)
        return value

    @classmethod
    def _prepare_data(cls, data: dict[str, Any]) -> dict[str, Any]:
        if 'updated_at' in data and data['updated_at'] is not None:
            from cognitrix.sessions.groups import parse_chat_timestamp

            raw = data['updated_at']
            if isinstance(raw, datetime):
                if raw.tzinfo is not None:
                    data = {**data, 'updated_at': raw.astimezone(UTC).replace(tzinfo=None)}
            else:
                parsed = parse_chat_timestamp(raw)
                if parsed is not None:
                    data = {**data, 'updated_at': parsed.replace(tzinfo=None)}
        return super()._prepare_data(data)

    def json(self, exclude=None) -> dict[str, Any]:
        from cognitrix.sessions.groups import format_utc_iso

        data = super().json(exclude=exclude)
        if 'updated_at' in data and data['updated_at']:
            formatted = format_utc_iso(self.updated_at)
            if formatted:
                data['updated_at'] = formatted
        return data

    def model_post_init(self, context: Any, /) -> None:
        super().model_post_init(context)
        from cognitrix.devices import chat_merge

        object.__setattr__(self, '_saved_runs_on', self.runs_on)
        object.__setattr__(self, '_row_has_inline_chat', getattr(self, 'id', None) is not None)
        self._remember_choices()
        if chat_merge.active():
            # The messages this copy started from (devices/chat_merge.py):
            # a save keeps stored messages it never saw. Kept outside the
            # model's fields (odbms routes unknown attributes elsewhere).
            object.__setattr__(self, '_chat_seen', chat_merge.seen_hashes(self.chat))

    @classmethod
    async def _hydrate(cls, session: Self | None, *, backfill: bool = True) -> Self | None:
        """Populate ``session.chat`` from append-only ``SessionMessage`` rows,
        or preserve and lazily backfill legacy inline ``sessions.chat``."""
        if session is None or not getattr(session, 'id', None):
            return session
        from cognitrix.devices import chat_merge
        from cognitrix.sessions import blobs as session_blobs
        from cognitrix.sessions import messages as session_messages

        raw_chat = session_blobs.hydrate_chat(list(session.chat or []))
        object.__setattr__(session, '_row_has_inline_chat', bool(raw_chat))
        loaded, _ = await session_messages.load_messages(
            str(session.id),
            fallback_chat=raw_chat if raw_chat else None,
            backfill=backfill,
        )
        session.chat = loaded
        if chat_merge.active():
            object.__setattr__(session, '_chat_seen', chat_merge.seen_hashes(session.chat))
            if raw_chat and raw_chat != loaded:
                object.__setattr__(session, '_raw_inline_chat', raw_chat)
        return session

    @classmethod
    async def get(cls, id: Any) -> Self | None:
        session = await super().get(id)
        return await cls._hydrate(session)

    @classmethod
    async def get_metadata(cls, id: Any) -> Self | None:
        """Load the Session row without hydrating ``SessionMessage`` rows.

        Used by paginated transcript reads so only the requested slice is fetched
        from ``session_messages`` (legacy inline ``sessions.chat`` is still
        present on the returned object if not yet migrated).
        """
        return await super().get(id)

    @classmethod
    async def find_one(cls, conditions: dict[str, Any] | None = None, sort: Any = None) -> Self | None:
        session = await super().find_one(conditions, sort=sort)
        return await cls._hydrate(session)

    @classmethod
    async def find_one_metadata(cls, conditions: dict[str, Any] | None = None, sort: Any = None) -> Self | None:
        """Load one Session row without hydrating ``SessionMessage`` rows."""
        return await super().find_one(conditions, sort=sort)

    @classmethod
    async def find_many(
        cls,
        conditions=None,
        eager_load=None,
        skip=0,
        limit=None,
        sort=None,
        *,
        hydrate_messages: bool = True,
    ):
        sessions = await super().find_many(conditions, eager_load=eager_load, skip=skip, limit=limit, sort=sort)
        if hydrate_messages:
            for session in sessions:
                await cls._hydrate(session)
        return sessions

    @classmethod
    async def find_many_metadata(cls, conditions=None, eager_load=None, skip=0, limit=None, sort=None):
        """Load matching Session rows without hydrating ``SessionMessage`` rows."""
        return await cls.find_many(
            conditions,
            eager_load=eager_load,
            skip=skip,
            limit=limit,
            sort=sort,
            hydrate_messages=False,
        )

    @classmethod
    async def all(cls, *, hydrate_messages: bool = False, **kwargs: Any) -> list[Self]:
        """List Session rows without N+1 ``SessionMessage`` hydration by default."""
        return await cls.find_many(None, hydrate_messages=hydrate_messages, **kwargs)

    async def save(self, *, bump_updated_at: bool = True) -> Self:
        """Save, then refresh this chat's row in the chat-list index.

        Pass ``bump_updated_at=False`` for metadata-only edits (rename, pin,
        archive, snooze, settle, reopen, compaction) so non-message mutations
        do not jump the chat to the top of the list.
        """
        from cognitrix.devices import chat_merge
        from cognitrix.sessions import messages as session_messages

        seen = self.__dict__.get('_chat_seen')
        sync_inline = chat_merge.active()
        if sync_inline and seen is not None and getattr(self, 'id', None):
            try:
                stored = await type(self).get(str(self.id))
            except Exception:  # noqa: BLE001 - save as before
                stored = None
            if stored is not None:
                merged = chat_merge.keep_arrived(stored.chat, list(self.chat or []), seen)
                if merged is not None:
                    self.chat = merged
                raw_inline = stored.__dict__.get('_raw_inline_chat')
                if raw_inline:
                    merged_inline = chat_merge.keep_arrived(raw_inline, list(self.chat or []), seen)
                    if merged_inline is not None:
                        self.chat = merged_inline
        keep = self._unchanged_choices() if getattr(self, 'id', None) else set()
        if getattr(self, 'id', None):
            # Written on its own when a turn starts (set_ran_on): a stale copy
            # saved later must not put an older device back.
            keep.add('ran_on')
        chat_snapshot = list(self.chat or [])
        if sync_inline:
            if self.id is not None:
                if not chat_snapshot:
                    sid = str(self.id)
                    granted = await self._granted_for_save(keep)
                    await session_messages.ensure_table()
                    db = self._db()
                    async with session_messages._session_lock(sid):
                        async with db.transaction():
                            # Clear session_messages and sessions.chat atomically inside one
                            # transaction so concurrent readers and engine.py never see a
                            # half-cleared state.
                            await session_messages.sync_messages(sid, [])
                            await self._save_synced_checkpoint(
                                keep,
                                granted_override=granted,
                                bump_updated_at=bump_updated_at,
                            )
                else:
                    await session_messages.sync_messages(str(self.id), chat_snapshot)
                    await self._save_synced_checkpoint(keep, bump_updated_at=bump_updated_at)
            else:
                from cognitrix.sessions import blobs as session_blobs

                compacted_chat = session_blobs.compact_chat_for_storage(chat_snapshot)
                await self._save_new_session(chat_snapshot, inline_chat=compacted_chat)
            object.__setattr__(self, '_row_has_inline_chat', bool(chat_snapshot))
        elif self.id is None:
            await self._save_new_without_inline_chat(chat_snapshot)
            object.__setattr__(self, '_row_has_inline_chat', False)
        else:
            clear_inline = bool(self.__dict__.get('_row_has_inline_chat', False)) or not chat_snapshot
            if not chat_snapshot:
                sid = str(self.id)
                granted = await self._granted_for_save(keep)
                await session_messages.ensure_table()
                db = self._db()
                async with session_messages._session_lock(sid):
                    async with db.transaction():
                        await session_messages.sync_messages(sid, [])
                        await self._save_keeping(
                            keep,
                            include_chat=False,
                            clear_inline_chat=True,
                            granted_override=granted,
                            bump_updated_at=bump_updated_at,
                        )
            else:
                await session_messages.sync_messages(str(self.id), chat_snapshot)
                await self._save_keeping(
                    keep,
                    include_chat=False,
                    clear_inline_chat=clear_inline,
                    bump_updated_at=bump_updated_at,
                )
            object.__setattr__(self, '_row_has_inline_chat', False)
            if 'ran_on' in keep:
                await self._read_back_ran_on()
        object.__setattr__(self, '_saved_runs_on', self.runs_on)
        self._remember_choices(skip=keep)
        if sync_inline:
            object.__setattr__(self, '_chat_seen', chat_merge.seen_hashes(self.chat))
        from cognitrix.sessions import index as chat_index

        changed_override: str | None = None
        if not bump_updated_at and getattr(self, 'id', None):
            raw_updated, raw_created, has_raw = await chat_index._raw_timestamps(str(self.id))
            if has_raw:
                changed_override = chat_index._session_changed(
                    self,
                    raw_updated_at=raw_updated,
                    raw_created_at=raw_created,
                    has_raw=True,
                )
        await chat_index.record(
            self,
            preserve_changed=not bump_updated_at,
            changed_override=changed_override,
        )
        return self

    async def _save_new_session(
        self,
        chat_snapshot: list[dict[str, Any]],
        *,
        inline_chat: list[dict[str, Any]],
    ) -> None:
        """Insert a brand-new Session row with an explicit inline ``chat`` copy
        (never mutating ``self.chat`` across awaits) and sync ``session_messages``."""
        from cognitrix.sessions import messages as session_messages

        await self._run_hooks('before_save')
        self.compute_fields()
        self.validate_fields()
        db = self._db()
        await session_messages.ensure_table()
        if self._text_ids():
            self.id = self._new_id()
        dump = self.model_dump()
        dump['chat'] = inline_chat
        data = self._prepare_data(dump)
        try:
            async with db.transaction():
                new_id = await db.insert_one(self.table_name(), data)
                self.id = new_id
                if chat_snapshot:
                    await session_messages.sync_messages(str(self.id), chat_snapshot)
        except BaseException:
            if self._text_ids():
                self.id = None
            raise
        await self._run_hooks('after_save')

    async def _save_new_without_inline_chat(self, chat_snapshot: list[dict[str, Any]]) -> None:
        """Insert a brand-new Session row with an empty inline ``chat`` column
        and store its entries in append-only ``session_messages`` rows."""
        await self._save_new_session(chat_snapshot, inline_chat=[])

    def _remember_choices(self, skip: set[str] | frozenset[str] = frozenset()) -> None:
        """What this copy holds of the chat's own choices (computer, sandbox,
        folders), as loaded or last saved. A save leaves out the ones this copy
        never changed, so a turn that loaded the chat before the person picked
        another computer doesn't put the old one back when it ends."""
        saved = dict(self.__dict__.get('_saved_choices') or {})
        for field in CHAT_CHOICES:
            if field not in skip:
                saved[field] = copy.deepcopy(getattr(self, field, None))
        object.__setattr__(self, '_saved_choices', saved)

    def mark_saved(self, *fields: str) -> None:
        """These choices were just written on their own (Session.update_one): this
        copy now holds what is stored, so its next save doesn't write them again."""
        self._remember_choices(skip={f for f in CHAT_CHOICES if f not in fields})

    async def save_choices(self, *extra: str) -> None:
        """Save the chat's own choices this copy changed (computer, sandbox,
        folders), and only those, with ``extra`` fields (a new chat's project)."""
        changed = {field: getattr(self, field, None) for field in CHAT_CHOICES
                   if field not in self._unchanged_choices()}
        changed.update({field: getattr(self, field, None) for field in extra})
        if not changed or not getattr(self, 'id', None):
            return
        await type(self).update_one({'id': str(self.id)}, changed)
        self._remember_choices()

    def _unchanged_choices(self) -> set[str]:
        saved = self.__dict__.get('_saved_choices')
        if saved is None:
            return set()
        return {field for field in CHAT_CHOICES if field in saved and getattr(self, field, None) == saved[field]}

    def _where(self) -> dict[str, Any]:
        # This row as the database spells its id (``_id`` on MongoDB), as Model.save does.
        return self.normalise({'id': self.id}, 'params')

    async def _granted_for_save(self, keep: set[str] | frozenset[str]) -> tuple[bool, Any]:
        """(replace, value): what to write for granted_access when this copy keeps
        a computer that was changed elsewhere since it loaded. Sites allowed in a
        linked browser belong to that browser: the stored ones (the newer
        computer's) stay, and tools and apps allowed anywhere are joined."""
        if 'computer' not in keep:
            return False, None
        try:
            row = await self._db().find_one(self.table_name(), self._where(),
                                            projection=['computer', 'granted_access'])
        except Exception:  # noqa: BLE001 - save as before
            logger.debug('Could not read the chat computer before saving', exc_info=True)
            return False, None
        if not row or str(row.get('computer') or '') == str(self.computer or ''):
            return False, None
        stored = row.get('granted_access')
        if isinstance(stored, str):
            try:
                stored = json.loads(stored)
            except ValueError:
                stored = None
        stored = stored if isinstance(stored, dict) else {}
        mine = self.granted_access if isinstance(self.granted_access, dict) else {}
        merged: dict[str, Any] = {k: v for k, v in mine.items() if k != 'sites'}
        for key, value in stored.items():
            if key == 'sites':
                merged['sites'] = value
            elif isinstance(value, list) and isinstance(merged.get(key), list):
                merged[key] = list(dict.fromkeys([*merged[key], *value]))
            elif key not in merged:
                merged[key] = value
        return True, merged or None

    async def _save_keeping(
        self,
        keep: set[str],
        *,
        include_chat: bool = True,
        clear_inline_chat: bool = False,
        granted_override: tuple[bool, Any] | None = None,
        bump_updated_at: bool = True,
    ) -> None:
        """Save every field but ``keep``, which stay as stored (the chat box or
        an agent may have changed them since this copy loaded). This turn goes
        on with what it had: a new pick counts from the next one.

        When ``include_chat`` is False (messages live in ``session_messages``),
        ``chat`` is omitted from the UPDATE altogether unless
        ``clear_inline_chat`` is True, in which case the legacy inline column
        is cleared to ``[]``.
        """
        from cognitrix.sessions.groups import utc_now_naive

        replace, granted = (
            granted_override
            if granted_override is not None
            else await self._granted_for_save(keep)
        )
        await self._run_hooks('before_save')
        self.compute_fields()
        self.validate_fields()
        exclude = set(keep)
        if bump_updated_at:
            self.updated_at = utc_now_naive()
        else:
            exclude.add('updated_at')
        if not include_chat and not clear_inline_chat:
            exclude.add('chat')
        dump = self.model_dump(exclude=exclude)
        if not include_chat and clear_inline_chat:
            dump['chat'] = []
        if replace:
            dump['granted_access'] = granted
        data = self._prepare_data(dump)
        db = self._db()
        where = self._where()
        id_proj = ['_id' if getattr(db, 'dbms', '') == 'mongodb' else 'id']
        if not await db.update_one(self.table_name(), where, data):
            # On MySQL, an identical same-second UPDATE reports 0 rows modified
            # even when the row exists. Only fall back to INSERT when missing.
            if not await db.find_one(self.table_name(), where, projection=id_proj):
                full_dump = self.model_dump()
                if not include_chat:
                    full_dump['chat'] = []
                if replace:
                    full_dump['granted_access'] = granted
                full_data = self._prepare_data(full_dump)
                try:
                    new_id = await db.insert_one(self.table_name(), full_data)
                    if new_id is not None:
                        self.id = new_id
                except Exception:
                    if not await db.update_one(self.table_name(), where, full_data):
                        if not await db.find_one(self.table_name(), where, projection=id_proj):
                            raise
        await self._run_hooks('after_save')

    async def _save_synced_checkpoint(
        self,
        keep: set[str] | frozenset[str] = frozenset(),
        *,
        granted_override: tuple[bool, Any] | None = None,
        bump_updated_at: bool = True,
    ) -> None:
        """Save this turn without replacing a newer device choice or heartbeat."""
        # odbms Model.save writes every field. Keep its hooks and validation
        # for a checkpoint whose UPDATE must exclude independently written fields.
        # Read before the transaction: on SQLite one that reads before it writes
        # fails at once if device sync wrote in between.
        from cognitrix.sessions.groups import utc_now_naive

        replace, granted = (
            granted_override
            if granted_override is not None
            else await self._granted_for_save(keep)
        )
        await self._run_hooks('before_save')
        self.compute_fields()
        self.validate_fields()
        if bump_updated_at:
            self.updated_at = utc_now_naive()
        # ran_on too: another device may have run a newer turn (synced in).
        preserve = {'turn_on', 'turn_at', 'ran_on'}
        if self.runs_on == self.__dict__.get('_saved_runs_on'):
            preserve.add('runs_on')
        # The chat's own choices this copy never changed are left as stored, and
        # not read back: this turn goes on with what it had.
        from cognitrix.sessions import blobs as session_blobs

        omit_on_update = set(keep)
        if not bump_updated_at:
            omit_on_update.add('updated_at')
        dump = self.model_dump(exclude=preserve | omit_on_update)
        if 'chat' in dump and isinstance(dump['chat'], list):
            dump['chat'] = session_blobs.compact_chat_for_storage(dump['chat'])
        if replace:
            dump['granted_access'] = granted
        data = self._prepare_data(dump)
        db = self._db()
        where = self._where()
        async with db.transaction():
            # Supply all original fields if a later edit recreates a deleted chat.
            # update_many, not update_one: on SQLite update_one reads the table's
            # layout first, and a transaction that reads before it writes fails at
            # once ("database is locked") if device sync wrote in between. The id
            # matches one row, so the UPDATE is the same.
            await db.update_many(self.table_name(), where, data, upsert=True,
                                 on_insert={**{field: getattr(self, field) for field in preserve},
                                            **self._prepare_data({field: getattr(self, field) for field in omit_on_update})})
            stored = await db.find_one(self.table_name(), where, projection=sorted(preserve))
            for field in preserve:
                setattr(self, field, stored[field])
        from cognitrix.sessions import index as chat_index

        # Read back as stored text on some databases: keep it a dict.
        self.ran_on = chat_index.normalise_ran_on(self.ran_on)
        await self._run_hooks('after_save')

    async def set_folders(self, folders: list[dict[str, Any]] | None) -> None:
        """Persist the chat's folders now, on their own. A turn still running
        from an older copy leaves them as stored when it saves (CHAT_CHOICES)."""
        await type(self).update_one({'id': str(self.id)}, {'folders': folders})
        self.folders = folders
        self.mark_saved('folders')

    async def set_ran_on(self, place: dict[str, Any] | None) -> None:
        """Persist where this turn runs immediately, on its own: a checkpoint
        from an older copy of the chat never writes it back (Session.save).
        Only ran_on changes, so the chat list row is updated on its own too,
        without reloading the whole chat (Session.update_one would)."""
        if getattr(self, 'id', None):
            db = self._db()
            await db.update_one(
                self.table_name(),
                self.normalise({'id': str(self.id)}, 'params'),
                self._prepare_data({'ran_on': place}),
            )
            from cognitrix.sessions import index as chat_index

            await chat_index.set_ran_on(str(self.id), place)
        self.ran_on = place

    async def _read_back_ran_on(self) -> None:
        """Take ran_on as stored: a save of an older copy kept it there, and
        the chat list row must not get the copy's value either."""
        db = self._db()
        try:
            stored = await db.find_one(self.table_name(), self._where(), projection=['ran_on'])
        except Exception:  # noqa: BLE001 - keep what this copy has
            logger.debug('Could not read back where chat %s ran', self.id, exc_info=True)
            return
        if stored is not None:
            from cognitrix.sessions import index as chat_index

            self.ran_on = chat_index.normalise_ran_on(stored.get('ran_on'))

    def _ran_on_place(self, turn_device: Any, turn_sandbox: bool) -> dict[str, Any]:
        """Where a turn runs, from what it resolved: a paired PC, else the
        sandbox, else this device when the install is in a device group (pinned
        or not: a turn always runs on the device executing it), else this
        server. Which group device counts as the server is decided when the
        list is shown (chat_index.shown_ran_on), not here: the row syncs."""
        at = datetime.now(timezone.utc).isoformat()
        if isinstance(turn_device, dict) and turn_device.get('id'):
            return {'kind': 'paired', 'id': str(turn_device['id']),
                    'name': str(turn_device.get('name') or ''), 'at': at}
        if turn_sandbox:
            return {'kind': 'sandbox', 'id': 'sandbox', 'name': 'Sandbox', 'at': at}
        from cognitrix.devices import turns as device_turns

        me = device_turns.this_device()
        if me:
            return {'kind': 'device', 'id': me, 'name': device_turns.name_of(me), 'at': at,
                    **device_turns.traits_of(me)}
        return {'kind': 'server', 'id': '', 'name': '', 'at': at}

    async def set_runs_on(self, device: str | None) -> None:
        """Persist a device choice immediately, independently of turn checkpoints."""
        await type(self).update_one({'id': str(self.id)}, {'runs_on': device})
        self.runs_on = device
        object.__setattr__(self, '_saved_runs_on', device)

    @classmethod
    async def update_one(
        cls,
        conditions: dict[str, Any],
        data: dict[str, Any],
        *,
        bump_updated_at: bool | None = None,
    ) -> int:
        """Update one session row.

        Metadata/choice/background writes do not bump ``updated_at`` by default;
        only updates that mutate ``chat`` (or explicitly set ``bump_updated_at=True``)
        advance ``updated_at`` to canonical UTC.
        """
        from cognitrix.devices import chat_merge
        from cognitrix.sessions import blobs as session_blobs
        from cognitrix.sessions import messages as session_messages
        from cognitrix.sessions.groups import utc_now_naive

        write_data = dict(data)
        should_bump = bump_updated_at if bump_updated_at is not None else ('chat' in write_data)
        if should_bump and 'updated_at' not in write_data:
            write_data['updated_at'] = utc_now_naive()
        if not write_data:
            return 0
        db = cls._db()
        table = cls.table_name()
        where = cls.normalise(conditions, 'params')
        if 'chat' in write_data and conditions.get('id'):
            sid = str(conditions['id'])
            chat_val = list(write_data['chat'] or [])
            if not chat_val or not chat_merge.active():
                write_data['chat'] = []
            else:
                write_data['chat'] = session_blobs.compact_chat_for_storage(chat_val)
            prepared = cls._prepare_data(write_data)
            if not chat_val:
                await session_messages.ensure_table()
                async with session_messages._session_lock(sid):
                    async with db.transaction():
                        await session_messages.sync_messages(sid, [])
                        result = await db.update_one(table, where, prepared)
            else:
                await session_messages.sync_messages(sid, chat_val)
                result = await db.update_one(table, where, prepared)
        else:
            result = await db.update_one(table, where, cls._prepare_data(write_data))
        if conditions.get('id'):
            from cognitrix.sessions import index as chat_index

            await chat_index.refresh(str(conditions['id']), preserve_changed=not should_bump)
        return result

    @classmethod
    async def delete_many(cls, conditions: dict[str, Any], cascade: bool = False):
        from cognitrix.sessions import messages as session_messages

        ids: list[str] = []
        if conditions.get('id') and isinstance(conditions['id'], str):
            ids = [str(conditions['id'])]
        else:
            try:
                rows = await cls.find_columns(conditions, columns=('id',), sort=())
                ids = [str(r['id']) for r in rows if r.get('id')]
            except Exception:
                ids = []
        result = await super().delete_many(conditions, cascade)
        for sid in ids:
            await session_messages.delete_for_session(sid)
        if conditions.get('id'):
            from cognitrix.sessions import index as chat_index

            await chat_index.forget(conditions['id'])
        return result

    @classmethod
    async def load(cls, session_id: str) -> Self:
        """Load an existing session or create a new one if it doesn't exist"""
        session = await cls.get(session_id)
        if not session:
            session = cls()
            await session.save()
        return session

    @classmethod
    async def list_sessions(cls) -> list[Self]:
        return await cls.all()

    @classmethod
    async def delete(cls, session_id: str):
        """Delete a session by id.

        odbms exposes delete() as an instance method, so load the row and
        delete the instance. The previous implementation called cls.delete()
        which recursed infinitely.
        """
        session = await cls.get_metadata(session_id)
        if not session:
            return False
        await Model.delete(session)
        from cognitrix.sessions import index as chat_index
        from cognitrix.sessions import messages as session_messages

        await session_messages.delete_for_session(session_id)
        await chat_index.forget(session_id)
        try:
            # The chat's folder baseline for the changes view (file_changes/snapshots.py).
            from cognitrix.file_changes import snapshots as file_snapshots
            from cognitrix.file_changes.models import FileChange, FileReview
            await asyncio.to_thread(file_snapshots.forget, str(session_id))
            await FileChange.delete_many({'session_id': str(session_id)})
            await FileReview.delete_many({'session_id': str(session_id)})
        except Exception:
            logger.debug('Could not drop the chat folder baseline', exc_info=True)
        return True


    @property
    def last_turn_error(self) -> str | None:
        """Why the most recent turn failed, or None if it produced an answer."""
        return self.__dict__.get('_last_turn_error')

    def update_history(self, message: dict[str, Any] | list[dict[str, Any]]):
        if isinstance(message, list):
            self.chat.extend(message)
        else:
            self.chat.append(message)
        # Nothing is dropped here: a saved chat keeps every message. (It used
        # to keep the last 1,000, so long agent chats lost their beginning for
        # good.) What the model is sent is kept small by compaction instead.

    @property
    async def agent(self):
        from cognitrix.agents.base import Agent
        return await Agent.get(self.agent_id) if self.agent_id else None

    @property
    async def team(self) -> Optional['Team']:
        from cognitrix.teams.base import Team
        return await Team.get(self.team_id) if self.team_id else None



    @classmethod
    async def get_by_agent_id(cls, agent_id: str, user_id: str | None = None) -> Self:
        """Retrieve a session by agent, optionally scoped to a web/API owner.

        Omitting ``user_id`` preserves local CLI behavior. Web callers must
        always pass it, which deliberately ignores legacy ownerless rows.
        """
        agent_id_str = str(agent_id)
        query = {'agent_id': agent_id_str}
        if user_id is not None:
            query['user_id'] = str(user_id)
        session = await cls.find_one(query)
        if not session:
            session = cls(
                agent_id=agent_id_str,
                user_id=str(user_id) if user_id is not None else None,
            )
            await session.save()
        return session


    @classmethod
    async def get_by_task_id(cls, task_id: str) -> list[Self]:
        """Retrieve a session by task_id"""
        return await cls.find({'task_id': task_id}) # type: ignore

    @classmethod
    async def get_by_team_id(cls, team_id: str) -> Self | None:
        """Retrieve a session by team_id"""
        return await cls.find_one({'team_id': str(team_id)})

    def _compaction_plan(self, agent: 'Agent') -> tuple[Any, int, list[dict[str, Any]]] | None:
        """What end-of-turn compaction would fold, or None when history is
        still under the budget: (llm, how many entries, summarizer prompt)."""
        from cognitrix.sessions import compaction

        return compaction.compaction_plan(self, agent)

    @staticmethod
    async def _summarize_history(llm: Any, prompt: list[dict[str, Any]]) -> str:
        from cognitrix.sessions import compaction

        return await compaction.summarize_history(llm, prompt)

    def _fold_history(self, fold_count: int, fingerprint: str, summary: str) -> bool:
        """Put ``summary`` in place of the first ``fold_count`` entries, if
        they are still the ones it summarizes."""
        from cognitrix.sessions import compaction

        return compaction.fold_history(self, fold_count, fingerprint, summary)

    async def _maybe_compact(self, agent: 'Agent'):
        """Fold the oldest turns into a summary once history nears the budget."""
        from cognitrix.sessions import compaction

        await compaction.maybe_compact(self, agent)

    def _compact_later(self, agent: 'Agent') -> None:
        """End-of-turn compaction without holding the turn open."""
        from cognitrix.sessions import compaction

        compaction.compact_later(self, agent)

    async def _take_compaction(
        self,
        agent: Optional['Agent'] = None,
        *,
        llm: Any = None,
        now: float | None = None,
    ) -> bool:
        """Fold in a ready summary (loading from DB on restart) unless a warm
        provider prompt cache defers it under the hard context ceiling."""
        from cognitrix.sessions import compaction

        return await compaction.take_compaction(self, agent=agent, llm=llm, now=now)

    async def _maybe_compact_turn(self, agent: 'Agent') -> bool:
        """Fold the older tool rounds of the running turn into a progress summary.

        Runs between tool rounds, so a long task keeps going instead of
        outgrowing the model's window. Nothing is deleted: folded messages
        are marked ``folded`` (the chat UI still shows them, the prompt
        skips them) and a ``progress_summary`` message takes their place in
        the prompt. If the summarizer fails, nothing changes and the prompt
        builder falls back to shortening old results (fit_current_turn).
        """
        from cognitrix.providers.base import effective_turn_llm, output_token_limit
        from cognitrix.utils.tokens import estimate_tokens

        llm = effective_turn_llm(agent.llm)
        live = [(i, m) for i, m in enumerate(self.chat) if not m.get('folded')]
        start = None
        for k in range(len(live) - 1, -1, -1):
            m = live[k][1]
            if str(m.get('role', '')).lower() == 'user' and m.get('type', 'text') in ('text', 'summary'):
                start = k
                break
        if start is None:
            return False
        turn = live[start:]
        trigger = _compact_trigger(llm, TURN_COMPACT_THRESHOLD)
        if _has_compact_window(llm):
            # 400k mode: the target is the whole next request, so earlier
            # turns (as the prompt sends them) count along with this one.
            size = _prompt_history_tokens(self.chat)
        else:
            size = estimate_tokens([m for _, m in turn])
        if size <= trigger:
            return False

        earlier_summaries: list[tuple[int, dict[str, Any]]] = []
        rounds: list[list[tuple[int, dict[str, Any]]]] = []
        for i, m in turn[1:]:
            if m.get('type') == 'progress_summary':
                earlier_summaries.append((i, m))
            elif str(m.get('role', '')).lower() == 'assistant' and m.get('tool_calls'):
                rounds.append([(i, m)])
            elif rounds:
                rounds[-1].append((i, m))
        if len(rounds) <= TURN_KEEP_ROUNDS:
            return False
        fold = rounds[:-TURN_KEEP_ROUNDS]
        if _has_compact_window(llm) and (
            estimate_tokens([m for rnd in fold for _, m in rnd]) < trigger * TURN_MIN_FOLD_SHARE
        ):
            return False

        # The summarizer's own input has to fit the window too. When the
        # folded rounds are bigger than that, they are summarized in pieces,
        # each piece carrying the summary so far forward, so nothing in the
        # middle is skipped.
        budget = max(2000, llm.get_context_window() - output_token_limit(llm) - 2000)
        cap = int(min(budget * 0.7, 120_000) * 4)

        def clip(text: str, limit: int) -> str:
            if len(text) <= limit:
                return text
            half = limit // 2
            return text[:half] + f"\n[... {len(text) - limit} chars left out ...]\n" + text[-half:]

        lines: list[str] = []
        for rnd in fold:
            for _, m in rnd:
                content = str(m.get('content') or '')
                if m.get('tool_calls'):
                    calls = '; '.join(
                        f"{tc.get('name')}({json.dumps(tc.get('arguments'), default=str)[:300]})"
                        for tc in m['tool_calls'] if isinstance(tc, dict)
                    )
                    lines.append(f"assistant: {content[:2000]} [called {calls}]".replace(':  [', ': ['))
                elif str(m.get('role', '')).lower() == 'tool':
                    lines.append(f"tool result: {clip(content, cap // 2)}")
                elif m.get('type') == 'steer':
                    lines.append(f"the user, mid-task: {content[:2000]}")
                elif content.strip():
                    lines.append(f"{m.get('role', '')}: {content[:2000]}")
        pieces: list[str] = []
        current = ''
        for line in lines:
            if current and len(current) + len(line) + 1 > cap:
                pieces.append(current)
                current = ''
            current = f"{current}\n{line}" if current else line
        if current:
            pieces.append(current)

        request = str(turn[0][1].get('content') or '')[:4000]
        summary = '\n\n'.join(str(m.get('content') or '') for _, m in earlier_summaries)
        for piece in pieces:
            earlier = f"Progress summary so far:\n{summary}\n\n" if summary else ''
            prompt = [
                {'role': 'system', 'content': _PROGRESS_SUMMARY_PROMPT},
                {'role': 'user', 'content': (
                    f"The request:\n{request}\n\n{earlier}"
                    f"Work done since then:\n{piece}\n\n"
                    "Write the updated progress summary, covering all of the above."
                )},
            ]
            from cognitrix.usage import chat as chat_usage
            with chat_usage.side_call():
                resp = await llm(prompt, stream=False)
            text = ''
            if resp and not getattr(resp, 'error', None):
                text = (resp.llm_response or '').strip()
            if not text:
                logger.warning("Turn compaction skipped: summarizer returned no summary")
                return False
            summary = text

        for i, m in [*earlier_summaries, *(item for rnd in fold for item in rnd)]:
            # The person's own mid-task messages stay word for word.
            if m.get('type') == 'steer':
                continue
            self.chat[i] = {**m, 'folded': True}
        insert_at = rounds[-TURN_KEEP_ROUNDS][0][0]
        self.chat.insert(insert_at, {
            'role': 'user',
            'type': 'progress_summary',
            'content': (
                '[Progress so far on this request. Earlier tool calls were summarized '
                'to save room; their full results are no longer visible to you.]\n' + summary
            ),
        })
        logger.info("Compacted the running turn: folded %s tool rounds into a summary", len(fold))
        return True

    async def __call__(self, message: str | dict, agent: 'Agent', *args: Any, **kwargs: Any):
        # The action reviewer reads what this turn was asked to do.
        from cognitrix import usage
        from cognitrix.memory import guard as memory_guard
        from cognitrix.safety.action_reviewer import _goal_text, turn_goal
        from cognitrix.sessions.resume import ContinueTurn

        # A turn picked up after a restart has no new message: its goal is
        # still the request it was answering (sessions/resume.py).
        token = turn_goal.set(_goal_text(message.goal if isinstance(message, ContinueTurn) else message))
        # Memory saves after reading web or app content need the person's OK.
        guard_token = memory_guard.start_turn()
        # A page sent from a linked browser is outside content too, though no tool read it.
        from cognitrix import browser as browser_pages
        if browser_pages.has_page(message):
            memory_guard.note_source(browser_pages.SOURCE)
        # Model calls in this turn count toward this person's usage totals.
        owner = self.user_id or getattr(kwargs.get('tool_context'), 'user_id', None)
        usage_token = usage.set_owner(owner, getattr(agent, 'id', None))
        # ...and toward this chat's own token counts (side panel).
        from cognitrix.usage import chat as chat_usage
        sink_token = usage.set_sink(chat_usage.turn_sink(self, getattr(agent, 'llm', None), usage.current_sink()))
        # A chat or task in a project: its instructions, knowledge, memories
        # and computer apply to everything this turn does (projects/context.py).
        from cognitrix.projects import context as project_context
        try:
            turn_project = await project_context.for_session(self, owner)
        except Exception:
            logger.debug('Could not load the chat project', exc_info=True)
            turn_project = None
        project_token = project_context.set_project(turn_project)
        # A chat another chat started works in that chat's sandbox work folder
        # (common/sandbox_work.py work_identity). Left as it is otherwise: a
        # worker that runs inside its lead's own turn keeps the lead's.
        from cognitrix.common import sandbox_work as _sandbox_work
        _started = getattr(self, 'started_by', None) or {}
        _work_as = str(_started.get('work_as') or '') if isinstance(_started, dict) else ''
        work_token = _sandbox_work.set_work_as(_work_as) if _work_as else None
        live_token = live_session.set(self)
        # This turn's computer actions, timed (computer/timing.py).
        from cognitrix.computer import timing as computer_timing
        computer_timing_token = computer_timing.start_turn()
        # A model switch made during the turn (the chat's model, Switch Model)
        # ends with it: the next turn reads the chat's model again.
        from cognitrix.providers.base import turn_llm_override
        override_token = turn_llm_override.set(turn_llm_override.get())
        try:
            from cognitrix.safety.caller_limits import of_turn as _caller_limit
            limit = _caller_limit(kwargs.get('tool_context'))
            run = self._steering_run()
            if run is not None:
                run.caller_limit = limit
            if limit and not self.caller_limit:
                self.caller_limit = limit  # saved with the chat at its checkpoints
        except Exception:
            logger.debug('Could not read the turn caller limit', exc_info=True)
        from cognitrix.devices import turns as device_turns
        try:
            async with device_turns.hold(self):
                _compacts = kwargs.get('compact_history')
                if _compacts is None:
                    _compacts = kwargs.get('persist_history')
                if _compacts is None:
                    _compacts = kwargs.get('save_history', True)
                if _compacts:
                    try:
                        await self._take_compaction(agent)
                    except Exception:
                        logger.exception('Could not fold in the history summary')
                return await self._run_turn(message, agent, *args, **kwargs)
        finally:
            # This turn's screen video, if it had one, stops and is saved (computer/run_video.py).
            from cognitrix.computer import run_video
            run_video.end_chat(self.id)
            await self._keep_sandbox_switch()
            turn_llm_override.reset(override_token)
            self.__dict__.pop('_chat_model_pinned_at', None)
            live_session.reset(live_token)
            computer_timing.end_turn(computer_timing_token)
            if work_token is not None:
                _sandbox_work.reset_work_as(work_token)
            project_context.reset(project_token)
            usage.reset_sink(sink_token)
            usage.reset_owner(usage_token)
            memory_guard.end_turn(guard_token)
            turn_goal.reset(token)

    async def _run_turn(self, message: str|dict, agent: 'Agent', interface: Literal['cli', 'task', 'web', 'ws', 'compat'] = 'cli', stream: bool = False, output: Callable = print, wsquery: dict[str, str] | None= None, save_history: bool = True, attachments: dict[str, Any] | None = None, tool_context=None, record_history: bool | None = None, persist_history: bool | None = None, compact_history: bool | None = None, emit_gists: bool | None = None, ui_stream: bool = False):

        # ``ui_stream`` is an explicit opt-in from interactive chat surfaces that
        # render ``cognitrix-ui`` blocks (StreamingMessage + VdomHost). Many
        # non-rendering callers also pass ``interface='web'``, so the interface
        # alone never turns on the Phase 2 prompt hint.
        # ``save_history`` remains the compatibility umbrella.  Task execution
        # records the assistant/tool protocol in memory while independently
        # disabling database writes and chat compaction.
        if record_history is None:
            record_history = save_history
        if persist_history is None:
            persist_history = save_history
        if compact_history is None:
            compact_history = persist_history
        tool_context = self._own_computer_context(agent, tool_context)
        # The chat's model, before anything sized to it (compaction, budgets).
        try:
            from cognitrix.providers import chat_model as _chat_model
            _chat_model.follow(self, agent, mid_turn=False)
        except Exception:
            logger.debug('Could not follow the chat model', exc_info=True)

        # Add timing for turn duration
        turn_start_time = time.monotonic()
        # Wall clock, for finding the files this turn makes (produced_files).
        turn_wall_start = time.time()
        self.__dict__['_last_turn_error'] = None
        self.__dict__['_empty_nudged'] = False
        self.__dict__['last_service_tier'] = None
        self.__dict__['last_timing'] = None

        # Every agent can invoke skills: ensure the load_skill meta-tool is present
        # for this turn. UI/API-created agents only carry their configured tools,
        # so a `/skill` chat message would otherwise have nothing to load it.
        if interface != 'task':
            try:
                if not any(str(getattr(t, 'name', '')).lower() == 'load skill' for t in agent.tools):
                    from cognitrix.tools.base import ToolManager
                    _skill_tool = ToolManager.get_by_name('load_skill')
                    if _skill_tool:
                        agent.tools.append(_skill_tool)
            except Exception:
                pass

        # Request Folder lets the agent ask (with approval) for more folders.
        # Like Ask User it's added per turn, not stored on the agent.
        if interface in ('web', 'ws', 'task') and getattr(agent, 'can_request_folders', True):
            try:
                if not any(str(getattr(t, 'name', '')).lower() == 'request folder' for t in agent.tools):
                    from cognitrix.tools.base import ToolManager
                    folder_tool = ToolManager.get_by_name('request_folder')
                    if folder_tool:
                        agent = agent.model_copy(update={'tools': [*agent.tools, folder_tool]})
            except Exception:
                logger.debug('Request Folder tool unavailable', exc_info=True)

        # Request Access lets the agent ask the person for a tool or connected
        # app it doesn't have; what they allowed in this chat comes back on
        # every turn. Always a copy, so a grant mid-turn changes only this turn.
        if interface in ('web', 'ws', 'task'):
            try:
                from cognitrix.tools import access as _access

                agent = _access.chat_grants(
                    agent, getattr(self, 'granted_access', None),
                    request_tool=bool(getattr(agent, 'can_request_access', True))
                    and getattr(agent.llm, 'supports_tool_use', True),
                )
            except Exception:
                logger.debug('Request Access unavailable', exc_info=True)

        # Ask User is a transport capability, not persisted agent
        # configuration. Attach it lazily to every direct web-chat turn so
        # existing Assistants gain the capability without a database migration.
        if interface == 'web':
            try:
                if not any(str(getattr(t, 'name', '')).lower() == 'ask user' for t in agent.tools):
                    from cognitrix.tools.base import ToolManager
                    question_tool = ToolManager.get_by_name('ask_user')
                    if question_tool:
                        agent = agent.model_copy(update={
                            'tools': [*agent.tools, question_tool],
                        })
            except Exception:
                pass

        # Task triggers (Add, List, Update, Delete Task Trigger): every agent
        # that can manage tasks gets them, in any chat, chat app, email or CLI turn.
        try:
            from cognitrix.tools.triggers import with_trigger_tools

            agent = with_trigger_tools(agent)
        except Exception:
            logger.debug('Trigger tools unavailable', exc_info=True)

        # Switch Model: every agent can move its chat up to a stronger model
        # for hard work or down to a cheaper one, like the chat box picker.
        # Not for a chat on a public link (the visitor's chat runs on the
        # owner's keys at the model the owner set).
        # Nor for a turn that must stay on its model (an Arena contender).
        from cognitrix.providers.chat_model import fixed as _fixed_model
        if getattr(getattr(agent, 'llm', None), 'supports_tool_use', False) and not getattr(self, 'public_link_id', None) \
                and not _fixed_model.get():
            try:
                from cognitrix.safety.permissions import is_denied
                from cognitrix.tools.base import ToolManager

                if not any(str(getattr(t, 'name', '')).lower() == 'switch model' for t in agent.tools) \
                        and not is_denied(agent, 'Switch Model'):
                    switch_tool = ToolManager.get_by_name('switch_model')
                    if switch_tool:
                        agent = agent.model_copy(update={'tools': [*agent.tools, switch_tool]})
            except Exception:
                logger.debug('Switch Model tool unavailable', exc_info=True)

        # Run independent turn-setup lookups concurrently, then apply their
        # tools and ContextVar updates in the exact original order on this task.
        owner = self.user_id or getattr(tool_context, 'user_id', None)
        supports_tools = getattr(getattr(agent, 'llm', None), 'supports_tool_use', True)
        incognito = bool(getattr(self, 'incognito', False))
        restricted = bool(getattr(tool_context, 'restricted', False))
        agent_tools = getattr(agent, 'tools', None) or ()
        try:
            from cognitrix.board.service import board_note_ctx

            board_note_ctx.set('')
        except Exception:
            pass

        wants_memory_tools = bool(interface in ('web', 'ws') and owner and not self.task_id)
        wants_payment_tools = bool(interface in ('web', 'ws', 'task') and owner and supports_tools)
        wants_mail_tools = bool(
            interface in ('web', 'ws', 'task') and owner and supports_tools
            and not any(str(getattr(t, 'name', '')).lower() == 'send email' for t in agent_tools)
        )
        wants_swarm_tools = bool(
            interface in ('web', 'ws') and owner and not self.task_id and not self.group_chat
            and not incognito and supports_tools
        )
        is_swarm_worker = bool((self.started_by or {}).get('swarm_id'))
        wants_board_tools = bool(
            interface in ('web', 'ws', 'task') and owner and not incognito
            and not getattr(self, 'public_link_id', None) and supports_tools and not restricted
        )
        wants_chat_device = bool(
            self.computer and interface in ('web', 'ws', 'task') and not restricted
            and not getattr(tool_context, 'sandbox', False)
        )
        wants_device_view = bool(
            not wants_chat_device and getattr(tool_context, 'device', None)
            and not getattr(tool_context, 'device_host', False)
        )
        has_window_tools = bool(
            {str(getattr(t, 'name', '')).lower().replace('_', ' ') for t in agent_tools} & _WINDOW_TOOL_NAMES
        )
        wants_browser_offer = bool(
            interface in ('web', 'ws', 'task') and not restricted
            and not getattr(tool_context, 'browser', None) and has_window_tools
        )
        _rp = None
        _rp_err: Exception | None = None
        if interface in ('web', 'ws', 'task') and not restricted:
            try:
                from cognitrix.projects.context import get as _repo_project
                _rp = _repo_project()
            except Exception as exc:
                _rp_err = exc
        _repo_owner = getattr(tool_context, 'user_id', None) if tool_context is not None else self.user_id
        wants_repo_token = bool(
            _rp is not None and getattr(_rp, 'repos', None) and _repo_owner
            and str(_repo_owner) == str(getattr(_rp, 'user_id', ''))
        )

        async def _lookup_swarm_rules():
            # The Swarm-on note lists only models the person's provider rules allow.
            from cognitrix.swarms import service as swarms_service
            from cognitrix.tools.swarm import load_swarm_rules, swarm_requested, swarm_rules

            rules_user = str(self.user_id or '')
            if owner and rules_user == str(owner):
                if not swarm_requested.get():
                    return False, swarm_rules.get()
                settings = await _load_turn_swarm_settings(rules_user)
                return True, swarms_service.provider_rules(settings)
            before = swarm_rules.get()
            await load_swarm_rules(rules_user)
            after = swarm_rules.get()
            return (after is not before), after

        async def _lookup_memory_settings():
            from cognitrix.memory.saved import get_settings

            return await get_settings(str(owner))

        async def _lookup_payments():
            from cognitrix.payments.service import agent_may_ask

            return await agent_may_ask(str(owner), str(getattr(agent, 'id', '') or ''))

        async def _lookup_mail():
            from cognitrix.tools.agent_mail import agent_has_address

            return await agent_has_address(str(owner), str(agent.id))

        async def _lookup_swarm_category():
            from cognitrix.tools.swarm import SWARM_TOOL_CATEGORY

            if getattr(agent, 'can_create_sub_agents', True) is not False or (
                    _team_on(self) and await _team_ready()):
                # Project team is on for this chat (by default, or by the person),
                # and its project still has a team (two agents or more).
                if (await _load_turn_swarm_settings(str(owner))).enabled:
                    return SWARM_TOOL_CATEGORY
            return None

        async def _lookup_board():
            from cognitrix.safety.permissions import guest_run

            if guest_run.get():
                return False, ''
            return await self._board_turn_data(agent, str(owner), tool_context)

        async def _lookup_personal_skills():
            from cognitrix.safety.permissions import guest_run
            from cognitrix.skills import personal

            # Not for a guest: someone else asking in a shared channel.
            return [] if guest_run.get() else await personal.summaries(str(owner))

        async def _lookup_computer():
            dev_user = getattr(tool_context, 'user_id', None) or self.user_id
            device = None
            browser = None
            browsers = None
            browsers_err: Exception | None = None
            if wants_chat_device:
                try:
                    from cognitrix.computer.paired.turn import chat_device
                    device = await chat_device(self, dev_user)
                except Exception:
                    logger.debug('Could not load the paired PC', exc_info=True)
            elif wants_device_view:
                # A helper agent of a chat on a paired PC: it looks at that PC, or
                # works there like its caller when the caller shared it (Call
                # Agent's share_folders). The PC's own folders and powers still apply.
                try:
                    from cognitrix.computer.paired.turn import device_view
                    device = await device_view(
                        dev_user, tool_context.device,
                        read_only=bool(getattr(tool_context, 'device_read_only', False)))
                except Exception:
                    logger.debug('Could not load the paired PC', exc_info=True)
            if device:
                try:
                    # The AGENTS.md in the PC's first shared folder, read there.
                    from cognitrix.common.agents_md import pc_instructions
                    device = {**device, 'agents_md': await pc_instructions(device)}
                except Exception:
                    logger.debug('Could not read AGENTS.md on the PC', exc_info=True)
            elif wants_chat_device:
                try:
                    from cognitrix.browser import act as _browser_act
                    browser = await _browser_act.chat_browser(self, dev_user)
                except Exception:
                    logger.debug('Could not load the linked browser', exc_info=True)
                    browser = None
            if browser is None and device is None and wants_browser_offer:
                try:
                    from cognitrix.browser import act as _browser_act
                    browsers = await _browser_act.usable_browsers(dev_user)
                except Exception as exc:
                    browsers_err = exc
            return device, browser, browsers, browsers_err

        async def _lookup_repo_token():
            from cognitrix.projects.repos import prime_token

            return await prime_token(_rp.user_id)

        setup_tasks: dict[str, Any] = {'swarm_rules': _lookup_swarm_rules()}
        if wants_memory_tools:
            setup_tasks['memory_settings'] = _lookup_memory_settings()
        if wants_payment_tools:
            setup_tasks['payments'] = _lookup_payments()
        if wants_mail_tools:
            setup_tasks['mail'] = _lookup_mail()
        if wants_swarm_tools and not is_swarm_worker:
            setup_tasks['swarm_category'] = _lookup_swarm_category()
        if wants_board_tools:
            setup_tasks['board'] = _lookup_board()
        if owner:
            setup_tasks['personal_skills'] = _lookup_personal_skills()
        if wants_chat_device or wants_device_view or wants_browser_offer:
            setup_tasks['computer'] = _lookup_computer()
        if wants_repo_token:
            setup_tasks['repo_token'] = _lookup_repo_token()

        swarm_settings_cache: dict[str, asyncio.Task[Any]] = {}
        swarm_settings_tok = _turn_swarm_settings.set(swarm_settings_cache)
        try:
            setup_results = await _gather_named(setup_tasks)
        except BaseException:
            for t in swarm_settings_cache.values():
                if not t.done():
                    t.cancel()
            raise
        finally:
            _turn_swarm_settings.reset(swarm_settings_tok)

        swarm_rules_res = setup_results['swarm_rules']
        if isinstance(swarm_rules_res, Exception):
            logger.debug('Could not load the swarm provider rules', exc_info=swarm_rules_res)
        elif swarm_rules_res[0]:
            try:
                from cognitrix.tools.swarm import swarm_rules

                swarm_rules.set(swarm_rules_res[1])
            except Exception:
                logger.debug('Could not load the swarm provider rules', exc_info=True)

        # Memory (save, update, forget what the agent remembers about the
        # person) and Search Chats / Read Chat (look through past chats) are
        # added per turn for signed-in chats while their switches are on, and
        # never in an incognito chat.
        if wants_memory_tools:
            mem_res = setup_results['memory_settings']
            if isinstance(mem_res, Exception):
                logger.debug('Memory tools unavailable', exc_info=mem_res)
            else:
                try:
                    from cognitrix.tools.base import ToolManager

                    settings = mem_res
                    wanted = {
                        'memory': settings.enabled and not incognito,
                        'search chats': settings.history_enabled and not incognito,
                        'read chat': settings.history_enabled and not incognito,
                        # Come back to this chat later (cognitrix/assistant/followups.py).
                        'follow up later': not incognito and supports_tools,
                    }
                    tools = [t for t in agent.tools
                             if wanted.get(str(getattr(t, 'name', '')).lower(), True)]
                    names = {str(getattr(t, 'name', '')).lower() for t in tools}
                    for name, on in wanted.items():
                        if on and name not in names:
                            extra = ToolManager.get_by_name(name.replace(' ', '_'))
                            if extra:
                                tools.append(extra)
                    if len(tools) != len(agent.tools) or any(a is not b for a, b in zip(tools, agent.tools, strict=False)):
                        agent = agent.model_copy(update={'tools': tools})
                except Exception:
                    logger.debug('Memory tools unavailable', exc_info=True)

        # Artifacts: pages the agent publishes beside the chat (Publish
        # Artifact, Read Artifact, Artifact Comments). Signed-in turns only:
        # a page belongs to a person. Tool-less models don't get them.
        if interface in ('web', 'ws', 'task') and owner and supports_tools:
            try:
                from cognitrix.tools.artifact_pages import ARTIFACT_TOOL_CATEGORY
                from cognitrix.tools.base import ToolManager
                from cognitrix.tools.hosted_apps import APP_TOOL_CATEGORY

                names = {str(getattr(t, 'name', '')).lower() for t in agent.tools}
                # Apps (Publish App, App Status) ride along with artifacts.
                extra = [t for category in (ARTIFACT_TOOL_CATEGORY, APP_TOOL_CATEGORY)
                         for t in ToolManager.get_tools_by_category(category)
                         if t.name.lower() not in names]
                if extra:
                    agent = agent.model_copy(update={'tools': [*agent.tools, *extra]})
            except Exception:
                logger.debug('Artifact tools unavailable', exc_info=True)

        # Live calls (cognitrix/meetings/live.py): Join Meeting and friends,
        # while the agents' sandboxed computer is on (the call runs in its browser).
        # Searching and reading past meetings works without it.
        if interface in ('web', 'ws', 'task') and owner and supports_tools:
            try:
                from cognitrix.computer.sandbox.client import sandbox_mode
                from cognitrix.tools.base import ToolManager
                from cognitrix.tools.meetings import MEETING_TOOL_CATEGORY, OFFLINE_MEETING_TOOL_NAMES

                computer_on = bool(sandbox_mode())
                names = {str(getattr(t, 'name', '')).lower() for t in agent.tools}
                extra = [t for t in ToolManager.get_tools_by_category(MEETING_TOOL_CATEGORY)
                         if t.name.lower() not in names
                         and (computer_on or t.name.lower().replace(' ', '_') in OFFLINE_MEETING_TOOL_NAMES)]
                if extra:
                    agent = agent.model_copy(update={'tools': [*agent.tools, *extra]})
            except Exception:
                logger.debug('Meeting tools unavailable', exc_info=True)

        # Payments (cognitrix/payments): Request Payment, Pay and Cancel
        # Payment, only when the person turned payments on and allows this agent.
        if wants_payment_tools:
            pay_res = setup_results['payments']
            if isinstance(pay_res, Exception):
                logger.debug('Payment tools unavailable', exc_info=pay_res)
            elif pay_res:
                try:
                    from cognitrix.tools.base import ToolManager
                    from cognitrix.tools.payments import PAYMENT_TOOL_CATEGORY

                    names = {str(getattr(t, 'name', '')).lower() for t in agent.tools}
                    extra = [t for t in ToolManager.get_tools_by_category(PAYMENT_TOOL_CATEGORY)
                             if t.name.lower() not in names]
                    if extra:
                        agent = agent.model_copy(update={'tools': [*agent.tools, *extra]})
                except Exception:
                    logger.debug('Payment tools unavailable', exc_info=True)

        # Show Card: numbers, a table, a chart and buttons drawn in the chat
        # (cognitrix/cards). Any chat or task run with a tool-capable model.
        if interface in ('web', 'ws', 'task') and supports_tools:
            try:
                from cognitrix.tools.base import ToolManager

                if not any(str(getattr(t, 'name', '')).lower() == 'show card' for t in agent.tools):
                    card_tool = ToolManager.get_by_name('show_card')
                    if card_tool:
                        agent = agent.model_copy(update={'tools': [*agent.tools, card_tool]})
            except Exception:
                logger.debug('Show Card tool unavailable', exc_info=True)
        # Set Theme lets an agent change the app's colours for the person
        # (cognitrix/tools/theme.py); the chat shows each change with Undo.
        if interface in ('web', 'ws') and owner and not self.task_id and supports_tools:
            try:
                if not any(str(getattr(t, 'name', '')).lower() == 'set theme' for t in agent.tools):
                    from cognitrix.tools.base import ToolManager
                    theme_tool = ToolManager.get_by_name('set_theme')
                    if theme_tool:
                        agent = agent.model_copy(update={'tools': [*agent.tools, theme_tool]})
            except Exception:
                logger.debug('Set Theme tool unavailable', exc_info=True)

        # Send Email: an agent with its own email address (agent email,
        # cognitrix/agent_email) can write from it. Asks before each send.
        if wants_mail_tools:
            mail_res = setup_results['mail']
            if isinstance(mail_res, Exception):
                logger.debug('Send Email tool unavailable', exc_info=mail_res)
            elif mail_res:
                try:
                    if not any(str(getattr(t, 'name', '')).lower() == 'send email' for t in agent.tools):
                        from cognitrix.tools.base import ToolManager
                        mail_tool = ToolManager.get_by_name('send_email')
                        if mail_tool:
                            agent = agent.model_copy(update={'tools': [*agent.tools, mail_tool]})
                except Exception:
                    logger.debug('Send Email tool unavailable', exc_info=True)

        # Swarms (cognitrix/swarms): a chat's agent can start workers with
        # Spawn Workers and steer them with Swarm; a worker's own chat gets
        # Swarm Team instead. Added per turn, not stored on the agent.
        if wants_swarm_tools:
            try:
                from cognitrix.tools.base import ToolManager
                from cognitrix.tools.swarm import SWARM_WORKER_TOOL_CATEGORY

                category = None
                if is_swarm_worker:
                    category = SWARM_WORKER_TOOL_CATEGORY
                else:
                    swarm_res = setup_results['swarm_category']
                    if isinstance(swarm_res, Exception):
                        logger.debug('Swarm tools unavailable', exc_info=swarm_res)
                    else:
                        category = swarm_res
                if category:
                    names = {str(getattr(t, 'name', '')).lower() for t in agent.tools}
                    extra = [t for t in ToolManager.get_tools_by_category(category)
                             if t.name.lower() not in names]
                    if extra:
                        agent = agent.model_copy(update={'tools': [*agent.tools, *extra]})
            except Exception:
                logger.debug('Swarm tools unavailable', exc_info=True)

        # Agents editing one folder together (cognitrix/common/file_turns.py)
        # hand a file over with Done With Files as soon as they are finished.
        try:
            from cognitrix.common import file_turns

            if file_turns.current.get() is not None:
                from cognitrix.tools.base import ToolManager
                from cognitrix.tools.swarm import FILE_TURNS_TOOL_CATEGORY

                names = {str(getattr(t, 'name', '')).lower() for t in agent.tools}
                extra = [t for t in ToolManager.get_tools_by_category(FILE_TURNS_TOOL_CATEGORY)
                         if t.name.lower() not in names]
                if extra:
                    agent = agent.model_copy(update={'tools': [*agent.tools, *extra]})
        except Exception:
            logger.debug('Done With Files tool unavailable', exc_info=True)

        # The message board (cognitrix/board): the Board tool, and a short
        # note of what's on the board for this agent at the start of the turn.
        if wants_board_tools:
            board_res = setup_results['board']
            if isinstance(board_res, Exception):
                logger.debug('Message board unavailable', exc_info=board_res)
            else:
                try:
                    board_enabled, board_note = board_res
                    if board_enabled:
                        from cognitrix.board import service as board
                        from cognitrix.tools.base import ToolManager

                        if not any(str(getattr(t, 'name', '')).lower() == 'board' for t in agent.tools):
                            board_tool = ToolManager.get_by_name('board')
                            if board_tool:
                                agent = agent.model_copy(update={'tools': [*agent.tools, board_tool]})
                        board.board_note_ctx.set(board_note)
                except Exception:
                    logger.debug('Message board unavailable', exc_info=True)

        # Propose Skill lets an agent suggest saving how it did a job; the
        # person reviews the draft before it is used (skills/drafts.py).
        if interface in ('web', 'ws') and owner and not self.task_id and not incognito:
            try:
                if not any(str(getattr(t, 'name', '')).lower() == 'propose skill' for t in agent.tools):
                    from cognitrix.tools.base import ToolManager
                    draft_tool = ToolManager.get_by_name('propose_skill')
                    if draft_tool:
                        agent = agent.model_copy(update={'tools': [*agent.tools, draft_tool]})
            except Exception:
                logger.debug('Propose Skill tool unavailable', exc_info=True)

        # The person's own skills are listed next to the shared ones in the
        # system prompt for this turn (skills/personal.py).
        if owner:
            skills_res = setup_results['personal_skills']
            if isinstance(skills_res, Exception):
                logger.debug('Personal skills unavailable', exc_info=skills_res)
            else:
                try:
                    from cognitrix.skills import personal

                    personal.personal_skills_ctx.set(skills_res)
                except Exception:
                    logger.debug('Personal skills unavailable', exc_info=True)

        # Search Knowledge is offered only to agents that were given at least
        # one document collection (their own, or their project's).
        try:
            from cognitrix.projects.context import get as _turn_project
            from cognitrix.projects.context import knowledge_for
            if _turn_project() is not None:
                merged = knowledge_for(agent)
                if merged != list(getattr(agent, 'knowledge', None) or []):
                    agent = agent.model_copy(update={'knowledge': merged})
            if getattr(agent, 'knowledge', None):
                from cognitrix.tools.base import ToolManager

                names = {str(getattr(t, 'name', '')).lower() for t in agent.tools}
                extra = [tool for tool in (ToolManager.get_by_name(n) for n in ('search_knowledge', 'learn_from_website'))
                         if tool and tool.name.lower() not in names]
                if extra:
                    agent = agent.model_copy(update={'tools': [*agent.tools, *extra]})
        except Exception:
            logger.debug('Search Knowledge tool unavailable', exc_info=True)

        # Run in sandbox: the shell and file tools work in the sandboxed
        # computer, so the turn gets them (and the sandbox-only tools) even
        # when the agent doesn't have them; nothing there reaches this machine.
        # A paired PC picked for this chat (the computer chip): the shell and
        # file tools run there instead, so the sandbox sits this turn out.
        comp_res = setup_results.get('computer', (None, None, None, None))
        if isinstance(comp_res, Exception):
            logger.debug('Could not load the turn computer', exc_info=comp_res)
            turn_device, turn_browser, offer_browsers, offer_browsers_err = None, None, None, None
        else:
            turn_device, turn_browser, offer_browsers, offer_browsers_err = comp_res
        # The person's linked browser picked for this chat: the window tools
        # work in its tabs (cognitrix/browser/act.py). Everything else stays
        # where it is, so the sandbox carries on as usual. A task run whose task was
        # given the browser works there too, on the sites the browser always allows.
        browser_turn = ''
        browser_work_id = ''
        if turn_browser:
            try:
                import uuid as _uuid
                from cognitrix.browser import act as _browser_act
                from cognitrix.tools.base import ToolManager
                have = {str(getattr(t, 'name', '')).lower() for t in agent.tools}
                extra = [t for t in (ToolManager.get_by_name(n) for n in _browser_act.tool_keys())
                         if t is not None and t.name.lower() not in have]
                if extra:
                    agent = agent.model_copy(update={'tools': [*agent.tools, *extra]})
                browser_work_id = (
                    _browser_act.work_id(self) or _browser_act.work_id(tool_context) or _uuid.uuid4().hex
                )
                browser_turn = _browser_act.begin_turn(
                    browser_work_id, turn_browser['id'], getattr(agent, 'name', ''),
                    _browser_act.chat_sites(getattr(self, 'granted_access', None)))
            except Exception:
                logger.debug('Could not load the linked browser', exc_info=True)
                turn_browser = None
                browser_work_id = ''
        turn_sandbox = False if turn_device else self._turn_sandbox(agent, interface, tool_context)
        from cognitrix.sessions.resume import ContinueTurn

        continuing = isinstance(message, ContinueTurn)
        continue_images: tuple[str, ...] = tuple(
            img for img in (getattr(message, 'images', ()) if continuing else ())
            if isinstance(img, str) and img.strip().startswith('data:image/')
        )
        needs_ran_on = bool(persist_history and getattr(self, 'id', None))
        ran_on_place = self._ran_on_place(turn_device, turn_sandbox) if needs_ran_on else None
        if needs_ran_on and record_history and not continuing and attachments and callable(attachments.get('_on_adopted')):
            # Where this turn runs, persisted before attachment adoption calls self.save().
            try:
                await self.set_ran_on(ran_on_place)
            except Exception:
                logger.debug('Could not record where the turn runs', exc_info=True)
            needs_ran_on = False
        sandbox_for_prompt: Any = (
            (agent.id, getattr(tool_context, 'user_id', None) or self.user_id) if turn_sandbox else None)
        if turn_device:
            sandbox_for_prompt = {'device': turn_device}
            try:
                from cognitrix.computer.paired.turn import tools_for
                from cognitrix.tools.base import ToolManager
                have = {str(getattr(t, 'name', '')).lower() for t in agent.tools}
                extra = [t for t in (ToolManager.get_by_name(n) for n in tools_for(turn_device))
                         if t is not None and t.name.lower() not in have]
                if extra:
                    agent = agent.model_copy(update={'tools': [*agent.tools, *extra]})
            except Exception:
                logger.debug('PC tools unavailable', exc_info=True)
        if turn_sandbox:
            try:
                from cognitrix.tools.base import ToolManager
                from cognitrix.tools.sandbox_work import SANDBOX_TOOL_NAMES
                have = {str(getattr(t, 'name', '')).lower() for t in agent.tools}
                # The shell and file tools come along only when the chat or
                # the agent chose the sandbox. When the agent has them itself,
                # it may move to the person's computer if they ask for it.
                # A helper of a chat that works in the sandbox works there
                # with its caller's access, so it gets them too.
                chosen = self._sandbox_chosen(agent) or bool(getattr(tool_context, 'sandbox', False))
                # An agent set to work on the person's own computer keeps the
                # tools it was given: no shell or file editing is added, and
                # one that can't change files or run commands (the Operator,
                # which only reads) gets none of the sandbox's code tools either.
                own_computer = bool(getattr(agent, 'code_on_my_computer', False))
                wanted = ('bash', 'read', 'write', 'edit', 'glob', 'grep') if chosen and not own_computer else ()
                gives_shell = any(ToolManager.get_by_name(n) is not None and ToolManager.get_by_name(n).name.lower()
                                  not in have for n in wanted)
                switch = () if gives_shell or getattr(tool_context, 'sandbox', False) else ('switch_computer_for_code',)
                changes_files = bool(_code_tool_names(agent) - {'read', 'glob', 'grep'})
                offered = () if own_computer and not changes_files else (*wanted, *SANDBOX_TOOL_NAMES, *switch)
                extra = [
                    t for t in (ToolManager.get_by_name(n) for n in offered)
                    if t is not None and t.name.lower() not in have
                ]
                if extra:
                    agent = agent.model_copy(update={'tools': [*agent.tools, *extra]})
            except Exception:
                logger.debug('sandbox tools unavailable', exc_info=True)

        # A project with GitHub repositories: every agent in it can open its own
        # checkout and push it (cognitrix/projects/repos.py), and git/gh in the
        # sandbox are signed in with the person's GitHub connection.
        if interface in ('web', 'ws', 'task') and not restricted:
            if _rp_err is not None:
                logger.debug('Project repository tools unavailable', exc_info=_rp_err)
            elif _rp is not None and _rp.repos:
                repo_token_res = setup_results.get('repo_token')
                if isinstance(repo_token_res, Exception):
                    logger.debug('Project repository tools unavailable', exc_info=repo_token_res)
                else:
                    try:
                        from cognitrix.tools.base import ToolManager
                        from cognitrix.tools.project_repos import TOOL_NAMES as _REPO_TOOLS
                        have = {str(getattr(t, 'name', '')).lower() for t in agent.tools}
                        extra = [t for t in (ToolManager.get_by_name(n) for n in _REPO_TOOLS)
                                 if t is not None and t.name.lower() not in have]
                        if extra:
                            agent = agent.model_copy(update={'tools': [*agent.tools, *extra]})
                    except Exception:
                        logger.debug('Project repository tools unavailable', exc_info=True)

        # The person's own linked browser, when this chat doesn't already work in one:
        # the window tools follow the agent into its tabs by themselves (cognitrix/browser/act.py,
        # ``route``). It is the browser to use when the agents' sandboxed computer is off or the
        # chat works on the person's own computer; elsewhere when the agent names it.
        browser_offer: dict[str, Any] | None = None
        browser_offer_note = ''
        if turn_browser is None and turn_device is None and interface in ('web', 'ws', 'task') \
                and not restricted and not getattr(tool_context, 'browser', None):
            try:
                have = {str(getattr(t, 'name', '')).lower().replace('_', ' ') for t in agent.tools}
                if have & _WINDOW_TOOL_NAMES:
                    from cognitrix.browser import act as _browser_act
                    if offer_browsers_err is not None:
                        raise offer_browsers_err
                    if offer_browsers is None:
                        offer_user = getattr(tool_context, 'user_id', None) or self.user_id
                        browsers = await _browser_act.usable_browsers(offer_user)
                    else:
                        browsers = list(offer_browsers)
                    # A helper of a chat that worked in the person's browser carries on in that one.
                    callers = str((getattr(self, 'started_by', None) or {}).get('browser') or '')
                    browsers.sort(key=lambda b: str(b['id']) != callers)
                    with_caller = bool(callers and browsers and str(browsers[0]['id']) == callers)
                    if callers and not with_caller:
                        # Another browser of theirs may be online, but the job was
                        # meant for the caller's: none is offered in its place.
                        browser_offer_note = _browser_act.CALLERS_BROWSER_GONE
                        browsers = []
                    # This chat's own Run in sandbox switch wins over the caller's browser.
                    if self.run_in_sandbox is True:
                        with_caller = False
                    if browsers:
                        import uuid as _uuid
                        from cognitrix.common.sandbox_work import sandbox_choice
                        from cognitrix.tools.base import ToolManager
                        browser_work_id = (
                            _browser_act.work_id(self) or _browser_act.work_id(tool_context) or _uuid.uuid4().hex
                        )
                        browser_offer = _browser_act.make_offer(
                            browser_work_id, getattr(agent, 'name', ''),
                            _browser_act.chat_sites(getattr(self, 'granted_access', None)), browsers,
                            prefer=with_caller or not sandbox_choice(self.run_in_sandbox, agent)[0],
                            with_caller=with_caller)
                        browser_offer_note = '\n\n'.join(filter(None, (
                            _browser_act.offer_prompt(browser_offer), browser_offer_note)))
                        # The rest of what a chat in the browser gets (Run Page Script, Show Screenshot).
                        # Not Request Access: sites need no asking, and it would let the agent ask for more.
                        extra = [t for t in (ToolManager.get_by_name(n) for n in _browser_act.tool_keys()
                                             if n != 'request_access')
                                 if t is not None and t.name.lower() not in {str(x.name).lower() for x in agent.tools}]
                        if extra:
                            agent = agent.model_copy(update={'tools': [*agent.tools, *extra]})
            except Exception:
                logger.debug('Could not offer the linked browser', exc_info=True)
                browser_offer, browser_offer_note = None, ''
                browser_work_id = ''

        # Bash's background mode and the Coding Agent tool need the two
        # background helpers, and agents saved before Show Screenshot existed
        # still have the window tools it goes with. They get these for the
        # turn without changing the saved agent.
        try:
            names = {str(getattr(t, 'name', '')).lower() for t in agent.tools}
            wanted_helpers = _turn_helper_names(names)
            if wanted_helpers:
                from cognitrix.tools.base import ToolManager
                helpers = [
                    t for t in (ToolManager.get_by_name(n) for n in wanted_helpers)
                    if t is not None and t.name.lower() not in names
                ]
                if helpers:
                    agent = agent.model_copy(update={'tools': [*agent.tools, *helpers]})
        except Exception:
            pass

        # Code mode / tools on demand (Agent.tool_mode, tools/code_mode.py):
        # Run Code and Find Tools join the turn when the agent's switches
        # are on.
        try:
            from cognitrix.tools import code_mode as _code_mode
            meta_tools = _code_mode.turn_tools(agent)
            if meta_tools:
                agent = agent.model_copy(update={'tools': [*agent.tools, *meta_tools]})
        except Exception:
            logger.debug('Code mode tools unavailable', exc_info=True)

        # Add the new message to the history before building the prompt
        if wsquery is None:
            wsquery = {}
        if continuing and continue_images and record_history:
            from cognitrix.sessions.blobs import externalize_data_uri

            for shot_uri in continue_images:
                self.update_history({
                    'role': 'User',
                    'type': 'screenshot',
                    'content': await asyncio.to_thread(externalize_data_uri, shot_uri),
                })
        if record_history and not continuing:
            entry = agent.process_prompt(message)
            # Regenerate or edit of a turn that keeps its uploads: the message
            # is already in the history (marked by the rewind), so update it
            # in place and answer it again without adding a second copy. An
            # edit that adds uploads too: they follow the kept ones. The mark
            # is only ever on the chat's last request.
            from cognitrix.media.documents import DOCUMENT_HISTORY_MARKER as _DOCS

            last_request = next(
                (m for m in reversed(self.chat) if isinstance(m, dict)
                 and str(m.get('role', '')).lower() == 'user'
                 and m.get('type', 'text') in ('text', 'summary')
                 and not str(m.get('content') or '').startswith(_DOCS)),
                None,
            )
            kept = last_request if (
                isinstance(entry, dict) and last_request is not None and last_request.get('resume')) else None
            if kept is not None:
                kept.pop('resume', None)
                kept['content'] = entry.get('content', kept.get('content'))
            else:
                self.update_history(entry)
            # User uploads ride alongside the text turn as immutable artifact
            # references and confined tool-root-relative document paths.
            if attachments:
                from pathlib import Path

                from cognitrix.tools.utils import ArtifactRef

                extra: list[dict[str, Any]] = []
                for img in attachments.get('images', []):
                    artifact = ArtifactRef.model_validate(img).model_dump()
                    extra.append({
                        'role': 'User',
                        'type': 'image',
                        'content': f"[Current image artifact: {artifact['id']}]",
                        'artifact': artifact,
                    })
                selected = attachments.get('image_selection')
                if selected:
                    artifact = ArtifactRef.model_validate(selected).model_dump()
                    extra.append({
                        'role': 'User',
                        'type': 'image_selection',
                        'content': f"[Selected source image artifact: {artifact['id']}]",
                        'artifact': artifact,
                    })
                files = attachments.get('files', [])
                if files:
                    safe_paths = []
                    for item in files:
                        value = str(item.get('path') or '')
                        relative = Path(value)
                        if (
                            value
                            and not relative.is_absolute()
                            and not relative.drive
                            and '..' not in relative.parts
                            and len(relative.parts) >= 3
                            and relative.parts[0] == 'uploads'
                        ):
                            safe_paths.append(relative.as_posix())
                    paths = '\n'.join(safe_paths)
                    if paths:
                        extra.append({
                            'role': 'User', 'type': 'text',
                            'content': f'[User uploaded files, readable with your file tools:]\n{paths}',
                        })
                if extra:
                    attachment_history_start = len(self.chat)
                    self.update_history(extra)
                    on_adopted = attachments.get('_on_adopted')
                    if callable(on_adopted):
                        # Media ownership transfers only after these safe refs
                        # are durably recorded. If cancellation arrives during
                        # save, settle it, acknowledge adoption, then propagate.
                        try:
                            save_task = asyncio.create_task(self.save())
                            cancelled: asyncio.CancelledError | None = None
                            try:
                                await asyncio.shield(save_task)
                            except asyncio.CancelledError as exc:
                                cancelled = exc
                                while not save_task.done():
                                    try:
                                        await asyncio.shield(save_task)
                                    except asyncio.CancelledError:
                                        continue
                            save_task.result()
                        except BaseException:
                            # A failed durable adoption must not leave dead
                            # promoted refs in a reusable in-memory Session.
                            del self.chat[attachment_history_start:]
                            raise
                        on_adopted()
                        if cancelled is not None:
                            raise cancelled

        # Working folders for this turn: the chat's own list, or (first turn)
        # a copy of the agent's defaults. A delegated turn keeps the folders
        # its parent passed down (read only).
        turn_folders = self._turn_folders(agent, interface)
        folders_defaulted = bool(self.__dict__.pop('_folders_defaulted', False))
        inherited_folders = tuple(getattr(tool_context, 'folders', ()) or ())
        try:
            from cognitrix.produced_files.service import turn_key, turn_started
            turn_started(turn_key(self.id, getattr(tool_context, 'task_id', None) or self.task_id), turn_wall_start)
        except Exception:
            logger.debug('Could not note when the turn started', exc_info=True)

        turn_note = ''
        try:
            from cognitrix.projects.context import prompt_note
            turn_note = prompt_note()
        except Exception:
            logger.debug('Project note unavailable', exc_info=True)

        from cognitrix.agents import right_now as _right_now

        wants_artifacts = any(
            str(getattr(t, 'name', '')).lower() == 'publish artifact'
            for t in (getattr(agent, 'tools', None) or ())
        )
        started = getattr(self, 'started_by', None) or {}
        wants_team_note = bool(_team_on(self) and (not started or started.get('project_team')))
        wants_right_now = bool(interface in ('web', 'ws', 'cli') and not getattr(self, 'started_by', None))

        async def _lookup_artifact_block():
            from cognitrix.artifact_pages.guidance import context_block
            from cognitrix.projects.library import turn_may_see_library

            turn_task = str(getattr(tool_context, 'task_id', '') or self.task_id or '')
            return await context_block(
                str(owner) if owner else None,
                session_id='' if turn_task else str(self.id or ''), task_id=turn_task,
                # A guest, a public visitor or an outside caller never sees what the
                # project's other chats made.
                library=turn_may_see_library(tool_context))

        async def _lookup_right_now():
            return await _right_now.note(
                agent, str(self.id), getattr(tool_context, 'user_id', None) or self.user_id,
                tool_context=tool_context, session=self)

        async def _lookup_prompt():
            from cognitrix.providers.base import stable_system_prefix

            before = stable_system_prefix.get()
            built = await agent.get_context_manager().build_prompt(agent, self)
            after = stable_system_prefix.get()
            return built, (after is not before), after

        async def _persist_turn_metadata():
            # Sequence set_ran_on before _save_default_folders so Session.update_one's
            # chat_index.refresh reads the updated ran_on instead of racing and
            # clobbering ChatIndex.ran_on back to None (and avoids SQLite write-lock
            # contention between the two writes).
            ran_on_err: Exception | None = None
            folders_err: Exception | None = None
            if needs_ran_on:
                try:
                    await self.set_ran_on(ran_on_place)
                except Exception as exc:
                    ran_on_err = exc
            if folders_defaulted:
                try:
                    await self._save_default_folders()
                except Exception as exc:
                    folders_err = exc
            return ran_on_err, folders_err

        # Pre-call prompt and context lookups are independent (and read the
        # updated history + ContextVars already applied above), so run them at
        # the same time.
        context_tasks: dict[str, Any] = {'prompt': _lookup_prompt()}
        if needs_ran_on or folders_defaulted:
            context_tasks['turn_metadata'] = _persist_turn_metadata()
        if wants_artifacts:
            context_tasks['artifact_block'] = _lookup_artifact_block()
        if wants_team_note:
            context_tasks['team_note'] = _team_note(agent)
        if wants_right_now:
            context_tasks['right_now'] = _lookup_right_now()

        swarm_settings_tok = _turn_swarm_settings.set(swarm_settings_cache)
        try:
            context_results = await _gather_named(context_tasks)
        except BaseException:
            for t in swarm_settings_cache.values():
                if not t.done():
                    t.cancel()
            raise
        finally:
            _turn_swarm_settings.reset(swarm_settings_tok)

        if needs_ran_on or folders_defaulted:
            meta_res = context_results['turn_metadata']
            if isinstance(meta_res, Exception):
                logger.debug('Could not persist turn metadata', exc_info=meta_res)
            else:
                ran_on_err, folders_err = meta_res
                if ran_on_err is not None:
                    logger.debug('Could not record where the turn runs', exc_info=ran_on_err)
                if folders_err is not None:
                    logger.debug('Could not keep the chat default folders', exc_info=folders_err)

        # Artifacts: how and when to deliver work as an artifact, and the ones
        # this chat or task already made (artifact_pages/guidance.py). Only
        # for agents that have the artifact tools this turn.
        artifact_block = ''
        if wants_artifacts:
            art_res = context_results['artifact_block']
            if isinstance(art_res, Exception):
                logger.debug('Artifact guidance unavailable', exc_info=art_res)
            else:
                artifact_block = art_res

        # Ask User: questions for the person go on a question card, not in
        # the reply text (questions/guidance.py).
        from cognitrix.questions.guidance import GUIDANCE as _ask_guidance, has_ask_user
        from cognitrix.safety.permissions import visible_tools as _visible
        if interface == 'web' and has_ask_user(_visible(agent, agent.tools)):
            artifact_block = f'{artifact_block}\n\n{_ask_guidance}' if artifact_block else _ask_guidance

        # A chat an agent started leads a team only when Start Project Chat asked for one.
        if wants_team_note:
            team_res = context_results['team_note']
            if isinstance(team_res, Exception):
                logger.debug('Project team note unavailable', exc_info=team_res)
            else:
                turn_note = '\n\n'.join(filter(None, (turn_note, team_res)))

        # What is going on for the person right now (main assistant only): on
        # their latest message, worked out once per turn (agents/right_now.py).
        right_now_note = ''
        if wants_right_now:
            rn_res = context_results['right_now']
            if isinstance(rn_res, Exception):
                logger.debug('Right-now note unavailable', exc_info=rn_res)
            else:
                right_now_note = rn_res

        prompt_res = context_results['prompt']
        if isinstance(prompt_res, Exception):
            raise prompt_res
        prompt, stable_changed, stable_val = prompt_res
        if stable_changed:
            try:
                from cognitrix.providers.base import stable_system_prefix

                stable_system_prefix.set(stable_val)
            except Exception:
                logger.debug('No stable prompt prefix', exc_info=True)
        def _ui_stream_prompt_note(override_llm: Any = None) -> str:
            if not ui_stream or interface not in ('web', 'ws'):
                return ''
            try:
                from cognitrix.providers import chat_model as _cm
                from cognitrix.providers.catalog import supports_streaming_ui
                from cognitrix.ui_stream.prompt import (
                    default_circuit_breaker,
                    phase2_ui_enabled,
                    ui_stream_prompt_note,
                )

                if not phase2_ui_enabled():
                    return ''
                sid = str(getattr(self, 'id', '') or '')
                if sid and default_circuit_breaker.is_tripped(sid):
                    return ''
                if override_llm is not None:
                    prov = str(getattr(override_llm, 'provider', '') or '')
                    mod = str(getattr(override_llm, 'model', '') or '')
                else:
                    prov, mod = _cm.running(agent)
                    if not prov and not mod and getattr(agent, 'llm', None) is not None:
                        prov = str(getattr(agent.llm, 'provider', '') or '')
                        mod = str(getattr(agent.llm, 'model', '') or '')
                if not supports_streaming_ui(prov, mod):
                    return ''
                return ui_stream_prompt_note()
            except Exception:
                logger.debug('Could not determine Phase 2 UI prompt note', exc_info=True)
                return ''

        def _collect_session_tool_results() -> dict[str, dict[str, Any]]:
            found: dict[str, dict[str, Any]] = {}
            for entry in getattr(self, 'chat', None) or ():
                if not isinstance(entry, dict):
                    continue
                if str(entry.get('role') or '').lower() != 'tool':
                    continue
                tcid = entry.get('tool_call_id')
                if isinstance(tcid, str) and tcid:
                    found[tcid] = entry
            return found

        prompt = _with_note(_with_note(_with_note(_with_note(_with_folder_prompt(prompt, inherited_folders or tuple(turn_folders), sandbox_for_prompt, self.id, agent), artifact_block), turn_note), _ui_stream_prompt_note()), _browser_block(turn_browser, browser_turn, browser_offer_note))
        if continuing and continue_images and not record_history:
            prompt = [
                *prompt,
                *({'role': 'User', 'type': 'screenshot', 'content': uri} for uri in continue_images),
            ]
        prompt = _right_now.with_user_note(prompt, right_now_note)

        # A swarm worker acts for its lead on one job: the tools that act in
        # the person's name (memory, follow-ups, email...) stay with the agent
        # the person talks to, unless the lead gave one (swarms/tool_sets.py).
        # A worker the lead gave a limited set of tools gets only those, also
        # of the tools this turn added on its own (artifacts, apps...).
        started = self.started_by or {}
        from cognitrix.swarms.tool_sets import worker_scope

        scope = worker_scope.get()
        if (started.get('swarm_id') and started.get('worker')) or scope is not None:
            from cognitrix.swarms.tool_sets import PERSONAL
            from cognitrix.tools.swarm import SWARM_WORKER_TOOL_CATEGORY

            keep = {str(t).lower() for t in started.get('keep_tools') or []}
            drop = (PERSONAL | {'propose skill'}) - keep
            kept = [t for t in agent.tools if str(getattr(t, 'name', '')).lower() not in drop
                    and (scope is None or scope.allows(getattr(t, 'name', ''))
                         or str(getattr(t, 'category', '')) == SWARM_WORKER_TOOL_CATEGORY)]
            if len(kept) != len(agent.tools):
                agent = agent.model_copy(update={'tools': kept})

        # Tools set to "never" for this agent aren't offered to the model
        # (the agent loop refuses them too, see safety/permissions.py).
        from cognitrix.app_control.guard import strip_disallowed_app_control_tools
        from cognitrix.safety.permissions import visible_tools
        offered_tools = strip_disallowed_app_control_tools(
            visible_tools(agent, agent.tools), interface=interface, session=self,
        )
        formatted_tools = [
            tool.to_dict_format() for tool in offered_tools
            if not tool.supported_interfaces or interface in tool.supported_interfaces
        ]
        # Only advertise tools to models with native tool-use; otherwise the tool
        # list is embedded in the system prompt (AgentManager.formatted_system_prompt).
        active_tools = formatted_tools if agent.llm.supports_tool_use else None

        # Tools on demand: only the core tools and the ones Find Tools loaded
        # (in this chat so far, or this turn) are sent; the rest are named in
        # the system prompt. Loaded tools stay loaded for the chat, so later
        # turns keep the same tool list (and the provider's prompt cache).
        from cognitrix.tools import code_mode as _code_mode
        # Only when Find Tools can actually be offered and run this turn: a
        # guest or public-link turn can't run it, so it gets every allowed tool.
        on_demand = (
            agent.llm.supports_tool_use
            and not _code_mode.restricted_turn()
            and any(_code_mode._key(_code_mode._schema_name(f)) == 'find tools' for f in formatted_tools)
        )
        turn_loaded: set[str] | None = set(self.loaded_tools or []) if on_demand else None
        loaded_token = _code_mode.loaded_this_turn.set(turn_loaded)
        from cognitrix.browser import act as _offer_act
        offer_token = _offer_act.enter_offer(browser_offer)
        if on_demand:
            find_note = _code_mode.find_tools_note(agent)
            prompt = _with_note(prompt, find_note)
            # Kept with the project and team notes: the prompt is rebuilt from
            # turn_note after every tool round, and neither may drop out.
            turn_note = '\n\n'.join(filter(None, (turn_note, find_note)))
        if any(str(getattr(t, 'name', '')).lower() == 'request access' for t in agent.tools):
            from cognitrix.tools.access import PROMPT_NOTE as _ACCESS_NOTE
            prompt = _with_note(prompt, _ACCESS_NOTE)
        # Request Access saves what the person allowed on this chat.
        from cognitrix.tools import access as _access_mod
        access_token = _access_mod.set_grant_sink(self._access_grant_sink())
        tools_seen = len(agent.tools)
        # Doing calls the assistant made itself this reply (agents/coordinator.py).
        doing_so_far = 0

        def _sent_tools() -> list[dict[str, Any]] | None:
            nonlocal formatted_tools, active_tools, tools_seen
            if len(agent.tools) != tools_seen:
                # Request Access gave the agent a tool mid-turn: offer it now.
                tools_seen = len(agent.tools)
                offered_tools = strip_disallowed_app_control_tools(
                    visible_tools(agent, agent.tools), interface=interface, session=self,
                )
                formatted_tools = [
                    tool.to_dict_format() for tool in offered_tools
                    if not tool.supported_interfaces or interface in tool.supported_interfaces
                ]
                active_tools = formatted_tools if agent.llm.supports_tool_use else None
            if active_tools is None or turn_loaded is None:
                return active_tools
            if set(self.loaded_tools or []) != turn_loaded:
                self.loaded_tools = sorted(turn_loaded)
            return _code_mode.sent_schemas(formatted_tools, turn_loaded, agent)

        if not continuing:
            # The request is saved before any work starts, so a restart can
            # pick the turn up (sessions/resume.py).
            await self._checkpoint(interface, persist_history)
        tool_rounds = 0
        active_tool_calls: list[dict[str, Any]] = []
        last_denied_sig = None
        stop_turn = False
        wrap_up_requested = False
        cutoff_continues = 0
        templated_reply_used = False
        turn_service_tier_served: str | None = None
        turn_last_timing: dict[str, Any] | None = None

        def _capture_response_timing(resp: Any) -> None:
            nonlocal turn_service_tier_served, turn_last_timing
            timing = getattr(resp, 'timing', None)
            if isinstance(timing, dict) and timing:
                turn_last_timing = dict(timing)
                self.__dict__['last_timing'] = dict(timing)
            raw_tier = timing.get('service_tier') if isinstance(timing, dict) else None
            if not (isinstance(raw_tier, str) and raw_tier.strip()):
                usage_obj = getattr(resp, 'usage', None)
                raw_tier = usage_obj.get('service_tier') if isinstance(usage_obj, dict) else None
            if isinstance(raw_tier, str) and raw_tier.strip():
                turn_service_tier_served = raw_tier.strip()
                self.__dict__['last_service_tier'] = turn_service_tier_served

        turn_user_text = '' if continuing else _turn_user_text(message)
        from cognitrix import browser as _browser_pages
        has_turn_attachments = bool(
            (attachments and (
                attachments.get('images') or attachments.get('files') or attachments.get('image_selection')
            ))
            or _browser_pages.has_page(message)
            or (isinstance(message, dict) and message.get('type') == 'image')
        )
        from cognitrix.memory import speculative as _speculative
        speculative_cache: _speculative.SpeculativeLookupCache | None = None
        speculative_token: Any = None
        speculative_stats: dict[str, int] | None = None

        async def _finalize_speculative() -> dict[str, int] | None:
            nonlocal speculative_stats
            if speculative_cache is None:
                return speculative_stats
            try:
                stats = await speculative_cache.cancel_all()
                if stats.get('started', 0) > 0:
                    speculative_stats = stats
            except Exception:
                logger.debug('Could not finalize speculative lookups', exc_info=True)
            return speculative_stats

        # The chat's folders on a real computer, as they are before the turn:
        # compared again when it ends, so the changes view also shows what
        # shell commands and coding agent CLIs changed (file_changes/turns.py).
        from cognitrix.file_changes import turns as _file_snapshots
        from cognitrix.providers.base import turn_pinned_backup_llm as _turn_pinned_backup
        file_snapshot = None
        pinned_backup_llm: Any = None
        _pinned_backup_token: Any = None

        def _set_pinned_backup(llm: Any) -> None:
            nonlocal pinned_backup_llm, _pinned_backup_token
            if llm is pinned_backup_llm:
                return
            pinned_backup_llm = llm
            if _pinned_backup_token is not None:
                _turn_pinned_backup.reset(_pinned_backup_token)
                _pinned_backup_token = None
            if llm is not None:
                _pinned_backup_token = _turn_pinned_backup.set((agent.llm.id, llm))
        from cognitrix.cards.stream import CardDeltaStream, tool_arg_delta_sink

        card_delta_stream: CardDeltaStream | None = None
        card_delta_token: Any = None
        active_ui_hydrator: Any = None
        turn_used_ui_block_ids: set[str] = set()
        # Block ids restart every turn (``ui-block-1``...), so each block also
        # carries this turn's id: the web client scopes its live state and
        # Stage records by it, from streaming through save and reload.
        import uuid as _uuid
        turn_ui_scope = f't{_uuid.uuid4().hex[:16]}'
        if interface in ('web', 'ws') and output is not None:
            card_delta_stream = CardDeltaStream(
                emit=output,
                session_id=str(self.id) if getattr(self, 'id', None) is not None else None,
            )
            card_delta_token = tool_arg_delta_sink.set(card_delta_stream)
        from cognitrix.sessions import runs as _chat_runs
        from cognitrix.sessions.run_gist import RunGistTracker

        _active_run = _chat_runs.current_run.get()
        _has_live_run = (
            _active_run is not None
            and getattr(_active_run, 'running', True)
            and getattr(_active_run, 'session_id', None) in (None, str(self.id))
        )
        _gists_allowed = (
            bool(emit_gists)
            if emit_gists is not None
            else (interface == 'ws' or (interface == 'web' and _has_live_run))
        )
        if getattr(output, '_buffered', False):
            _gists_allowed = False
        gist_tracker: RunGistTracker | None = None
        if stream and _gists_allowed and not self.task_id and output is not None:
            async def _emit_gist(gist: str) -> None:
                await output({'type': 'run_gist', 'gist': gist})

            _gist_goal = turn_user_text or (getattr(message, 'goal', None) if continuing else message) or ''
            gist_tracker = RunGistTracker(
                user_goal=str(_gist_goal)[:500],
                agent=agent,
                emit=_emit_gist,
            )
        try:
            # The chat's last CLI, closing down after its answer, has finished
            # writing before this turn's baseline is taken.
            from cognitrix.providers import harness as _harness
            await _harness._wait_exited(str(self.id))
            file_snapshot = await _file_snapshots.start(self, agent, interface, tool_context, turn_folders,
                                                        inherited_folders, turn_sandbox, turn_device)
            # Part 1 #12: strictly read-only speculative lookups started while
            # the LLM generates its first decision; always cancelled in finally.
            if not continuing and turn_user_text and _speculative.is_enabled():
                try:
                    from cognitrix.safety.permissions import guest_run as _guest_run

                    _visible_names = {
                        str(getattr(t, 'name', '')).lower()
                        for t in visible_tools(agent, agent.tools)
                    }
                    _is_worker = bool((started.get('swarm_id') and started.get('worker')) or scope is not None)
                    _mem_res = setup_results.get('memory_settings')
                    _mem_ok = bool(
                        wants_memory_tools
                        and not isinstance(_mem_res, Exception)
                        and getattr(_mem_res, 'enabled', False)
                        and owner
                        and not incognito
                        and not self.task_id
                        and not getattr(self, 'public_link_id', None)
                        and not _is_worker
                        and not _guest_run.get()
                        and 'memory' in _visible_names
                    )
                    _kb_owner = str(getattr(agent, 'owner_id', None) or owner or '')
                    _kb_ids = (
                        [str(c) for c in (getattr(agent, 'knowledge', None) or []) if c]
                        if _kb_owner and 'search knowledge' in _visible_names
                        else []
                    )
                    _voice_warm = (
                        _speculative.pop_voice_warm(str(owner), str(self.id))
                        if owner and getattr(self, 'id', None)
                        else None
                    )
                    if _mem_ok or _kb_ids:
                        speculative_cache = _speculative.SpeculativeLookupCache()
                        speculative_token = _speculative.active_speculative_cache.set(speculative_cache)
                        _seeded_kinds: set[str] = set()
                        _warm_covers_turn = False
                        if _voice_warm is not None:
                            _warm_query, _warm_data = _voice_warm
                            _warm_compatible = (
                                not _warm_query
                                or (
                                    _speculative.has_negation(_warm_query) == _speculative.has_negation(turn_user_text)
                                    and (
                                        _speculative.normalize_query(_warm_query) == _speculative.normalize_query(turn_user_text)
                                        or _speculative.jaccard_overlap(_warm_query, turn_user_text) >= 0.5
                                    )
                                )
                            )
                            if _warm_compatible and isinstance(_warm_data, dict):
                                _seed_query = _warm_query or turn_user_text
                                _turn_tokens = _speculative.query_tokens(turn_user_text)
                                _warm_tokens = _speculative.query_tokens(_warm_query) if _warm_query else _turn_tokens
                                _warm_covers_turn = (
                                    not _warm_query
                                    or _speculative.normalize_query(_warm_query) == _speculative.normalize_query(turn_user_text)
                                    or (bool(_turn_tokens) and _turn_tokens <= _warm_tokens)
                                )
                                if (
                                    _mem_ok
                                    and _speculative.KIND_MEMORY in _warm_data
                                    and isinstance(_warm_data[_speculative.KIND_MEMORY], list)
                                ):
                                    if speculative_cache.seed(
                                        _speculative.KIND_MEMORY,
                                        _seed_query,
                                        _warm_data[_speculative.KIND_MEMORY],
                                        user_id=str(owner),
                                    ):
                                        _seeded_kinds.add(_speculative.KIND_MEMORY)
                                if (
                                    _kb_ids
                                    and _kb_owner == str(owner)
                                    and _speculative.KIND_KNOWLEDGE in _warm_data
                                    and isinstance(_warm_data[_speculative.KIND_KNOWLEDGE], list)
                                ):
                                    _warm_kb = _warm_data[_speculative.KIND_KNOWLEDGE]
                                    if speculative_cache.seed(
                                        _speculative.KIND_KNOWLEDGE,
                                        _seed_query,
                                        _warm_kb,
                                        user_id=_kb_owner,
                                        collection_ids=_kb_ids,
                                        limit=max(5, len(_warm_kb)),
                                    ):
                                        _seeded_kinds.add(_speculative.KIND_KNOWLEDGE)
                        speculative_cache.start_default_lookups(
                            turn_user_text,
                            user_id=str(owner) if owner else None,
                            knowledge_user_id=_kb_owner,
                            agent=agent,
                            memory_enabled=_mem_ok and not (_warm_covers_turn and _speculative.KIND_MEMORY in _seeded_kinds),
                            knowledge_collection_ids=(
                                ()
                                if (_warm_covers_turn and _speculative.KIND_KNOWLEDGE in _seeded_kinds)
                                else _kb_ids
                            ),
                        )
                except Exception:
                    logger.debug('Could not start speculative lookups', exc_info=True)
            while True:  # The loop now primarily handles tool calls, not initial message processing
                if MAX_TOOL_ROUNDS and tool_rounds >= MAX_TOOL_ROUNDS and not wrap_up_requested and agent.llm.supports_tool_use:
                    # One last call without tools, so the user gets a summary
                    # of the work so far instead of a bare "stopped" notice.
                    logger.warning("Reached max tool rounds (%s); asking for a final answer", MAX_TOOL_ROUNDS)
                    wrap_up_requested = True
                    # Tools stay declared: some providers reject a history
                    # with tool calls when no tools are defined. If the
                    # model calls one anyway, the next check stops the turn.
                    prompt = [*prompt, {
                        'role': 'user',
                        'type': 'text',
                        'content': (
                            f"[System: the tool-call limit ({MAX_TOOL_ROUNDS} rounds) for this turn "
                            "has been reached. Do not call any tools. Reply now with what you did, "
                            "what you found, and what is left to do.]"
                        ),
                    }]
                elif MAX_TOOL_ROUNDS and tool_rounds >= MAX_TOOL_ROUNDS:
                    logger.warning("Exceeded max tool rounds (%s); stopping turn", MAX_TOOL_ROUNDS)
                    stop_msg = f"[Stopped after {MAX_TOOL_ROUNDS} tool rounds]"
                    if interface == 'cli':
                        output(f"\n{stop_msg}")
                    else:
                        # Surface to non-cli consumers (e.g. the multi-step step
                        # capture) so the step output isn't silently empty.
                        await output({'type': wsquery.get('type'), 'content': stop_msg, 'action': wsquery.get('action'), 'complete': False})
                    break
                _harness_token = None
                _fallback_token = None
                ui_processor: Any = None
                ui_hydrator: Any = None
                try:
                    response: LLMResponse = LLMResponse()
                    called_tools: bool = False
                    cli_tools_ran = [False]

                    # A coding agent CLI provider runs in this chat's folder
                    # and resumes its own session (providers/harness.py).
                    from cognitrix.providers import backup as _backup
                    from cognitrix.providers import harness as _harness
                    from cognitrix.providers.base import turn_llm_override as _turn_override
                    # The chat's model (picked in the chat box, or by the agent
                    # with Switch Model a step ago): this call goes to it.
                    _pinned_before_round = pinned_backup_llm
                    try:
                        from cognitrix.providers import chat_model as _chat_model
                        if _chat_model.follow(self, agent, mid_turn=tool_rounds > 0):
                            _set_pinned_backup(None)
                            _pinned_before_round = None
                    except Exception:
                        logger.debug('Could not follow the chat model', exc_info=True)
                    # A CLI picked for this chat in the model picker counts too.
                    _picked = _turn_override.get()
                    _turn_llm = (
                        _picked[1] if _picked is not None and _picked[0] == agent.llm.id
                        else agent.llm
                    )
                    _turn_provider = str(_turn_llm.provider).lower()
                    _effective_llm = pinned_backup_llm if pinned_backup_llm is not None else _turn_llm
                    _effective_provider = str(_effective_llm.provider).lower()
                    shown_text = None
                    if _harness.is_harness(_effective_provider):
                        from cognitrix.projects.context import get as _turn_project_get
                        from cognitrix.tools.utils import ToolExecutionContext as _TEC
                        shown_text = _ShownText() if stream and record_history else None
                        _ctx = tool_context or _TEC()
                        _bound_project = _turn_project_get()
                        _live_folders = self._live_turn_folders_fn(
                            turn_folders, inherited_folders, _ctx, _bound_project)
                        _initial_folders = _live_folders()
                        _harness_token = _harness.turn.set(_harness.TurnInfo(
                            # Per chat and agent: teammates in a group chat share the
                            # chat id and must not resume each other's CLI session.
                            session_id=f'{self.id}:{agent.id}' if persist_history or record_history else None,
                            folders=_initial_folders,
                            live_folders=_live_folders if _initial_folders else None,
                            host_process_mode=_ctx.host_process_mode,
                            read_only=bool(getattr(_ctx, 'read_only', False)),
                            tools=tuple(formatted_tools),
                            call_tool=self._cli_tool_caller(
                                agent, interface, output, tool_context, turn_folders, inherited_folders,
                                record_history, turn_sandbox, browser_turn, shown_text,
                                browser_offer=browser_offer, turn_device=turn_device,
                                cli_tools_ran=cli_tools_ran, gist_tracker=gist_tracker,
                                effective_llm=_effective_llm),
                            show_tool=self._cli_tool_cards(
                                agent, interface, output, record_history, shown_text,
                                cli_tools_ran=cli_tools_ran, gist_tracker=gist_tracker),
                            show_status=(
                                (lambda text: output({'type': 'status', 'content': text}))
                                if interface in ('web', 'ws', 'task') else None),
                            works_elsewhere=(
                                str(turn_device.get('name') or 'your paired computer')
                                if isinstance(turn_device, dict) and turn_device
                                else "the agent's sandbox computer" if turn_sandbox else ''),
                            approve=self._cli_approver(agent, _harness.harness_label(_effective_provider),
                                                       interface, turn_folders, inherited_folders,
                                                       live_folders=_live_folders if _initial_folders else None),
                            documents=tuple(_ctx.document_capabilities or ()),
                            chat=str(self.id),
                            images=continue_images if tool_rounds == 0 else (),
                            # Messages sent while it works reach the CLI mid-turn.
                            steer=(_CliSteering(self, agent, interface, output, wsquery, shown_text,
                                                checkpoint=lambda: self._checkpoint(interface, persist_history))
                                   if record_history and self._steering_run() is not None else None),
                        ))

                    _backup.show_notice.set(True)
                    _fallback_providers: list[str] = []
                    _fallback_llms: list[Any] = []
                    _fallback_token = _backup.watch_fallback(_fallback_providers, _fallback_llms)
                    # The prompt is now a complete history, not a single message
                    from cognitrix.providers import chat_model as _chat_model
                    _round_llm = pinned_backup_llm if pinned_backup_llm is not None else agent.llm
                    _called_model = (
                        (str(_round_llm.provider or '').lower(), str(_round_llm.model or ''))
                        if pinned_backup_llm is not None
                        else _chat_model.running(agent)
                    )
                    _round_tools = _sent_tools()
                    _predicted_source: str | None = None
                    if not _round_tools:
                        try:
                            from cognitrix.providers import prediction as _prediction

                            if _prediction.enabled() and not _prediction.turn_prediction_content.get():
                                _extractor = getattr(_prediction, 'extract_rewrite_source', None)
                                if callable(_extractor):
                                    _pred_messages = (
                                        [
                                            ({**m, 'role': str(m.get('role') or '').lower()} if isinstance(m, dict) else m)
                                            for m in prompt
                                        ]
                                        if isinstance(prompt, list)
                                        else prompt
                                    )
                                    _candidate = _extractor(_pred_messages)
                                    if isinstance(_candidate, str) and _candidate.strip():
                                        _predicted_source = _candidate
                        except Exception:
                            logger.debug('Could not extract predicted output source', exc_info=True)
                    if _predicted_source is not None:
                        from cognitrix.providers import prediction as _prediction

                        with _prediction.with_predicted_output(_predicted_source):
                            llm_result = await _round_llm(prompt, stream=stream, tools=_round_tools)
                    else:
                        llm_result = await _round_llm(prompt, stream=stream, tools=_round_tools)

                    if (
                        shown_text is not None
                        and _harness.is_harness(_effective_provider)
                        and _fallback_llms
                        and not _harness.is_harness(_fallback_llms[-1].provider)
                    ):
                        shown_text = None

                    if stream:
                        async_iter = llm_result  # type: ignore[arg-type]
                    else:
                        async def _single_resp(result=llm_result):
                            yield result  # type: ignore[misc]

                        async_iter = _single_resp()

                    timed_thinking: set[int] = set()
                    seen_reasoning_chunks: dict[int, int] = {}
                    # A streamed API turn in a chat window (not a coding agent
                    # CLI, whose words are saved with its tool cards).
                    live_api_steps = stream and interface != 'cli' and shown_text is None
                    _round_errored = False
                    _followed_mid_turn = False
                    ui_stream_finalized = False
                    round_ui_blocks: list[dict[str, Any]] = []
                    if interface in ('web', 'ws') and output is not None:
                        try:
                            from cognitrix.ui_stream.hydrator import UiHydrator
                            from cognitrix.ui_stream.parser import UiStreamProcessor
                            from cognitrix.ui_stream.prompt import (
                                phase2_ui_enabled as _ui_p2_enabled,
                            )

                            if _ui_p2_enabled():
                                from cognitrix.safety.permissions import guest_run as _ui_guest_run

                                _ui_sid = str(getattr(self, 'id', '') or '')
                                _is_guest_ui = bool(_ui_guest_run.get())
                                if _is_guest_ui:
                                    async def _deny_guest_hydration(*_args: Any, **_kwargs: Any) -> None:
                                        return None

                                    ui_hydrator = UiHydrator(
                                        session_id=_ui_sid,
                                        owner_user_id='',
                                        agent_id=str(getattr(agent, 'id', '') or ''),
                                        workspace_roots=(),
                                        tool_results={},
                                        emit=output,
                                        artifact_resolver=_deny_guest_hydration,
                                        file_resolver=_deny_guest_hydration,
                                    )
                                else:
                                    _ui_roots = tuple(inherited_folders or turn_folders or ())
                                    ui_hydrator = UiHydrator(
                                        session_id=_ui_sid,
                                        owner_user_id=str(owner or ''),
                                        agent_id=str(getattr(agent, 'id', '') or ''),
                                        workspace_roots=_ui_roots,
                                        tool_results=_collect_session_tool_results(),
                                        emit=output,
                                    )
                                ui_processor = UiStreamProcessor(
                                    session_id=_ui_sid,
                                    on_hydration_ref=ui_hydrator.schedule,
                                    used_block_ids=turn_used_ui_block_ids,
                                    turn_id=turn_ui_scope,
                                )
                                ui_hydrator._on_hydrated = ui_processor.record_hydrated
                                active_ui_hydrator = ui_hydrator
                        except Exception:
                            logger.debug('Could not initialize Phase 2 UI stream processor', exc_info=True)
                            ui_processor = None
                            ui_hydrator = None

                    async def _finalize_ui_stream(
                        _proc: Any = ui_processor,
                        _hyd: Any = ui_hydrator,
                    ) -> list[dict[str, Any]]:
                        nonlocal ui_stream_finalized, round_ui_blocks
                        if ui_stream_finalized:
                            return round_ui_blocks
                        ui_stream_finalized = True
                        if _proc is None:
                            return []
                        try:
                            for _ui_ev in _proc.finish():
                                await output(_ui_ev)
                        except Exception:
                            logger.debug('Phase 2 UI stream finish failed', exc_info=True)
                        if _hyd is not None:
                            try:
                                await _hyd.drain()
                            except Exception:
                                logger.debug('Phase 2 UI hydrator drain failed', exc_info=True)
                        if _proc.unrecoverable_blocks:
                            try:
                                from cognitrix.ui_stream.prompt import default_circuit_breaker as _ui_cb_rec

                                _sid_rec = str(getattr(self, 'id', '') or '')
                                for _ in _proc.unrecoverable_blocks:
                                    _ui_cb_rec.record_failure(_sid_rec)
                            except Exception:
                                logger.debug('Could not record Phase 2 circuit breaker failure', exc_info=True)
                        round_ui_blocks = list(_proc.ui_blocks)
                        return round_ui_blocks

                    async for response in async_iter:  # type: ignore[misc]
                        if getattr(response, 'error', None):
                            _round_errored = True
                        if shown_text is not None and _fallback_providers and not _harness.is_harness(_fallback_providers[-1]):
                            # A CLI harness fell back to a non-harness API backup model
                            # before producing output: handle streaming, reasoning, and
                            # native tool calls identically to a direct API turn.
                            shown_text = None
                            live_api_steps = stream and interface != 'cli'
                        _capture_response_timing(response)
                        thought_ms: int | None = None
                        cur_reasoning = ''
                        cur_text = ''
                        is_reasoning = False
                        separated_chunk = False
                        if shown_text is not None:
                            # A coding agent CLI: one clock per chat row, timed
                            # here as its reasoning streams in (the reused
                            # response's own clock spans the whole turn).
                            done = bool(getattr(response, 'reasoning_done', False))
                            done_ms = getattr(response, 'reasoning_done_ms', None)
                            cur_reasoning = getattr(response, 'current_reasoning', '')
                            cur_text = getattr(response, 'current_text', '')
                            is_reasoning = bool(getattr(response, 'current_chunk_is_reasoning', False))
                            if cur_reasoning or cur_text or is_reasoning:
                                separated_chunk = True
                                if is_reasoning:
                                    if cur_reasoning:
                                        shown_text.add_reasoning(cur_reasoning, done=done, done_ms=done_ms)
                                        if gist_tracker is not None:
                                            gist_tracker.record_reasoning(cur_reasoning)
                                            gist_tracker.maybe_schedule()
                                    else:
                                        shown_text.close_reasoning()
                                if cur_text:
                                    shown_text.add_text(cur_text)
                            elif response.current_chunk:
                                shown_text.add(response.current_chunk, done=done, done_ms=done_ms)
                            thought_ms = shown_text.closed_ms()
                        else:
                            if gist_tracker is not None:
                                r_chunks = getattr(response, 'reasoning_chunks', None)
                                if isinstance(r_chunks, list) and r_chunks:
                                    prev_n = seen_reasoning_chunks.get(id(response), 0)
                                    if len(r_chunks) > prev_n:
                                        delta_r = ''.join(str(c) for c in r_chunks[prev_n:] if c)
                                        seen_reasoning_chunks[id(response)] = len(r_chunks)
                                        if delta_r:
                                            gist_tracker.record_reasoning(delta_r)
                                            gist_tracker.maybe_schedule()
                                elif getattr(response, 'current_chunk_is_reasoning', False):
                                    delta_r = getattr(response, 'current_reasoning', '')
                                    if delta_r:
                                        gist_tracker.record_reasoning(delta_r)
                                        gist_tracker.maybe_schedule()
                            if id(response) not in timed_thinking:
                                # The server's own time, so a page that joined mid-reply
                                # (or replays the run) still shows how long it thought.
                                thought_ms = getattr(response, 'thinking_ms', None)
                                if thought_ms is not None:
                                    timed_thinking.add(id(response))
                        if stream:
                            if interface == 'cli':
                                output(f"{response.current_chunk}", end="")
                            elif shown_text is not None and separated_chunk:
                                emitted_thought_ms = False
                                if is_reasoning:
                                    if cur_reasoning:
                                        await output({'type': 'thinking', 'content': cur_reasoning})
                                    elif thought_ms is not None:
                                        await output({'type': 'thinking_time', 'ms': thought_ms})
                                        emitted_thought_ms = True
                                if cur_text:
                                    await output({'type': wsquery.get('type'), 'content': cur_text, 'action': wsquery.get('action'), 'complete': False})
                                    if ui_processor is not None:
                                        for _ui_ev in ui_processor.feed(cur_text):
                                            await output(_ui_ev)
                                if thought_ms is not None and not emitted_thought_ms:
                                    # After the words it came with, so the row it
                                    # times already exists in the chat window.
                                    await output({'type': 'thinking_time', 'ms': thought_ms})
                            else:
                                await output({'type': wsquery.get('type'), 'content': response.current_chunk, 'action': wsquery.get('action'), 'complete': False})
                                if ui_processor is not None and response.current_chunk:
                                    for _ui_ev in ui_processor.feed(response.current_chunk):
                                        await output(_ui_ev)
                                if thought_ms is not None:
                                    # After the words it came with, so the row it
                                    # times already exists in the chat window.
                                    await output({'type': 'thinking_time', 'ms': thought_ms})
                        else:
                            if response.result:
                                if interface == 'cli':
                                    output(f"\n{agent.name}:", response.result)
                                else:
                                    await output({'type': wsquery.get('type'), 'content': response.result, 'action': wsquery.get('action'), 'complete': False})
                                    if ui_processor is not None:
                                        for _ui_ev in ui_processor.feed(response.result):
                                            await output(_ui_ev)
                            else:
                                if interface == 'cli':
                                    output(f"\n{agent.name}:", response.llm_response)
                                else:
                                    await output({'type': wsquery.get('type'), 'content': response.llm_response, 'action': wsquery.get('action'), 'complete': False})
                                    if ui_processor is not None and response.llm_response:
                                        for _ui_ev in ui_processor.feed(response.llm_response):
                                            await output(_ui_ev)

                        if response.tool_calls and not called_tools:
                            if card_delta_stream is not None:
                                await card_delta_stream.drain()
                                card_delta_stream.clear_buffers()
                            await _finalize_ui_stream()
                            active_tool_calls = response.tool_calls
                            # (interface is threaded into call_tools so approval uses
                            # the right channel — CLI prompts, web/ws deny for now.)
                            # Record the assistant message that ISSUED the tool calls
                            # BEFORE the tool results, so the re-prompt is a valid
                            # OpenAI sequence (assistant.tool_calls -> tool results).
                            # Unconditional (like the tool-results append below): the
                            # loop needs both in history to rebuild the next prompt.
                            if record_history:
                                step_entry = {
                                    'role': 'assistant',
                                    'name': agent.name,
                                    'type': 'tool_calls',
                                    'content': response.llm_response or '',
                                    'tool_calls': response.tool_calls,
                                    **({'ui_blocks': round_ui_blocks} if round_ui_blocks else {}),
                                    **({**response.saved_reasoning(), **response.saved_format()} if shown_text is None else {}),
                                }
                                self.update_history(step_entry)
                                if live_api_steps and _should_emit_saved_reply(step_entry, service_tier=turn_service_tier_served):
                                    await output(_saved_reply_event(step_entry, service_tier=turn_service_tier_served))
                                # Saved before the tools run: after a restart
                                # the turn knows these were started, and marks
                                # them interrupted instead of silently
                                # repeating a side effect (sessions/resume.py).
                                await self._checkpoint(interface, persist_history)
                            # Surface tool activity to browser transports so the chat
                            # UI can show what the agent is running: name + params up
                            # front, then the result on completion. The whole batch
                            # runs concurrently in call_tools (all starts, then all
                            # completions). Previews are stringified/capped and keyed
                            # by tool_call_id so the UI pairs result to the right call.
                            tool_meta = [
                                (t.get('name'), t.get('tool_call_id'), t.get('arguments') or {})
                                for t in response.tool_calls
                            ]

                            async def emit_tool_terminal(
                                name: str | None,
                                tcid: str | None,
                                item: dict[str, Any],
                                args: Any = None,
                            ) -> None:
                                data = item.get('data', '')
                                outcome = item.get('outcome')
                                # ``data`` is model-facing; the UI keeps the
                                # compact outcome text it has always displayed.
                                preview = (
                                    outcome.get('text', data)
                                    if isinstance(outcome, dict) else data
                                )
                                status = 'completed' if (
                                    outcome.get('status') == 'success'
                                    if outcome else item.get('success') is True
                                ) else 'error'
                                if status == 'completed':
                                    await self._note_written_file(agent, tool_context, name, data)
                                await output({
                                    'type': 'tool',
                                    'status': status,
                                    'tool_name': name or _MALFORMED_TOOL_LABEL,
                                    'tool_call_id': tcid,
                                    'result': _tool_preview(preview),
                                    'outcome': outcome,
                                    'artifacts': (outcome or {}).get('artifacts', []),
                                })
                                if gist_tracker is not None and name:
                                    gist_tracker.record_tool(
                                        name,
                                        args if isinstance(args, dict) else {},
                                        'done' if status == 'completed' else 'error',
                                        str(preview or ''),
                                    )
                                    gist_tracker.maybe_schedule()

                            if interface in ('web', 'ws', 'task', 'acp'):
                                from cognitrix.agents.base import _coords_normalized_for
                                from cognitrix.providers import harness_tools as _harness_tools
                                from cognitrix.sessions import run_preview as _run_preview

                                _preview_default_norm = _coords_normalized_for(_effective_llm)
                                for name, tcid, args in tool_meta:
                                    if name:
                                        await output({'type': 'tool', 'status': 'started', 'tool_name': name,
                                                      'tool_call_id': tcid, 'params': _tool_preview(args)})
                                        if interface in ('web', 'ws', 'task'):
                                            steps = _harness_tools.extract_steps(name, args)
                                            if steps:
                                                await output({'type': 'run_steps', 'steps': steps})
                                            preview_ev = _run_preview.build_preview_event(
                                                name,
                                                args if isinstance(args, dict) else None,
                                                session_id=str(self.id) if getattr(self, 'id', None) is not None else None,
                                                default_normalized=_preview_default_norm,
                                            )
                                            if preview_ev is not None:
                                                await output(preview_ev)
                                        if gist_tracker is not None:
                                            gist_tracker.record_tool(name, args, 'started', '')
                                            gist_tracker.maybe_schedule()
                            # Tool artifacts are session-owned.  ContextVars keep
                            # concurrent browser/task turns isolated without
                            # allowing the model to choose a storage namespace.
                            from cognitrix.artifacts import reset_session, set_session
                            from cognitrix.tools.utils import (
                                ToolExecutionContext,
                                reset_execution_context,
                                set_execution_context,
                            )
                            bound_context = tool_context or ToolExecutionContext()
                            if turn_folders and not bound_context.folders:
                                import dataclasses as _dc
                                bound_context = _dc.replace(
                                    bound_context, folders=tuple(turn_folders),
                                )
                            _swarm_lead_sid = _swarm_lead_session_id(self)
                            if _swarm_lead_sid and not getattr(bound_context, 'lead_session_id', None):
                                import dataclasses as _dc
                                bound_context = _dc.replace(bound_context, lead_session_id=_swarm_lead_sid)
                            if turn_sandbox and not bound_context.sandbox:
                                import dataclasses as _dc
                                bound_context = _dc.replace(bound_context, sandbox=True)
                            if turn_device and not bound_context.device:
                                import dataclasses as _dc
                                bound_context = _dc.replace(bound_context, device=turn_device['id'])
                            if turn_browser and not bound_context.browser:
                                import dataclasses as _dc
                                bound_context = _dc.replace(bound_context, browser=turn_browser['id'])
                            if (turn_browser or browser_offer) and browser_work_id and not bound_context.session_id \
                                    and not bound_context.run_id and not browser_work_id.startswith('run:'):
                                # An unsaved chat's browser turn gets an id of its own (browser_work_id):
                                # the window tools must name the same one, or its tabs, Stop and
                                # waiting steps are nobody's.
                                import dataclasses as _dc
                                bound_context = _dc.replace(bound_context, session_id=browser_work_id)
                            from cognitrix.common.folders import reset_grant_sink, set_grant_sink
                            grant_token = set_grant_sink(
                                self._folder_grant_sink(turn_folders)
                                if turn_folders and not inherited_folders else None
                            )
                            artifact_token = set_session(
                                str(self.id), str(agent.id), bound_context.user_id
                            )
                            execution_token = set_execution_context(bound_context)
                            from cognitrix.tools import misc as _misc
                            images_token, round_images = _misc.start_image_collection()
                            try:
                                from cognitrix.agents import coordinator as _coordinator
                                doing_so_far += _coordinator.doing_calls(response.tool_calls)
                                result: dict[Any, Any] | str = await agent.call_tools(
                                    response.tool_calls,
                                    interface=interface,
                                )
                            except asyncio.CancelledError as exc:
                                # call_tools records outcomes incrementally. Keep
                                # completed siblings (including artifacts) and
                                # leave only unresolved calls for the outer stop
                                # handler to close with a stopped result.
                                completed_by_index = getattr(
                                    exc, 'completed_results_by_index', None
                                )
                                if isinstance(completed_by_index, dict):
                                    terminal_messages: list[dict[str, Any]] = []
                                    for i, tool_call in enumerate(active_tool_calls):
                                        completed_entry = completed_by_index.get(i)
                                        if completed_entry is None:
                                            terminal_messages.extend(
                                                _stopped_tool_messages([tool_call])
                                            )
                                            continue
                                        processed = agent.process_prompt({
                                            'type': 'tool_calls_result',
                                            'result': [completed_entry],
                                        })
                                        if isinstance(processed, list):
                                            terminal_messages.extend(processed)
                                        else:
                                            terminal_messages.append(processed)
                                    if terminal_messages and record_history:
                                        self.update_history(terminal_messages)
                                    if interface in ('web', 'ws', 'task', 'acp'):
                                        for i, (name, tcid, args) in enumerate(tool_meta):
                                            completed_entry = completed_by_index.get(i)
                                            if completed_entry is not None:
                                                await emit_tool_terminal(
                                                    name, tcid, completed_entry, args
                                                )
                                    active_tool_calls = []
                                else:
                                    # Compatibility fallback for a cancellation
                                    # raised outside AgentManager.call_tools.
                                    completed = getattr(exc, 'completed_result', None)
                                    if (
                                        isinstance(completed, dict)
                                        and completed.get('type') == 'tool_calls_result'
                                        and completed.get('result')
                                    ):
                                        if record_history:
                                            self.update_history(agent.process_prompt(completed))
                                    unresolved = getattr(
                                        exc, 'unresolved_tool_calls', None
                                    )
                                    if unresolved is not None:
                                        active_tool_calls = unresolved
                                raise
                            finally:
                                reset_grant_sink(grant_token)
                                reset_execution_context(execution_token)
                                reset_session(artifact_token)
                                _misc.end_image_collection(images_token)
                            called_tools = True
                            tool_rounds += 1
                            if speculative_cache is not None and tool_rounds == 1:
                                speculative_cache.invalidate()
                            is_tool_result = (
                                isinstance(result, dict)
                                and result.get('type') == 'tool_calls_result'
                            )
                            if is_tool_result:
                                # Persist protocol results before any awaited UI
                                # emission, so a transport cancellation cannot
                                # relabel completed calls as stopped.
                                if record_history:
                                    self.update_history(agent.process_prompt(result))
                                    # Screenshots from this round go in as images
                                    # right after the tool results.
                                    from cognitrix.sessions.blobs import externalize_data_uri

                                    for image in round_images:
                                        self.update_history({
                                            'role': 'User', 'type': 'screenshot',
                                            'content': externalize_data_uri(image),
                                        })
                                active_tool_calls = []
                            if interface in ('web', 'ws', 'task', 'acp'):
                                result_list = result['result'] if is_tool_result else []
                                for i, (name, tcid, args) in enumerate(tool_meta):
                                    item = result_list[i] if i < len(result_list) else {}
                                    await emit_tool_terminal(name, tcid, item, args)
                                if interface in ('web', 'ws', 'task'):
                                    from cognitrix.agents.base import _coords_normalized_for
                                    from cognitrix.sessions import run_preview as _run_preview

                                    _preview_default_norm = _coords_normalized_for(_effective_llm)
                                    images_by_source: dict[Any, list[str]] = (
                                        getattr(round_images, 'by_source', None) or {}
                                    )
                                    unattributed_images: list[str] = list(
                                        getattr(round_images, 'unattributed', None) or ()
                                    )
                                    fallback_preview_idx = -1
                                    if unattributed_images and not images_by_source:
                                        last_preview_idx = -1
                                        last_ok_preview_idx = -1
                                        for idx, (name, _tcid, _args) in enumerate(tool_meta):
                                            if name and _run_preview._norm_tool_name(name) in _run_preview.WINDOW_PREVIEW_TOOLS:
                                                last_preview_idx = idx
                                                item = result_list[idx] if idx < len(result_list) else {}
                                                outcome = item.get('outcome')
                                                succeeded = (
                                                    outcome.get('status') == 'success'
                                                    if isinstance(outcome, dict)
                                                    else item.get('success') is True
                                                )
                                                if succeeded:
                                                    last_ok_preview_idx = idx
                                        fallback_preview_idx = (
                                            last_ok_preview_idx if last_ok_preview_idx >= 0 else last_preview_idx
                                        )
                                    for i, (name, _tcid, args) in enumerate(tool_meta):
                                        if not name:
                                            continue
                                        item = result_list[i] if i < len(result_list) else {}
                                        outcome = item.get('outcome')
                                        succeeded = (
                                            outcome.get('status') == 'success'
                                            if isinstance(outcome, dict)
                                            else item.get('success') is True
                                        )
                                        res_text = (
                                            outcome.get('text', item.get('data', ''))
                                            if isinstance(outcome, dict) else item.get('data', '')
                                        )
                                        imgs = images_by_source.get(i) or (
                                            unattributed_images
                                            if (unattributed_images and i == fallback_preview_idx)
                                            else None
                                        )
                                        if not succeeded and not imgs:
                                            continue
                                        if imgs:
                                            preview_ev = await asyncio.to_thread(
                                                _run_preview.build_preview_event,
                                                name,
                                                args if isinstance(args, dict) else None,
                                                str(res_text or ''),
                                                images=imgs,
                                                session_id=str(self.id) if getattr(self, 'id', None) is not None else None,
                                                default_normalized=_preview_default_norm,
                                            )
                                        else:
                                            preview_ev = _run_preview.build_preview_event(
                                                name,
                                                args if isinstance(args, dict) else None,
                                                str(res_text or ''),
                                                session_id=str(self.id) if getattr(self, 'id', None) is not None else None,
                                                default_normalized=_preview_default_norm,
                                            )
                                        if preview_ev is not None:
                                            await output(preview_ev)

                            if is_tool_result:
                                # Deny-loop breaker: if every call in the batch was
                                # denied and the model re-issues the exact same
                                # batch, stop instead of re-prompting round after
                                # round. Structured tool-policy denials supersede
                                # the legacy approval-prefix representation.
                                all_blocked = all(
                                    (
                                        isinstance(r.get('outcome'), dict)
                                        and r['outcome'].get('status') == 'denied'
                                    )
                                    or str(r.get('data', '')).startswith(OPERATION_BLOCKED_PREFIX)
                                    for r in result['result']
                                )
                                sig = json.dumps(
                                    [(t.get('name'), t.get('arguments')) for t in response.tool_calls],
                                    sort_keys=True, default=str,
                                )
                                if all_blocked and sig == last_denied_sig:
                                    msg = "Stopped: the requested operation was denied and will not be retried."
                                    if interface == 'cli':
                                        output(f"\n{msg}")
                                    else:
                                        await output({'type': wsquery.get('type'), 'content': msg, 'action': wsquery.get('action'), 'complete': False})
                                    stop_turn = True
                                    break
                                last_denied_sig = sig if all_blocked else None

                                # Messages the person sent while this round ran
                                # go in now, after the tool results and before
                                # compaction, so they are the newest thing the
                                # model reads and are never folded away.
                                steered = False
                                if record_history:
                                    steered = await self._take_steering(interface, output, wsquery)

                                # A model switch made in this round (Switch Model)
                                # applies now, so compaction and the next prompt
                                # are sized to the model that will read them.
                                try:
                                    if _chat_model.follow(self, agent, mid_turn=True):
                                        _set_pinned_backup(None)
                                        _followed_mid_turn = True
                                except Exception:
                                    logger.debug('Could not follow the chat model', exc_info=True)

                                # Part 1 #10: deterministic confirmation short-circuit
                                # skips an extra LLM round when every call in round 0
                                # is allowlisted, clean, and single-intent in direct user chats.
                                _can_template = (
                                    interface in ('web', 'ws', 'cli')
                                    and not self.task_id
                                    and not self.team_id
                                    and not getattr(self, 'group_chat', None)
                                    and not getattr(tool_context, 'document_capabilities', None)
                                    and not getattr(tool_context, 'selected_image_artifact_id', None)
                                    and not steered
                                    and not round_images
                                    and not continuing
                                    and not has_turn_attachments
                                )
                                if _can_template:
                                    from cognitrix.sessions.templated_replies import maybe_template_reply

                                    templated = maybe_template_reply(
                                        turn_user_text,
                                        response.tool_calls,
                                        result['result'],
                                        round_index=tool_rounds - 1,
                                    )
                                    if templated is not None:
                                        if interface == 'cli':
                                            if stream:
                                                output(f"{templated}", end="")
                                            else:
                                                output(f"\n{agent.name}:", templated)
                                        else:
                                            await output({
                                                'type': wsquery.get('type'),
                                                'content': templated,
                                                'action': wsquery.get('action'),
                                                'complete': False,
                                            })
                                        if record_history:
                                            reply_entry = {
                                                'role': 'assistant',
                                                'name': agent.name,
                                                'type': 'text',
                                                'content': templated,
                                                'templated_reply': True,
                                            }
                                            self.update_history(reply_entry)
                                            if live_api_steps:
                                                await output(_saved_reply_event(reply_entry, service_tier=turn_service_tier_served))
                                        templated_reply_used = True
                                        stop_turn = True
                                        break

                                # Pin a CLI->API or CLI->CLI fallback before compaction
                                # and prompt building so Round N+1 stays on the healthy
                                # backup with its own context window and TurnInfo.
                                if (
                                    not _round_errored
                                    and not getattr(response, 'error', None)
                                    and not _followed_mid_turn
                                    and _harness.is_harness(_effective_provider)
                                    and _fallback_llms
                                ):
                                    _set_pinned_backup(_fallback_llms[-1])

                                if record_history:
                                    try:
                                        await self._maybe_compact_turn(agent)
                                    except ExecutionControlError:
                                        raise
                                    except Exception:
                                        logger.warning("Turn compaction failed", exc_info=True)
                                    # Each finished tool round is saved, so a
                                    # restart loses at most the round running.
                                    await self._checkpoint(interface, persist_history)

                                prompt = await agent.get_context_manager().build_prompt(agent, self)
                                # Keep the folder list (including any just granted) on every request.
                                round_note = '\n\n'.join(filter(None, (turn_note, _coordinator.nudge(agent, doing_so_far))))
                                prompt = _with_note(_with_note(_with_note(_with_note(_with_folder_prompt(prompt, inherited_folders or tuple(turn_folders), sandbox_for_prompt, self.id, agent), artifact_block), round_note), _ui_stream_prompt_note(pinned_backup_llm)), _browser_block(turn_browser, browser_turn, browser_offer_note))
                                continue  # Continue the loop to re-prompt the LLM with the tool result
                            else:
                                if interface == 'cli':
                                    output(result)
                                else:
                                    await output({'type': wsquery.get('type'), 'content': result, 'action': wsquery.get('action'), 'complete': False})

                        if response.artifacts:
                            # Both the WS and SSE transports call the session with
                            # interface='web', so gating on 'ws' alone dropped all
                            # artifacts. Emit to any browser transport (async output).
                            if interface in ('ws', 'web', 'task'):
                                await output({'type': wsquery.get('type'), 'content': '', 'action': wsquery.get('action'), 'artifacts': response.artifacts, 'complete': False})

                        # Cooperative yield point (no artificial delay): a fixed
                        # 10ms sleep here added ~seconds per streamed answer.
                        await asyncio.sleep(0)

                    if card_delta_stream is not None:
                        await card_delta_stream.drain()
                        card_delta_stream.clear_buffers()
                    await _finalize_ui_stream()

                    # Capture timing after stream completes (in case finalized on exit).
                    if response is not None:
                        _capture_response_timing(response)

                    # A model the agent just switched to failed its first call
                    # (a misspelt name, say — or a broken CLI harness that had to
                    # fall back to a backup model): the chat goes back and, when
                    # no answer was produced yet, the agent is told. Run before
                    # ``stop_turn`` so a templated reply or deny-loop stop still
                    # rolls back a failed CLI trial.
                    _response_errored = bool(response and getattr(response, 'error', None))
                    _harness_fell_back = bool(_harness.is_harness(_called_model[0]) and _fallback_providers)
                    if _response_errored or _round_errored:
                        if _pinned_before_round is None:
                            _set_pinned_backup(None)
                    elif (
                        not _followed_mid_turn
                        and _harness.is_harness(_effective_provider)
                        and _fallback_llms
                    ):
                        _set_pinned_backup(_fallback_llms[-1])
                    _active_trial = self.__dict__.get('_chat_model_trial')
                    _trial_for_called = bool(
                        isinstance(_active_trial, dict)
                        and tuple(_active_trial.get('to') or ()) == tuple(_called_model)
                    )
                    _trial_failed = _response_errored or (_harness_fell_back and _trial_for_called)
                    _went_back = _chat_model.end_trial(
                        self, agent, _called_model, failed=_trial_failed)
                    if _went_back:
                        if _response_errored or not _harness.is_harness(_chat_model.running(agent)[0]):
                            _set_pinned_backup(None)
                        if _response_errored and not stop_turn:
                            prompt = [*prompt, {'role': 'user', 'type': 'text', 'content': _went_back}]
                            continue
                        if called_tools and not stop_turn and pinned_backup_llm is None:
                            if record_history:
                                try:
                                    await self._maybe_compact_turn(agent)
                                except ExecutionControlError:
                                    raise
                                except Exception:
                                    logger.warning("Turn compaction failed", exc_info=True)
                            prompt = await agent.get_context_manager().build_prompt(agent, self)
                            round_note = '\n\n'.join(filter(None, (turn_note, _coordinator.nudge(agent, doing_so_far))))
                            prompt = _with_note(_with_note(_with_note(_with_note(_with_folder_prompt(prompt, inherited_folders or tuple(turn_folders), sandbox_for_prompt, self.id, agent), artifact_block), round_note), _ui_stream_prompt_note(pinned_backup_llm)), _browser_block(turn_browser, browser_turn, browser_offer_note))

                    # Deny-loop breaker or templated reply fired inside the stream loop: end the turn.
                    if stop_turn:
                        break

                    # Provider/transport error: already surfaced to the user above;
                    # don't persist it as a normal answer or re-prompt the tool loop.
                    if response and getattr(response, 'error', None):
                        if interface == 'task':
                            from cognitrix.errors import ProviderExecutionError

                            err_detail = str(response.error or '').strip()
                            raise ProviderExecutionError(
                                f'provider request failed: {err_detail}' if err_detail else 'provider request failed'
                            )
                        self.__dict__['_last_turn_error'] = str(response.error)
                        break

                    # An empty reply right after tool results (Gemini 3.1 Pro
                    # does this mid-task, and coding CLIs can after a failed tool)
                    # would end the turn silently. Ask once more before giving up.
                    if (
                        response and not response.tool_calls and not called_tools
                        and (tool_rounds > 0 or cli_tools_ran[0]) and not (response.llm_response or '').strip()
                        and not self.__dict__.get('_empty_nudged') and record_history
                    ):
                        self.__dict__['_empty_nudged'] = True
                        if shown_text is None and response.saved_reasoning():
                            # It thought but said nothing: keep the thinking the
                            # chat showed. Its own entry type, which no provider
                            # formatter sends back to the model.
                            thought_entry = {
                                'role': 'assistant', 'name': agent.name, 'type': THINKING_ENTRY,
                                'content': '', **response.saved_reasoning(),
                            }
                            self.update_history(thought_entry)
                            if live_api_steps:
                                # Ends this round's row: the retry writes a new one.
                                await output(_saved_reply_event(thought_entry, service_tier=turn_service_tier_served))
                        self.update_history({
                            'role': 'User', 'type': 'text',
                            'content': '[System: your last reply was empty. Continue the task, '
                                       'or give your final answer.]',
                        })
                        prompt = await agent.get_context_manager().build_prompt(agent, self)
                        prompt = _with_note(_with_note(_with_note(_with_note(_with_folder_prompt(prompt, inherited_folders or tuple(turn_folders), sandbox_for_prompt, self.id, agent), artifact_block), turn_note), _ui_stream_prompt_note(pinned_backup_llm)), _browser_block(turn_browser, browser_turn, browser_offer_note))
                        prompt = _right_now.with_user_note(prompt, right_now_note)
                        continue

                    # Persist the final assistant text only when this response did
                    # NOT issue tool calls (that assistant message was already saved
                    # with its tool_calls above).
                    if response and record_history and not response.tool_calls:
                        response_dict = {
                            'role': 'assistant',
                            'name': agent.name,
                            'type': 'text',
                            'content': response.llm_response,
                            **({'ui_blocks': round_ui_blocks} if round_ui_blocks else {}),
                            # Coding agent CLIs keep theirs in <think> tags in the content.
                            **({**response.saved_reasoning(), **response.saved_format()} if shown_text is None else {}),
                        }
                        if shown_text is not None and shown_text.taken:
                            # The words before each tool card went in with it:
                            # only what came after the last one is left.
                            response_dict.update(shown_text.take_entry())
                        elif shown_text is not None:
                            # No card before it: the words stay as the CLI gave
                            # them, its thinking saved beside them for a reload.
                            response_dict.update(shown_text.take_reasoning())
                        self.update_history(response_dict)
                        if (
                            stream
                            and interface != 'cli'
                            and _should_emit_saved_reply(response_dict, service_tier=turn_service_tier_served)
                        ):
                            await output(_saved_reply_event(response_dict, service_tier=turn_service_tier_served))

                    if (
                        not called_tools
                        and response
                        and getattr(response, 'finish_reason', None) == 'length'
                        and not response.tool_calls
                        and cutoff_continues < MAX_CUTOFF_CONTINUES
                    ):
                        # The reply hit the output-token limit mid-way (seen
                        # with Gemini thinking out loud before its next tool
                        # call). Without this the cut-off text ended the turn
                        # as if it were the answer.
                        cutoff_continues += 1
                        logger.warning("Reply cut off at the output limit; asking the model to continue")
                        prompt = [*prompt, {
                            'role': 'assistant', 'type': 'text', 'content': response.llm_response or '',
                        }, {
                            'role': 'user', 'type': 'text', 'content': (
                                '[System: your last reply was cut off by the output limit. '
                                'Continue from where it stopped. Keep it short, and if you were '
                                'about to use a tool, call it now.]'
                            ),
                        }]
                        continue

                    if (
                        not called_tools
                        and record_history
                        and not wrap_up_requested
                        and await self._take_steering(interface, output, wsquery, answered=True)
                    ):
                        # A message arrived while the model was writing its
                        # answer: keep the turn going so it gets read now
                        # instead of waiting for another turn.
                        prompt = await agent.get_context_manager().build_prompt(agent, self)
                        prompt = _with_note(_with_note(_with_note(_with_note(_with_folder_prompt(prompt, inherited_folders or tuple(turn_folders), sandbox_for_prompt, self.id, agent), artifact_block), turn_note), _ui_stream_prompt_note(pinned_backup_llm)), _browser_block(turn_browser, browser_turn, browser_offer_note))
                        prompt = _right_now.with_user_note(prompt, right_now_note)
                        continue

                    if not called_tools:
                        # Calculate turn duration
                        turn_duration = time.monotonic() - turn_start_time
                        duration_str = format_duration(turn_duration)
                        spec_stats = await _finalize_speculative()

                        # Store timing + token usage in history
                        if record_history:
                            usage = (getattr(response, 'usage', None) or {}) if response else {}
                            made = await self._files_made(
                                agent, interface, output, tool_context, turn_folders, inherited_folders,
                                turn_sandbox, turn_device, turn_wall_start, tool_rounds)
                            computer = _computer_timing()
                            self.update_history({
                                'role': 'system',
                                'type': 'turn_timing',
                                'content': f"Took {duration_str}",
                                'duration': turn_duration,
                                'at': datetime.now(timezone.utc).isoformat(),  # when the reply finished
                                'prompt_tokens': usage.get('prompt_tokens'),
                                'completion_tokens': usage.get('completion_tokens'),
                                **({'files': made} if made else {}),
                                **computer,
                                **({'service_tier': turn_service_tier_served} if turn_service_tier_served else {}),
                                **({'speculative_lookups': spec_stats} if spec_stats else {}),
                            })
                            _log_turn(
                                self, agent, turn_duration, tool_rounds, computer,
                                speculative_lookups=spec_stats,
                                service_tier=turn_service_tier_served,
                            )

                        # Display timing for CLI
                        if interface == 'cli':
                            status_print(f"\n[dim]Took {duration_str}[/dim]", markup=True)

                        break # Exit loop if no tools were called

                except ExecutionControlError:
                    raise
                except Exception as e:
                    logger.exception(e)
                    # Tell the user instead of ending the turn silently.
                    error_text = f"Error: the turn failed ({type(e).__name__}: {e})"
                    self.__dict__['_last_turn_error'] = error_text
                    try:
                        if interface == 'cli':
                            output(f"\n{error_text}")
                        else:
                            await output({'type': wsquery.get('type'), 'content': error_text, 'action': wsquery.get('action'), 'complete': False})
                    except Exception:
                        logger.exception("Could not report the turn error")
                    break # Exit on error
                finally:
                    if ui_hydrator is not None:
                        try:
                            await ui_hydrator.cancel()
                        except BaseException:
                            logger.debug('Could not cancel Phase 2 UI hydrator', exc_info=True)
                        if active_ui_hydrator is ui_hydrator:
                            active_ui_hydrator = None
                    if _fallback_token is not None:
                        _backup.unwatch_fallback(_fallback_token)
                    if _harness_token is not None:
                        _harness.turn.reset(_harness_token)

            if self.last_turn_error and record_history:
                # Close the failed turn in history. Without this the user's
                # message stayed unanswered, and each retry stacked another
                # identical user message in front of the model.
                self.update_history({
                    'role': 'assistant',
                    'name': agent.name,
                    'type': 'text',
                    'content': f"[No answer: this request failed. {self.last_turn_error[:300]}]",
                    'turn_error': True,
                })

            if turn_sandbox and not self.last_turn_error and not getattr(tool_context, 'sandbox', False):
                try:
                    await asyncio.wait_for(
                        self._sandbox_review(agent, interface, output, tool_context, turn_folders,
                                             inherited_folders, record_history),
                        AFTER_REPLY_STEP_TIMEOUT_S)
                except TimeoutError:
                    logger.warning('The sandbox review took over %ss; skipped', AFTER_REPLY_STEP_TIMEOUT_S)

            # Calculate turn duration for all exit paths
            turn_duration = time.monotonic() - turn_start_time
            duration_str = format_duration(turn_duration)

            # Store timing in history (only if not already stored in 'not called_tools' block)
            if record_history and called_tools:
                spec_stats = await _finalize_speculative()
                usage = (getattr(response, 'usage', None) or {}) if response else {}
                made = await self._files_made(
                    agent, interface, output, tool_context, turn_folders, inherited_folders,
                    turn_sandbox, turn_device, turn_wall_start, tool_rounds)
                computer = _computer_timing()
                self.update_history({
                    'role': 'system',
                    'type': 'turn_timing',
                    'content': f"Took {duration_str}",
                    'duration': turn_duration,
                    'at': datetime.now(timezone.utc).isoformat(),  # when the reply finished
                    'prompt_tokens': usage.get('prompt_tokens'),
                    'completion_tokens': usage.get('completion_tokens'),
                    **({'files': made} if made else {}),
                    **computer,
                    **({'templated_reply': True} if templated_reply_used else {}),
                    **({'service_tier': turn_service_tier_served} if turn_service_tier_served else {}),
                    **({'speculative_lookups': spec_stats} if spec_stats else {}),
                })
                _log_turn(
                    self, agent, turn_duration, tool_rounds, computer,
                    templated_reply=templated_reply_used,
                    speculative_lookups=spec_stats,
                    service_tier=turn_service_tier_served,
                )

            # Display timing for CLI (only if not already displayed)
            if interface == 'cli' and called_tools:
                status_print(f"\n[dim]Took {duration_str}[/dim]", markup=True)

            if persist_history:
                await self.save()
                if interface in ('web', 'ws'):
                    # Name the chat once its first reply is in (one short call, in the background).
                    from cognitrix.sessions import titles as chat_titles
                    chat_titles.schedule(self, agent)
            if compact_history:
                try:
                    if interface == 'cli':
                        await self._maybe_compact(agent)
                    else:
                        # Not before the turn ends: see _compact_later.
                        self._compact_later(agent)
                except Exception:
                    logger.exception("History compaction failed; keeping history as-is")

        except asyncio.CancelledError:
            if record_history:
                stopped_messages = _stopped_tool_messages(active_tool_calls)
                if stopped_messages:
                    self.update_history(stopped_messages)
            if persist_history:
                try:
                    # Preserve the protocol-closing tool results before the
                    # transport reports the stopped turn to the client.
                    await asyncio.shield(self.save())
                except Exception:
                    logger.exception("Failed to persist stopped tool results")
            raise
        except ExecutionControlError:
            raise
        except Exception as e:
            logger.exception(e)
            if not self.last_turn_error:
                self.__dict__['_last_turn_error'] = f"Error: the turn failed ({type(e).__name__}: {e})"
        finally:
            if gist_tracker is not None:
                _aclose = getattr(gist_tracker, 'aclose', None)
                if callable(_aclose):
                    try:
                        await _aclose()
                    except BaseException:
                        logger.debug('Could not close gist tracker', exc_info=True)
                else:
                    gist_tracker.close()
            if active_ui_hydrator is not None:
                try:
                    await active_ui_hydrator.cancel()
                except BaseException:
                    logger.debug('Could not cancel active Phase 2 UI hydrator', exc_info=True)
                active_ui_hydrator = None
            if card_delta_token is not None:
                tool_arg_delta_sink.reset(card_delta_token)
            if card_delta_stream is not None:
                try:
                    await card_delta_stream.cancel()
                except BaseException:
                    logger.debug('Could not cancel card delta stream', exc_info=True)
            _set_pinned_backup(None)
            try:
                if speculative_cache is not None:
                    try:
                        await speculative_cache.cancel_all()
                    except Exception:
                        logger.debug('Could not cancel speculative lookups', exc_info=True)
            finally:
                if speculative_token is not None:
                    _speculative.active_speculative_cache.reset(speculative_token)
            _code_mode.loaded_this_turn.reset(loaded_token)
            _offer_act.leave_offer(offer_token)
            if browser_offer is not None:
                try:
                    await asyncio.wait_for(_offer_act.switch_back(browser_offer), BROWSER_LET_GO_TIMEOUT_S)  # the reply ended: the browser lets go of its tabs
                except Exception:
                    logger.debug('Could not switch back from the linked browser', exc_info=True)
            _access_mod.reset_grant_sink(access_token)
            if file_snapshot is not None:
                try:
                    # A coding agent CLI that answered may still be closing
                    # down (the turn no longer waits for it): its stop hooks
                    # can still write, so they get a moment to be compared too.
                    from cognitrix.providers import harness as _harness
                    await _harness.wait_exited(str(self.id), CLI_HOOKS_WAIT_S)
                    # Compared before the turn ends, so only what was there when
                    # it ended counts as the agent's (Reject puts back nothing else).
                    await asyncio.shield(_file_snapshots.finish(file_snapshot))
                except Exception:
                    logger.debug('Could not compare the chat folders after the turn', exc_info=True)
            if turn_browser:
                try:
                    from cognitrix.browser import act as _browser_act
                    await asyncio.wait_for(_browser_act.end_turn(browser_turn), BROWSER_LET_GO_TIMEOUT_S)
                except Exception:
                    logger.debug('Could not close the browser turn', exc_info=True)

    async def _checkpoint(self, interface: str, persist_history: bool) -> None:
        """Save a chat turn's progress so far (sessions/resume.py)."""
        if not persist_history or interface not in ('web', 'ws'):
            return
        try:
            await asyncio.shield(self.save())
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning('Could not save chat %s mid-turn', self.id, exc_info=True)

    async def _board_turn_data(self, agent: 'Agent', owner: str, tool_context: Any) -> tuple[bool, str]:
        """Look up whether the Board tool is enabled and build the turn's board note."""
        from cognitrix.board import service as board

        if not (await board.get_settings(owner)).enabled:
            return False, ''
        started_by = self.started_by or {}
        sid = str(self.id or '')
        notes: list[str] = []
        if started_by.get('swarm_id') and started_by.get('worker'):
            notes.append(await board.digest(
                owner, str(agent.id), str(agent.name), board=board.swarm_board(str(started_by['swarm_id'])),
                worker=str(started_by['worker']), chat_id=sid))
        else:
            async def _agents_digest() -> str:
                return await board.digest(owner, str(agent.id), str(agent.name))

            async def _project_digest() -> str:
                # The project's channel too, with this task's thread first (board/channels.py).
                try:
                    from cognitrix.projects.context import get as _turn_project

                    project = _turn_project()
                    project_id = project.id if project is not None else str(self.project_id or '')
                    if project_id and str(getattr(project, 'user_id', owner) or owner) == str(owner):
                        thread = f'task:{self.task_id}' if self.task_id else ''
                        return await board.digest(owner, str(agent.id), str(agent.name),
                                                  board=board.project_board(project_id), thread=thread)
                except Exception:
                    logger.debug('Project channel note unavailable', exc_info=True)
                return ''

            async def _swarm_lead_digest() -> str:
                if sid and not self.task_id and not getattr(tool_context, 'run_id', None):
                    from cognitrix.swarms import service as swarms

                    led = await swarms.latest_for_chat(owner, sid)
                    if led is not None and led.status == 'running':
                        return await board.digest(
                            owner, str(agent.id), str(agent.name), board=board.swarm_board(str(led.id)),
                            worker='lead', chat_id=sid)
                return ''

            results = await _gather_named({
                'agents': _agents_digest(),
                'project': _project_digest(),
                'swarm_lead': _swarm_lead_digest(),
            })
            for key in ('agents', 'project', 'swarm_lead'):
                res = results[key]
                if isinstance(res, Exception):
                    raise res
                if res:
                    notes.append(res)
        return True, '\n\n'.join(n for n in notes if n)

    async def _board_turn(self, agent: 'Agent', owner: str, tool_context: Any) -> 'Agent':
        """Give this turn the Board tool and the board note (board/service.py)."""
        from cognitrix.board import service as board
        from cognitrix.tools.base import ToolManager

        enabled, note = await self._board_turn_data(agent, owner, tool_context)
        if not enabled:
            return agent
        if not any(str(getattr(t, 'name', '')).lower() == 'board' for t in agent.tools):
            board_tool = ToolManager.get_by_name('board')
            if board_tool:
                agent = agent.model_copy(update={'tools': [*agent.tools, board_tool]})
        board.board_note_ctx.set(note)
        return agent

    def _steering_run(self):
        """The chat run whose inbox this turn reads, if any."""
        from cognitrix.sessions import runs as chat_runs

        run = chat_runs.current_run.get()
        # A nested turn (Call Agent, a teammate) runs another session in the
        # same context; only the chat the person is writing to reads the inbox.
        if run is None or not run.running or run.session_id != str(self.id):
            return None
        return run

    async def _take_steering(self, interface: str, output: Callable, wsquery: dict[str, str] | None,
                             *, answered: bool = False) -> bool:
        """Move messages sent during the turn into history. True if any.

        ``answered``: the model has just given its answer. Notes that only
        matter while the turn works (wrap up soon, a file someone waits for)
        then never ask it for another answer."""
        run = self._steering_run()
        if run is not None and answered and run.inbox:
            from cognitrix.sessions.runs import ADVISORY_SOURCES

            run.inbox = [m for m in run.inbox if m.source not in ADVISORY_SOURCES]
        if run is None or not run.inbox:
            return False
        await self._record_steering(run.take_inbox(), interface, output, wsquery)
        return True

    async def _record_steering(self, messages: list[Any], interface: str, output: Callable,
                               wsquery: dict[str, str] | None, saved: Callable[[], Any] | None = None) -> None:
        """Save messages the model has now read and tell the page they were
        delivered (after ``saved()``, which can save the chat first)."""
        for message in messages:
            self.update_history({
                'role': 'User',
                # Its own type: it belongs to the running turn rather than
                # starting a new one (sessions/context.py partition_turns).
                'type': 'steer',
                'content': message.content,
                'steer_id': message.id,
                'source': message.source,
            })
        if saved is not None:
            await saved()
        if interface != 'cli':
            try:
                await output({
                    'type': 'message_delivered',
                    'ids': [m.id for m in messages],
                    'messages': [m.as_dict() for m in messages],
                    'action': (wsquery or {}).get('action'),
                })
            except Exception:
                logger.warning('Could not report delivered messages', exc_info=True)

    def _cli_tool_cards(self, agent: 'Agent', interface: str, output: Callable, record_history: bool | None,
                        shown_text: '_ShownText | None' = None, *, cli_tools_ran: list[bool] | None = None,
                        gist_tracker: Any = None):
        """Shows the tools a coding agent CLI runs itself (its commands, edits and
        MCP calls) as the same tool cards a model's tool calls get, and keeps
        them in the chat so they show again when it is opened later
        (providers/harness.py). None where there are no cards: the CLI then
        lists its calls in its reasoning."""
        if interface not in ('web', 'ws', 'task'):
            return None
        from cognitrix.providers import harness_tools as _harness_tools

        started: dict[str, dict[str, Any]] = {}
        saved: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}  # id -> (call entry, result entry)
        emitted_steps: dict[str, list[dict[str, str]]] = {}

        async def show(card: dict[str, Any]) -> None:
            cid = card['id']
            if card['status'] == 'started':
                started[cid] = card
                preamble = shown_text.take_entry() if shown_text is not None and record_history else {'content': ''}
                if (
                    (preamble.get('content', '').strip() or preamble.get('reasoning'))
                    and _should_emit_saved_reply(preamble)
                ):
                    await output(_saved_reply_event(preamble))
                params = card.get('params') or {}
                await output({'type': 'tool', 'status': 'started', 'tool_name': card['name'],
                              'tool_call_id': cid, 'params': _tool_preview(params)})
                steps = _harness_tools.extract_steps(card.get('name'), params, card.get('raw_name') or '')
                if steps:
                    emitted_steps[cid] = steps
                    await output({'type': 'run_steps', 'steps': steps})
                if gist_tracker is not None:
                    gist_tracker.record_tool(
                        card.get('name') or card.get('raw_name') or '',
                        params,
                        'started',
                        '',
                    )
                    gist_tracker.maybe_schedule()
                if record_history:
                    # Saved as it starts, in the order the calls start, as stopped
                    # until it finishes: a turn stopped mid-call keeps its card.
                    call_entry = {
                        'role': 'assistant', 'name': agent.name, 'type': 'tool_calls',
                        **preamble,
                        'tool_calls': [{'name': card['name'], 'tool_call_id': cid,
                                        'arguments': params}],
                    }
                    result_entry = {'role': 'tool', 'tool_call_id': cid, 'content': '',
                                    'outcome': {'status': 'stopped', 'text': ''}}
                    self.update_history([call_entry, result_entry])
                    saved[cid] = (call_entry, result_entry)
                return
            if cli_tools_ran is not None:
                cli_tools_ran[0] = True
            first = started.pop(cid, card)
            failed = card['status'] == 'error'
            result = card.get('result') or ''
            if failed and not str(result).strip():
                result = f'{card.get("name") or "Tool"} failed (no error message returned).'
            done_params = card.get('params') or first.get('params') or {}
            raw_name = card.get('raw_name') or first.get('raw_name') or ''

            async def _emit_done_live() -> None:
                done_steps = _harness_tools.extract_steps(card.get('name'), done_params, raw_name)
                prev_steps = emitted_steps.pop(cid, None)
                if done_steps and done_steps != prev_steps:
                    await output({'type': 'run_steps', 'steps': done_steps})
                if gist_tracker is not None:
                    gist_tracker.record_tool(
                        card.get('name') or raw_name or '',
                        done_params,
                        'error' if failed else 'done',
                        str(result or ''),
                    )
                    gist_tracker.maybe_schedule()

            if record_history and cid not in saved:
                preamble = shown_text.take_entry() if shown_text is not None else {'content': ''}
                if (
                    (preamble.get('content', '').strip() or preamble.get('reasoning'))
                    and _should_emit_saved_reply(preamble)
                ):
                    await output(_saved_reply_event(preamble))
                await output({'type': 'tool', 'status': 'error' if failed else 'completed', 'tool_name': card['name'],
                              'tool_call_id': cid, 'result': _tool_preview(result)})
                await _emit_done_live()
                # Never shown starting: the call and its result go in together.
                self.update_history([
                    {'role': 'assistant', 'name': agent.name, 'type': 'tool_calls',
                     **preamble,
                     'tool_calls': [{'name': card['name'], 'tool_call_id': cid,
                                     'arguments': done_params}]},
                    {'role': 'tool', 'tool_call_id': cid, 'content': result,
                     'outcome': {'status': 'error' if failed else 'success', 'text': result}},
                ])
                return
            await output({'type': 'tool', 'status': 'error' if failed else 'completed', 'tool_name': card['name'],
                          'tool_call_id': cid, 'result': _tool_preview(result)})
            await _emit_done_live()
            if record_history:
                entries = saved.pop(cid, None)
                if entries is None:
                    return
                # Updated in place by its id, so parallel calls keep their order.
                call_entry, result_entry = entries
                call_entry['tool_calls'][0]['arguments'] = done_params
                result_entry['content'] = result
                result_entry['outcome'] = {'status': 'error' if failed else 'success', 'text': result}

        return show

    def _cli_tool_caller(self, agent: 'Agent', interface: str, output: Callable, tool_context,
                         turn_folders: list, inherited_folders: tuple, record_history: bool | None = False,
                         turn_sandbox: bool = False, browser_turn: str = '',
                         shown_text: '_ShownText | None' = None, browser_offer: dict | None = None,
                         turn_device: Any = None, *, cli_tools_ran: list[bool] | None = None,
                         gist_tracker: Any = None, effective_llm: Any = None):
        """Runs one of the agent's tools for a coding agent CLI (providers/harness.py).

        The CLI calls it over MCP while its turn runs. The call goes through
        the same permission and approval checks, and shows the same tool cards,
        as a tool call from any other model. Returns (text, worked?, images).
        """
        # The browser turn this session itself began (given by the caller, never
        # looked up from what happens to be running around it: a helper called
        # during its parent's turn has no browser of its own). The CLI's calls can
        # arrive outside the turn's own context, so they are put back into it.
        from cognitrix.browser import act as _browser_act
        _browser_turn = str(browser_turn or '')
        # Likewise the task step's record of what its window tools did.
        from cognitrix.tasks import evidence as _step_evidence
        _evidence = _step_evidence.current()
        import uuid as _uuid

        async def call(name: str, arguments: dict[str, Any]) -> tuple[str, bool, list[str]]:
            from cognitrix.artifacts import reset_session, set_session
            from cognitrix.common.folders import reset_grant_sink, set_grant_sink
            from cognitrix.tools import misc as _misc
            from cognitrix.tools.utils import (
                ToolExecutionContext,
                reset_execution_context,
                set_execution_context,
            )

            tcid = f'cli_{_uuid.uuid4().hex[:16]}'
            shows_cards = interface in ('web', 'ws', 'task')
            from cognitrix.agents.base import _coords_normalized_for
            from cognitrix.providers import harness_tools as _harness_tools
            from cognitrix.sessions import run_preview as _run_preview

            _preview_default_norm = _coords_normalized_for(
                effective_llm if effective_llm is not None else getattr(agent, 'llm', None)
            )

            # The words the chat showed before this call go above its card.
            preamble = shown_text.take_entry() if shown_text is not None and record_history else {'content': ''}
            if shows_cards:
                if (
                    (preamble.get('content', '').strip() or preamble.get('reasoning'))
                    and _should_emit_saved_reply(preamble)
                ):
                    await output(_saved_reply_event(preamble))
                await output({'type': 'tool', 'status': 'started', 'tool_name': name,
                              'tool_call_id': tcid, 'params': _tool_preview(arguments)})
                steps = _harness_tools.extract_steps(name, arguments)
                if steps:
                    await output({'type': 'run_steps', 'steps': steps})
                preview_ev = _run_preview.build_preview_event(
                    name,
                    arguments if isinstance(arguments, dict) else None,
                    session_id=str(self.id) if getattr(self, 'id', None) is not None else None,
                    default_normalized=_preview_default_norm,
                )
                if preview_ev is not None:
                    await output(preview_ev)
            if gist_tracker is not None:
                gist_tracker.record_tool(name, arguments, 'started', '')
                gist_tracker.maybe_schedule()
            bound = tool_context or ToolExecutionContext()
            if cli_tools_ran is not None:
                cli_tools_ran[0] = True
            if turn_folders and not bound.folders:
                import dataclasses as _dc
                bound = _dc.replace(bound, folders=tuple(turn_folders))
            _swarm_lead_sid = _swarm_lead_session_id(self)
            if _swarm_lead_sid and not getattr(bound, 'lead_session_id', None):
                import dataclasses as _dc
                bound = _dc.replace(bound, lead_session_id=_swarm_lead_sid)
            if turn_sandbox and not bound.sandbox:
                import dataclasses as _dc
                bound = _dc.replace(bound, sandbox=True)
            # A chat on a paired PC: the shell and file tools lent to the CLI run there.
            if isinstance(turn_device, dict) and turn_device.get('id') and not bound.device:
                import dataclasses as _dc
                bound = _dc.replace(bound, device=turn_device['id'])
            # A chat that works in the person's browser: the CLI's window tools go there too.
            _browser_id = _browser_act.turn_browser_id(_browser_turn)
            if _browser_id and not getattr(bound, 'browser', None):
                import dataclasses as _dc
                bound = _dc.replace(bound, browser=_browser_id)
            _browser_owner = str((browser_offer or {}).get('owner')
                                 or (_browser_turn.split('#', 1)[0] if _browser_turn else ''))
            if (_browser_id or browser_offer) and _browser_owner and not getattr(bound, 'session_id', None) \
                    and not getattr(bound, 'run_id', None) and not _browser_owner.startswith('run:'):
                import dataclasses as _dc
                bound = _dc.replace(bound, session_id=_browser_owner)
            grant_token = set_grant_sink(
                self._folder_grant_sink(turn_folders) if turn_folders and not inherited_folders else None
            )
            artifact_token = set_session(str(self.id), str(agent.id), bound.user_id)
            execution_token = set_execution_context(bound)
            browser_token = _browser_act.enter_turn(_browser_turn) if _browser_id else None
            # The person's browser the window tools may follow the agent into (resilient_tool_wrapper).
            offer_token = _browser_act.enter_offer(browser_offer)
            evidence_token = _step_evidence.enter(_evidence)
            images_token, images = _misc.start_image_collection()
            item: dict[str, Any] = {}
            tool_call = {'name': name, 'tool_call_id': tcid, 'arguments': arguments}
            saved_result: dict[str, Any] | None = None
            if record_history:
                # Saved as it starts, with the words shown before it, and
                # stopped until it finishes (like the CLI's own cards): calls
                # the CLI runs side by side keep the order they started in,
                # and each result is filled in by its id. Reloading the chat
                # rebuilds the tool cards from these.
                saved_result = {'role': 'tool', 'tool_call_id': tcid, 'content': '',
                                'outcome': {'status': 'stopped', 'text': ''}}
                self.update_history([
                    {'role': 'assistant', 'name': agent.name, 'type': 'tool_calls',
                     **preamble, 'tool_calls': [dict(tool_call)]},
                    saved_result,
                ])
            try:
                result = await agent.call_tools([tool_call], interface=interface)
                if isinstance(result, dict) and result.get('result'):
                    item = result['result'][0]
                    if saved_result is not None:
                        messages = agent.process_prompt(result)
                        messages = messages if isinstance(messages, list) else [messages]
                        done = next((m for m in messages if isinstance(m, dict)
                                     and m.get('tool_call_id') == tcid), None)
                        if done is not None:
                            saved_result.clear()
                            saved_result.update(done)
            finally:
                reset_grant_sink(grant_token)
                reset_execution_context(execution_token)
                if browser_token is not None:
                    _browser_act.leave_turn(browser_token)
                _browser_act.leave_offer(offer_token)
                _step_evidence.leave(evidence_token)
                reset_session(artifact_token)
                _misc.end_image_collection(images_token)
                if shows_cards:
                    outcome = item.get('outcome')
                    worked = (outcome.get('status') == 'success') if isinstance(outcome, dict) \
                        else item.get('success') is True
                    preview = outcome.get('text', item.get('data', '')) if isinstance(outcome, dict) \
                        else item.get('data', 'Stopped')
                    await output({
                        'type': 'tool', 'status': 'completed' if worked else 'error', 'tool_name': name,
                        'tool_call_id': tcid, 'result': _tool_preview(preview), 'outcome': outcome,
                        'artifacts': (outcome or {}).get('artifacts', []),
                    })
                    if images:
                        preview_ev = await asyncio.to_thread(
                            _run_preview.build_preview_event,
                            name,
                            arguments if isinstance(arguments, dict) else None,
                            str(preview or ''),
                            images=images,
                            session_id=str(self.id) if getattr(self, 'id', None) is not None else None,
                            default_normalized=_preview_default_norm,
                        )
                    else:
                        preview_ev = _run_preview.build_preview_event(
                            name,
                            arguments if isinstance(arguments, dict) else None,
                            str(preview or ''),
                            session_id=str(self.id) if getattr(self, 'id', None) is not None else None,
                            default_normalized=_preview_default_norm,
                        )
                    if preview_ev is not None:
                        await output(preview_ev)
                    if gist_tracker is not None:
                        gist_tracker.record_tool(
                            name,
                            arguments,
                            'done' if worked else 'error',
                            str(preview or ''),
                        )
                        gist_tracker.maybe_schedule()
            return str(item.get('data', '')), item.get('success') is True, list(images)

        return call

    async def _note_written_file(self, agent: 'Agent', tool_context: Any, name: str | None, data: Any) -> None:
        """List a document the agent wrote on the person's Artifacts page."""
        try:
            from cognitrix.artifact_pages.store import record_written_file, written_path

            path = written_path(name, data)
            owner = self.user_id or getattr(tool_context, 'user_id', None)
            if not path or not owner:
                return
            await record_written_file(
                owner_id=str(owner), path=path, agent_id=str(getattr(agent, 'id', '') or ''),
                session_id='' if self.task_id else str(self.id), task_id=str(self.task_id or ''),
            )
        except Exception:
            logger.debug('Could not list a written file on the Artifacts page', exc_info=True)

    def _turn_sandbox(self, agent: 'Agent', interface: str, tool_context: Any = None) -> bool:
        """Whether this turn's shell and files work in the sandbox: the chat's
        own switch, else the agent's default. A helper turn follows the turn
        that called it. API keys never get it."""
        if getattr(tool_context, 'sandbox', False):
            return True
        if interface not in ('web', 'ws', 'task') or getattr(tool_context, 'restricted', False):
            return False
        from cognitrix.common.sandbox_work import sandbox_choice, take_chat_switch
        # A switch left from an earlier turn was saved when that turn ended
        # (_keep_sandbox_switch): the chat's stored choice is the one to use.
        take_chat_switch(self.id)
        choice = self.run_in_sandbox
        if choice is None:
            # A project set to the shared sandbox: its chats and tasks code there.
            from cognitrix.projects.context import get as _turn_project
            project = _turn_project()
            if project is not None and project.shared_sandbox:
                choice = True
        on, chosen = sandbox_choice(choice, agent)
        # The default (nobody chose) only moves the tools the agent already
        # has; it never hands an agent a shell it wasn't given.
        return on and (chosen or bool(_code_tool_names(agent)))

    async def _files_made(self, agent: 'Agent', interface: str, output: Callable, tool_context: Any,
                          turn_folders: list, inherited_folders: tuple, turn_sandbox: bool,
                          turn_device: Any, since: float, tool_rounds: int) -> list[dict[str, Any]]:
        """The files this turn made (cognitrix/produced_files): what the agent
        shared plus what turned up where it worked, for the shelf under the
        reply. Sent to the chat as a ``files_made`` event; kept on the turn's
        timing entry so a reloaded chat shows them too."""
        if interface not in ('web', 'ws', 'task') or tool_rounds <= 0 or getattr(tool_context, 'restricted', False):
            return []
        owner = self.user_id or getattr(tool_context, 'user_id', None)
        if not owner:
            return []
        try:
            from cognitrix.produced_files.service import files_made
            task_id = str(getattr(tool_context, 'task_id', None) or self.task_id or '')
            sandbox_ws = None
            if turn_sandbox:
                from cognitrix.common import sandbox_work as sw
                if sw.chat_switch(self.id) is not False and sw.sandbox_available():
                    sandbox_ws = sw.SandboxWork(owner, agent.id)
            device_id = str((turn_device or {}).get('id') or '') if isinstance(turn_device, dict) else ''
            if device_id and (turn_device or {}).get('read_only'):
                device_id = ''
            device_ctx = None
            if device_id:
                from cognitrix.computer.paired.turn import _project_folders
                device_ctx = {'session_id': self.id, 'agent_id': agent.id, 'task_id': task_id or None,
                              **_project_folders()}
            folders = list(inherited_folders or turn_folders or ())
            if not folders and not sandbox_ws and not device_id:
                from cognitrix.common.folders import legacy_default_folders
                folders = list(legacy_default_folders())
            made = await asyncio.wait_for(files_made(
                owner_id=str(owner), agent_id=str(agent.id or ''), session_id='' if task_id else str(self.id or ''),
                task_id=task_id, run_id=str(getattr(tool_context, 'run_id', None) or ''), since=since,
                folders=folders, sandbox_ws=sandbox_ws, device_id=device_id, device_ctx=device_ctx),
                AFTER_REPLY_STEP_TIMEOUT_S)
        except TimeoutError:
            logger.info('Listing the files this turn made took over %ss; skipped', AFTER_REPLY_STEP_TIMEOUT_S)
            return []
        except Exception:
            logger.debug('Could not list the files this turn made', exc_info=True)
            return []
        if made and interface in ('web', 'ws'):
            try:
                await output({'type': 'files_made', 'files': made})
            except Exception:
                logger.debug('Could not send the files this turn made', exc_info=True)
        return made

    async def _sandbox_review(self, agent: 'Agent', interface: str, output: Callable, tool_context: Any,
                              turn_folders: list, inherited_folders: tuple, record_history: bool | None) -> None:
        """End a sandbox turn with a review card for each folder whose copy in
        the sandbox has changes the person hasn't seen: the changed files, with
        buttons to copy them back or keep them there. Also keeps a Switch
        Computer For Code choice on the chat."""
        from cognitrix.common import sandbox_work as sw
        # The switch itself is kept when the turn ends (_keep_sandbox_switch).
        switched = sw.chat_switch(self.id)
        if switched is False or interface not in ('web', 'ws', 'task'):
            return
        if interface in ('web', 'ws') and not getattr(self, 'team_id', None):
            # An agent chat shows its changes live under the last reply and
            # in the side panel (cognitrix.file_changes), with these buttons.
            return
        folders = [f for f in turn_folders if getattr(f, 'name', '') != 'scratch']
        if not folders or not sw.sandbox_available():
            return
        ws = sw.SandboxWork(getattr(tool_context, 'user_id', None) or self.user_id, agent.id)
        try:
            projects = await asyncio.to_thread(sw.changes_to_review, ws, self.id, folders)
        except Exception:
            logger.debug('Could not check the sandbox for changes to review', exc_info=True)
            return
        if not projects:
            return
        call = self._cli_tool_caller(agent, interface, output, tool_context, turn_folders, inherited_folders,
                                     record_history, True)
        for name in projects[:3]:
            try:
                await call('sandbox_changes', {'project': name, 'show_diff': False, 'review': True})
            except Exception:
                logger.debug('Could not show the sandbox review card', exc_info=True)

    async def _keep_sandbox_switch(self) -> None:
        """A Switch Computer For Code made in this turn is the chat's choice
        from now on: saved once, on its own, when the turn ends (however it
        ends), so it isn't played again over a pick the person makes later."""
        from cognitrix.common.sandbox_work import take_chat_switch

        try:
            switched = take_chat_switch(self.id)
            if switched is None or not getattr(self, 'id', None):
                return
            await type(self).update_one({'id': str(self.id)}, {'run_in_sandbox': switched})
            self.run_in_sandbox = switched
            self.mark_saved('run_in_sandbox')
        except Exception:  # noqa: BLE001 - the turn's own result stands
            logger.debug('Could not keep the sandbox switch', exc_info=True)

    def _own_computer_context(self, agent: 'Agent', tool_context: Any) -> Any:
        """A helper's context without its caller's default sandbox, for an agent
        set to work on the person's own computer (Agent.code_on_my_computer, the
        Operator): a caller that is in the sandbox only by default doesn't move
        it there. Only this chat's own switch does (Run in sandbox, saved by
        tools/chats._sandbox_switch when the caller's chat chose the sandbox)."""
        if not getattr(tool_context, 'sandbox', False) or not getattr(agent, 'code_on_my_computer', False) \
                or self.run_in_sandbox is True:
            return tool_context
        import dataclasses
        if not dataclasses.is_dataclass(tool_context):
            return tool_context
        return dataclasses.replace(tool_context, sandbox=False)

    def _sandbox_chosen(self, agent: 'Agent') -> bool:
        from cognitrix.common.sandbox_work import sandbox_choice
        return sandbox_choice(self.run_in_sandbox, agent)[1]

    def _turn_folders(self, agent: 'Agent', interface: str) -> list:
        """This chat's working folders, copying the agent's defaults on first use.

        A new chat starts with only its private scratch folder unless the agent
        has its own default folders. CLI and compat turns keep the app's working
        folder (an empty list).
        """
        if interface not in ('web', 'ws', 'task', 'acp'):
            return []
        from cognitrix.common.folders import (
            folders_to_dicts,
            normalize_folders,
            scratch_folder,
        )
        source = self.folders
        if source is None:
            # A chat in a project starts in the project's folders, not the
            # agent's own defaults: a project is one scope.
            from cognitrix.projects.context import get as _turn_project
            project = _turn_project()
            if project is not None and project.folders:
                source = [dict(f) for f in project.folders]
            else:
                source = list(getattr(agent, 'folders', None) or [])
        folders = normalize_folders(source, validate=False, scratch=self.scratch_path())
        if not folders:
            folders = [scratch_folder(self.scratch_key())]
        defaulted = self.folders is None
        self.folders = folders_to_dicts(folders)
        if defaulted and getattr(self, 'id', None):
            # Defaults, not a pick: kept only while the chat has none of its own
            # (_save_default_folders), never written over a pick made meanwhile.
            self.mark_saved('folders')
            object.__setattr__(self, '_folders_defaulted', True)
        return folders

    async def _save_default_folders(self) -> None:
        """Store the folders a first turn copied in, if the chat still has none."""
        try:
            row = await self._db().find_one(self.table_name(), self._where(), projection=['folders'])
            if row is not None and row.get('folders') in (None, '', 'null'):
                await type(self).update_one({'id': str(self.id)}, {'folders': self.folders})
        except Exception:  # noqa: BLE001 - the turn uses them anyway; the next one copies them again
            logger.debug('Could not keep the chat default folders', exc_info=True)

    def scratch_key(self) -> str:
        return f"task-{self.task_id}" if self.task_id else f"chat-{self.id or 'new'}"

    def scratch_path(self) -> str:
        """This chat's own scratch folder (the only scratch folder it may list)."""
        from cognitrix.common.folders import scratch_path
        return str(scratch_path(self.scratch_key()))

    def _swarm_lead_session_id(self) -> str | None:
        return _swarm_lead_session_id(self)

    def _live_turn_folders_fn(self, turn_folders: list, inherited_folders: tuple,
                              tool_context: Any, project: Any):
        """Return a callable producing this turn's up-to-date folders, including
        apps and project repository checkouts (including ones opened mid-turn)."""
        from cognitrix.common import folders as folder_paths

        lead_sid = getattr(tool_context, 'lead_session_id', None) or _swarm_lead_session_id(self)
        restricted = bool(getattr(tool_context, 'restricted', False))
        device_host = bool(getattr(tool_context, 'device_host', False))
        look_only = bool(getattr(tool_context, 'read_only', False))

        def live() -> tuple:
            base = tuple(inherited_folders or turn_folders or ())
            if not base:
                return ()
            expanded = folder_paths.with_apps_folder(base, restricted=restricted, device_host=device_host)
            if look_only:
                expanded = folder_paths.read_only(expanded)
            return folder_paths.with_repo_folders(
                expanded, ctx=tool_context, project=project, lead_session_id=lead_sid,
            )

        return live

    def _cli_approver(self, agent: 'Agent', label: str, interface: str, turn_folders: list,
                      inherited_folders: tuple, *, live_folders: Any = None):
        """Answers what a coding agent CLI asks about (providers/harness.py). A
        folder outside the chat it wants to read can be added to the chat (not
        by a helper agent, whose folders are its caller's), or allowed for the
        rest of the turn."""
        from cognitrix.common import folders as folder_paths

        reads: list[str] = []
        # Not in a team chat: each teammate's turn runs in a stand-in for the
        # saved chat, so a folder added there wouldn't stay. Allow once only.
        grant = (self._folder_grant_sink(turn_folders)
                 if not inherited_folders and not getattr(self, 'team_id', None) else None)
        # Where the CLI starts (providers/harness.py), fixed for the turn: a
        # folder added later doesn't move the running CLI.
        start = list(inherited_folders or turn_folders or ())
        primary = next((f for f in start if getattr(f, 'primary', False)), start[0] if start else None)
        base = primary.root if primary is not None else folder_paths.primary_folder()

        def approve(name: str, params: dict[str, Any]):
            current = tuple(live_folders()) if callable(live_folders) else tuple(inherited_folders or turn_folders or ())
            return agent.manager.approve_cli_action(
                label, name, params, interface=interface,
                folders=current, on_grant=grant, turn_reads=reads,
                base=base)
        return approve

    def _access_grant_sink(self):
        """Save what the person allowed with Request Access on this chat."""
        from cognitrix.tools.access import merge_grant

        def sink(kind: str, name: str) -> None:
            self.granted_access = merge_grant(getattr(self, 'granted_access', None), kind, name)
        return sink

    def _folder_grant_sink(self, turn_folders: list):
        """Apply an approved Request Folder to this chat (and this turn)."""
        from cognitrix.common.folders import folders_to_dicts, merge_folder

        def sink(folder) -> None:
            updated = merge_folder(turn_folders, folder)
            turn_folders[:] = updated
            self.folders = folders_to_dicts(updated)
        return sink


def _swarm_lead_session_id(session: Any) -> str | None:
    started = getattr(session, 'started_by', None) or {}
    if isinstance(started, dict) and started.get('via') == 'swarm' and started.get('session_id'):
        return str(started['session_id'])
    return None


class SessionManager:
    """Manager for Session business logic"""

    def __init__(self, session: Session):
        self.session = session

    # Provide a convenience creator to match the uniform API requested.
    @staticmethod
    async def create(agent_id: str | None = None, team_id: str | None = None, task_id: str | None = None, user_id: str | None = None) -> 'Session':
        session = Session(
            agent_id=agent_id,
            team_id=team_id,
            task_id=task_id,
            user_id=user_id,
        )
        await session.save()
        return session

# Note: the previous SessionManager.__call__ was a near-duplicate of
# Session.__call__ and had no callers; the single turn loop now lives in
# Session.__call__. SessionManager keeps only create() + the manager property.

# ---------------------------------------------------------------------------
# Attach SessionManager helpers to the Session model so that all management
# logic lives in SessionManager while existing call-sites can still use
# Session.load / list_sessions etc.
# ---------------------------------------------------------------------------

def _session_manager(self: Session) -> 'SessionManager':  # type: ignore[name-defined]
    return SessionManager(self)

Session.manager = property(_session_manager)  # type: ignore[attr-defined]

# Delegate class-level helpers
Session.load = staticmethod(Session.load)  # already exists, keep for compatibility
Session.list_sessions = staticmethod(Session.list_sessions)  # type: ignore[attr-defined]
# Note: Session.delete stays a classmethod (delete-by-id); do not re-wrap it.
