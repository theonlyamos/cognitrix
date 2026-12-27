"""Chats that agents start: a new conversation that runs in the background.

An agent can open a chat with itself or another agent, send it a first
message and carry on. The chat is an ordinary conversation owned by the same
person: it shows in their chat list (labelled with the agent that started
it), they can open it, watch it run and answer its approvals there. When the
reply is ready it can be sent back to the chat that started it, so two agents
can talk with each other.

Limits keep this from running away: chats started by agents can only nest
``MAX_DEPTH`` levels, a person has at most ``max_running()`` agent
chats working at once, and each agent chat takes at most ``MAX_EXCHANGES``
messages from agents (replies sent back count too).
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from cognitrix.sessions import runs as chat_runs

logger = logging.getLogger('cognitrix.log')

MAX_DEPTH = 2


def background_turn_timeout() -> float | None:
    """Most seconds a whole background reply may take; None for no limit.

    These replies (chats agents start, board wake-ups, replies picked up after
    a restart, chat apps) used to share the API's 5 minutes, which stopped
    real work part-way. Each tool call has its own time limit and the reply
    can be stopped from the chat, so by default the reply itself has none.
    """
    from cognitrix.app_settings import get as app_setting

    try:
        value = float(app_setting('COGNITRIX_CHAT_TURN_TIMEOUT', '') or 0)
    except (TypeError, ValueError):
        value = 0.0
    return value if value > 0 else None
# Default for how many agent chats (helpers) one person has working at once;
# Settings > Advanced > Main assistant changes it (max_running()).
MAX_RUNNING_PER_USER = 10


def max_running() -> int:
    """How many agent chats one person may have working at once (1-50)."""
    from cognitrix.app_settings import get as app_setting

    try:
        value = int(float(app_setting('COGNITRIX_MAX_HELPERS', '') or MAX_RUNNING_PER_USER))
    except (TypeError, ValueError):
        value = MAX_RUNNING_PER_USER
    return max(1, min(50, value))
MAX_EXCHANGES = 6
MESSAGE_MAX_CHARS = 8000
REPLY_PREVIEW_CHARS = 4000
# How long a reply waits for the chat that started it to be free.
REPORT_WAIT_SECONDS = 600.0
REPORT_POLL_SECONDS = 2.0

# Marks a reply delivered back to the chat that started it, so a run of
# agent-only turns can be counted from the saved history.
REPORT_PREFIX = '[Agent chat reply] '

# Strong references: a bare create_task can be garbage collected mid-turn.
_TASKS: set[asyncio.Task] = set()


class AgentChatError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def last_reply(session: Any) -> str:
    """The text of the newest assistant message in the latest turn, or ''."""
    for entry in reversed(getattr(session, 'chat', None) or []):
        role = str(entry.get('role') or '').lower()
        if role == 'user':
            if entry.get('type') in ('text', None):
                break
            continue
        if role != 'assistant' or entry.get('turn_error'):
            continue
        content = entry.get('content')
        if isinstance(content, str) and content.strip():
            return content.strip()
    return ''


def depth_of(session: Any) -> int:
    started_by = getattr(session, 'started_by', None) or {}
    try:
        return int(started_by.get('depth') or 0)
    except (TypeError, ValueError):
        return 0


def running_agent_chats(user_key: str) -> int:
    # Swarm workers have their own limits (cognitrix/swarms).
    return sum(1 for run in chat_runs.active_runs(user_key)
               if run.started_by_agent and not run.swarm_id)


def is_running(user_key: str, session_id: str) -> bool:
    run = chat_runs.get_run(user_key, session_id)
    return bool(run and run.running)


async def create_chat(user_key: str, agent: Any, started_by: dict[str, Any],
                      folders: list[dict[str, Any]] | None = None, *, computer: str = '',
                      project_id: str = '', caller_limit: str | None = None, runs_on: str | None = None,
                      extra: dict[str, Any] | None = None) -> Any:
    """Make a new chat owned by ``user_key`` with ``agent``.

    ``folders`` are the working folders of the chat that started this one. A
    hand-off is about the same files, and without them the new chat would only
    have an empty scratch folder. Both chats belong to the same person.
    ``computer`` is the paired computer it works on and ``project_id`` the
    project of the chat that started it (whose limits, such as the folders of
    a paired PC it may use, apply to this one too). Both are in the first save.
    A scheduler passes the original caller's limit when it creates the chat later.
    ``extra`` sets other chat fields before the first save (Start Project Chat:
    run_in_sandbox, project_team).
    """
    from cognitrix.session_ownership import claim_new
    from cognitrix.sessions.base import Session

    session = Session(agent_id=str(agent.id), user_id=user_key, started_by=started_by)
    if folders:
        session.folders = [dict(f) for f in folders if isinstance(f, dict)]
    if computer:
        session.computer = str(computer)
    if project_id:
        session.project_id = str(project_id)
    if runs_on:
        session.runs_on = str(runs_on)  # another device of the person's group runs its turns
    for key, value in (extra or {}).items():
        setattr(session, key, value)
    # Started from a chat app, email, a shared chat, a public link or an API key: the new chat keeps
    # that turn's limits, though it runs later as the owner (cognitrix/safety/caller_limits.py).
    from cognitrix.safety.caller_limits import of_turn
    limit = of_turn() if caller_limit is None else caller_limit
    if limit:
        session.caller_limit = limit
    await session.save()
    try:
        await claim_new(str(session.id), user_key, str(agent.id))
    except BaseException:
        await Session.delete_many({'id': str(session.id)})
        raise
    return session


class _Forwarded(Exception):
    """The turn ran on another device (its last event is already set)."""


def run_in_background(
    user_key: str,
    agent: Any,
    session: Any,
    text: str,
    *,
    on_done: Callable[[str, str], Awaitable[None]] | None = None,
    setup: Callable[[], None] | None = None,
    tool_context: Any = None,
    swarm_id: str = '',
    caller_limit: str | None = None,
    attended: bool = False,
    force_local: bool = False,
    bypass_permissions: bool = False,
    recovery_kind: str = '',
    attachments: dict[str, Any] | None = None,
) -> chat_runs.ChatRun:
    """Run one turn of ``session`` as a background task the page can follow.

    ``on_done(status, reply)`` runs after the turn ends, with status
    complete / stopped / error. ``setup`` runs first inside the turn's own
    context (to set context variables for it). ``tool_context`` replaces the
    turn's default authority. A device receiving a turn uses ``force_local``
    to run it here without changing the chat's saved device selection.
    ``attachments``: pictures and files sent with the message, as a chat turn
    takes them (sessions/base.py).
    """
    run = chat_runs.start_run(
        user_key, str(agent.id), str(session.id), prompt=text,
        history_len=len(getattr(session, 'chat', None) or []),
    )
    run.started_by_agent = not attended
    run.follows_up = not attended
    run.swarm_id = swarm_id
    run.caller_limit = (getattr(session, 'caller_limit', None) or '') if caller_limit is None else caller_limit

    def stop_before_start() -> bool:
        # Cancelling an unscheduled task would skip its terminal event and
        # report-back callback, leaving the chat registered as running.
        run.finish({'type': 'turn_stopped', 'content': '', 'session_id': run.session_id})
        return True

    run.stop = stop_before_start
    # A fresh context: the new chat must not inherit the starting turn's
    # approval prompt, question channel or tool authority.
    task = asyncio.get_running_loop().create_task(
        _turn(user_key, agent, session, text, run, on_done, setup, tool_context,
              attended=attended, force_local=force_local, bypass_permissions=bypass_permissions,
              recovery_kind=recovery_kind, attachments=attachments),
        context=contextvars.Context(),
    )
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return run


async def _turn(
    user_key: str,
    agent: Any,
    session: Any,
    text: str,
    run: chat_runs.ChatRun,
    on_done: Callable[[str, str], Awaitable[None]] | None,
    setup: Callable[[], None] | None = None,
    tool_context: Any = None,
    *,
    attended: bool = False,
    force_local: bool = False,
    bypass_permissions: bool = False,
    recovery_kind: str = '',
    attachments: dict[str, Any] | None = None,
) -> None:
    from cognitrix.questions.broker import QuestionTurnContext, question_turn_ctx
    from cognitrix.safety.approval_gate import web_turn_ctx
    from cognitrix.tools.utils import ToolExecutionContext, signed_in_host_process_mode

    sid = str(session.id)

    async def output(payload: Any = None, *args, **kwargs) -> None:
        if isinstance(payload, dict):
            run.record({**payload, 'session_id': sid})

    async def emit(event: dict[str, Any]) -> None:
        # Nobody may be looking at this chat: an approval it asks for is
        # listed in the Inbox and sent as a notification (approval_alerts).
        run.record({**event, 'session_id': sid})

    from cognitrix.safety.permissions import unattended_turn

    unattended_turn.set(not attended)  # this task has its own context
    approval_token = web_turn_ctx.set({
        'emit': emit, 'session_id': sid, 'bypass': attended and not run.caller_limit and bypass_permissions,
        'user_key': user_key,
        'agent_name': getattr(agent, 'name', '') or '',
        # Limits of whoever started this chat (or a turn in it), kept across turns.
        'caller_limit': run.caller_limit,
    })
    question_token = question_turn_ctx.set(QuestionTurnContext(
        emit=emit, session_id=sid, stream_id=f'agent-chat-{sid}', user_key=user_key,
        allow_auto_submit=bool(attended),
    ))
    terminal: dict[str, Any] = {'type': 'turn_complete', 'content': '', 'session_id': sid}
    # Replies from chats it started, and the person's own messages, reach a
    # running turn between its tool rounds.
    chat_runs.current_run.set(run)  # this task has its own context
    timeout = background_turn_timeout()
    remote_reply: str | None = None
    remote_unsent: list[dict[str, Any]] = []
    follow_up_session = session
    from cognitrix.devices import turns as device_turns

    try:
        if not run.running:
            raise asyncio.CancelledError
        run.stop = asyncio.current_task().cancel
        run.steerable = True
        run_on = None if force_local else device_turns.runs_elsewhere(session)
        if run_on and (tool_context is not None or setup is not None or run.swarm_id):
            # These carry local capabilities such as a helper's read-only folders,
            # linked browser or worker coordination. Rebuilding owner defaults on
            # another machine would lose those limits.
            raise AgentChatError('device_context', 'This turn uses permissions or resources specific to this '
                                 f'device. To continue, {device_turns.PICK_HERE}.')
        if setup is not None:
            timeout = setup() or timeout
        if run_on:
            # This chat runs on another of the person's devices: the turn
            # goes there, its output comes back here as it runs.
            terminal = await asyncio.wait_for(device_turns.forward(run_on, session, text, emit, {
                'caller_limit': run.caller_limit, 'attended': attended, 'recovery_kind': recovery_kind,
                'bypass_permissions': bypass_permissions,
            }), timeout=timeout)
            remote_reply = str(terminal.pop('reply', '') or '')
            if run.follows_up and terminal.get('type') != 'turn_stopped':
                remote_unsent = terminal.pop('unsent', [])
                if remote_unsent or run.inbox:
                    # The executor has synced its history back. Keep this run
                    # registered while fetching the row for its continuation.
                    from cognitrix.sessions.base import Session

                    follow_up_session = await Session.get(sid)
                    if follow_up_session is None:
                        terminal = {'type': 'error', 'content': 'The chat was deleted before its remaining '
                                    'messages could run.', 'session_id': sid}
            raise _Forwarded
        if recovery_kind:
            from cognitrix.sessions import resume as chat_resume

            chat_resume.track(run, recovery_kind, prompt=text if isinstance(text, str) else '',
                              defer_end=on_done is not None)
        await asyncio.wait_for(
            session(text, agent, interface='web', stream=True, output=output,
                    wsquery={'type': 'generate', 'action': 'chat_message'},
                    **({'attachments': attachments} if attachments else {}),
                    tool_context=tool_context or ToolExecutionContext(
                        session_id=sid, user_id=user_key, agent_id=str(agent.id),
                        host_process_mode=signed_in_host_process_mode(),
                    )),
            timeout=timeout,
        )
        failed = getattr(session, 'last_turn_error', None)
        if failed:
            # The model call failed (the turn closed with "[No answer ...]"):
            # an error, never a finished turn with that text as its reply.
            terminal = {'type': 'error', 'content': str(failed), 'session_id': sid}
    except _Forwarded:
        pass
    except asyncio.CancelledError:
        terminal = {'type': 'turn_stopped', 'content': '', 'session_id': sid}
    except TimeoutError:
        run.error_kind = 'timeout'
        terminal = {'type': 'error', 'content': 'timed out', 'session_id': sid}
        try:
            await session.save()
        except Exception:
            logger.exception('Could not save chat %s after a timeout', sid)
    except Exception as exc:
        logger.exception('Agent-started chat turn failed')
        from cognitrix.devices.calls import CallError

        if isinstance(exc, CallError):
            run.error_kind = 'device_call'
        elif isinstance(exc, AgentChatError):
            run.error_kind = 'agent_chat'
        terminal = {'type': 'error', 'content': str(exc), 'session_id': sid}
    finally:
        web_turn_ctx.reset(approval_token)
        question_turn_ctx.reset(question_token)
        from cognitrix.sessions import resume as chat_resume

        # Read before finish(): finishing drops a non-deferred run from _TRACKED.
        tracked_kind = chat_resume.tracked_kind(run)
        follow_kind = recovery_kind or tracked_kind
        run.finish(terminal)
    try:
        if run.forwarded_from and run.unsent and not run.follows_up:
            # A disconnected browser can recover its unread steering on reopen.
            # Only update this field; the executor has saved the actual history.
            from cognitrix.sessions.base import Session

            await Session.update_one({'id': sid}, {'pending_messages': list(run.unsent)})
        if tracked_kind and run.status != 'complete' and chat_resume.is_shutting_down():
            # The engine is stopping: the turn was interrupted, not stopped or
            # failed. Its lease stays open (finish() keeps it) for the next
            # engine, which reports the real outcome.
            return
        unread = [*run.unsent, *remote_unsent]
        if run.follows_up and unread and run.status != 'stopped' and follow_up_session is not None:
            # Arrived too late for this turn: they start the next one, which
            # then reports back in this one's place.
            follow_up = '\n\n'.join(str(m.get('content') or '') for m in unread)
            run_in_background(user_key, agent, follow_up_session, follow_up, on_done=on_done, setup=setup,
                              tool_context=tool_context, swarm_id=run.swarm_id, caller_limit=run.caller_limit,
                              attended=attended, force_local=force_local, bypass_permissions=bypass_permissions,
                              recovery_kind=follow_kind)
            return
        if on_done is not None:
            try:
                reply = (remote_reply if remote_reply is not None else last_reply(session)) \
                    if run.status == 'complete' else ''
                await on_done(run.status, reply)
            except Exception:
                logger.exception('Follow-up for chat %s failed', sid)
    finally:
        chat_resume.finish(run)


_REPORT_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}


def _report_lock(user_key: str, session_id: str) -> asyncio.Lock:
    key = (user_key, session_id)
    lock = _REPORT_LOCKS.get(key)
    if lock is None:
        lock = _REPORT_LOCKS[key] = asyncio.Lock()
    return lock


def reports_since_person(session: Any) -> int:
    """Replies delivered back into this chat since the person last wrote in it."""
    count = 0
    for entry in reversed(getattr(session, 'chat', None) or []):
        if str(entry.get('role') or '').lower() != 'user':
            continue
        content = entry.get('content')
        if isinstance(content, list):
            content = ' '.join(str(p.get('text') or '') for p in content if isinstance(p, dict))
        if not str(content or '').startswith(REPORT_PREFIX):
            break
        count += 1
    return count


async def _alert_once(user_key: str, session_id: str, title: str, message: str) -> None:
    """An Inbox alert for a chat, unless one for it is still unread."""
    from cognitrix.tasks.automation import AgentNotification, create_notification

    rows = await AgentNotification.find({'user_id': user_key, 'session_id': session_id}) or []
    if any(not row.read_at for row in rows):
        return
    await create_notification(user_key, title, message, session_id=session_id)


async def bump_exchanges(session: Any, *, caller_limit: str = '') -> int:
    """Count one more agent message in this chat; refuse past the limit."""
    from cognitrix.sessions.base import Session

    started_by = dict(getattr(session, 'started_by', None) or {})
    count = int(started_by.get('exchanges') or 0)
    if count >= MAX_EXCHANGES:
        raise AgentChatError(
            'too_many_messages',
            f'This chat already had {MAX_EXCHANGES} messages from agents. '
            'Ask the person before going further.')
    started_by['exchanges'] = count + 1
    session.started_by = started_by
    fields: dict[str, Any] = {'started_by': started_by}
    # Recovery needs the limit before a new turn reaches its first checkpoint.
    if caller_limit and caller_limit != session.caller_limit:
        fields['caller_limit'] = caller_limit
        session.caller_limit = caller_limit
    await Session.update_one({'id': str(session.id)}, fields)
    return count + 1


def send_turn(
    user_key: str,
    agent: Any,
    session: Any,
    text: str,
) -> chat_runs.ChatRun:
    """Run a message from an agent in a chat it started, then report back."""
    started_by = getattr(session, 'started_by', None) or {}

    async def done(status: str, reply: str) -> None:
        if started_by.get('report_back'):
            await report_back(user_key, agent, session, status, reply)
        elif status == 'complete':
            await _alert_once(user_key, str(session.id), f'{agent.name} finished a chat',
                              reply[:300] or 'The chat finished.')

    return run_in_background(user_key, agent, session, text, on_done=done, recovery_kind='agent')


QUEUE_WAIT_SECONDS = 24 * 3600.0
_QUEUE_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}
_QUEUED: set[asyncio.Task] = set()


def queued_for(user_key: str, session_id: str) -> int:
    """Agent messages waiting for this chat's turn to end."""
    return sum(1 for task in _QUEUED if task.get_name() == f'queued:{user_key}:{session_id}' and not task.done())


def steer_turn(user_key: str, session: Any, text: str, caller_limit: str | None = None) -> bool:
    """Put an agent's message into a chat's running turn, the way a person's
    message sent mid-turn is. False when the turn can't take it (it does not
    read messages, or too many are waiting); the caller queues it then."""
    run = chat_runs.get_run(user_key, str(session.id))
    if run is None or not run.can_steer_report(caller_limit):
        return False
    try:
        return run.steer(text, source='agent') is not None
    except Exception:
        logger.debug('Could not steer a message into chat %s', session.id, exc_info=True)
        return False


def queue_turn(user_key: str, agent: Any, session: Any, text: str, *, sender: str = 'An agent') -> asyncio.Task:
    """Send an agent's message to a chat once its running turn ends. Queued
    messages for one chat go in the order they were sent.

    A message that can't be sent is never dropped quietly: the person gets an
    Inbox alert when the chat was stopped (a queued message must not restart a
    chat the person just stopped), was deleted, or stayed busy for a day. The
    queue lives in memory, so it does not outlast a restart of the app.
    """
    from cognitrix.sessions.base import Session

    sid = str(session.id)
    key = (user_key, sid)
    lock = _QUEUE_LOCKS.get(key)
    if lock is None:
        lock = _QUEUE_LOCKS[key] = asyncio.Lock()

    # The turn that was running when the message was queued, read now: the
    # task below may first run after the person has already stopped it.
    at_queue = chat_runs.get_run(user_key, sid)
    held: list[Any] = [at_queue if at_queue is not None and at_queue.running else None]

    async def dropped(why: str) -> None:
        try:
            await _alert_once(user_key, sid, f"{sender}'s message to {agent.name} was not sent",
                              f'{why} The message: {text[-300:]}')
        except Exception:
            logger.exception('Could not alert about a dropped queued message for chat %s', sid)

    async def later() -> None:
        async with lock:
            waited = 0.0
            while waited < QUEUE_WAIT_SECONDS:
                waiting_on, held[0] = held[0], None
                if waiting_on is None:
                    waiting_on = chat_runs.get_run(user_key, sid)
                    if waiting_on is not None and not waiting_on.running:
                        waiting_on = None  # an older turn: only one we waited out counts
                while is_running(user_key, sid) and waited < QUEUE_WAIT_SECONDS:
                    await asyncio.sleep(REPORT_POLL_SECONDS)
                    waited += REPORT_POLL_SECONDS
                if is_running(user_key, sid):
                    break
                if waiting_on is not None and waiting_on.status == 'stopped':
                    return await dropped('The chat was stopped before its turn came.')
                # The same lock report-backs take, so the two can't both see
                # the chat free and start a turn.
                async with _report_lock(user_key, sid):
                    if is_running(user_key, sid):
                        continue
                    fresh = await Session.get(sid)
                    if fresh is None or str(fresh.user_id or '') != user_key:
                        return await dropped('The chat no longer exists.')
                    try:
                        send_turn(user_key, agent, fresh, text)
                    except chat_runs.RunBusy:
                        # Another turn (the person's own message) got in first: wait for it.
                        await asyncio.sleep(REPORT_POLL_SECONDS)
                        waited += REPORT_POLL_SECONDS
                        continue
                return
            await dropped('The chat stayed busy for a day.')

    def done(task: asyncio.Task) -> None:
        _QUEUED.discard(task)
        if not lock.locked() and not any(t.get_name() == task.get_name() for t in _QUEUED):
            _QUEUE_LOCKS.pop(key, None)
        if not task.cancelled() and task.exception() is not None:
            logger.error('A queued message for chat %s failed', sid, exc_info=task.exception())

    task = asyncio.create_task(later(), name=f'queued:{user_key}:{sid}')
    _QUEUED.add(task)
    task.add_done_callback(done)
    return task


async def report_back(user_key: str, agent: Any, session: Any, status: str, reply: str) -> None:
    """Send a chat's reply to the chat that started it, as a new turn there."""
    from cognitrix.agents.access import find_visible_agent
    from cognitrix.sessions.base import Session

    started_by = getattr(session, 'started_by', None) or {}
    parent_id = str(started_by.get('session_id') or '')
    parent_agent_id = str(started_by.get('agent_id') or '')
    if not parent_id or not parent_agent_id or status == 'stopped':
        return
    parent_agent = await find_visible_agent(user_key, agent_id=parent_agent_id)
    if parent_agent is None:
        return

    # One delivery at a time per chat: two children finishing together must
    # not both see it idle and run overlapping turns on the same history.
    async with _report_lock(user_key, parent_id):
        steered = await _steer_report(user_key, agent, parent_agent, parent_id, session, status, reply)
        if steered:
            return
        waited = 0.0
        while is_running(user_key, parent_id) and waited < REPORT_WAIT_SECONDS:
            await asyncio.sleep(REPORT_POLL_SECONDS)
            waited += REPORT_POLL_SECONDS
        if is_running(user_key, parent_id):
            logger.info('Chat %s stayed busy; reply from chat %s not delivered', parent_id, session.id)
            return
        parent = await Session.get(parent_id)
        if parent is None or str(parent.agent_id or '') != parent_agent_id or str(parent.user_id or '') != user_key:
            return
        if reports_since_person(parent) >= MAX_EXCHANGES:
            # Agents have gone back and forth long enough without the person.
            await _alert_once(user_key, parent_id, f'{agent.name} replied to {parent_agent.name}',
                              'Agents paused after several replies in a row. Open the chat to carry on.')
            return
        _deliver(user_key, agent, parent_agent, parent, session, status, reply)


def _report_text(agent: Any, session: Any, status: str, reply: str) -> str:
    if status == 'complete':
        body = reply[:MESSAGE_MAX_CHARS] or '(no reply)'
        return (f'{REPORT_PREFIX}{agent.name} (agent) replied in the chat you started (chat id {session.id}):\n\n{body}\n\n'
                'Carry on with what you were doing. Only use Message Chat if you need something more '
                'from it; do not reply just to thank it or confirm.')
    return (f'{REPORT_PREFIX}The chat you started with {agent.name} (chat id {session.id}) failed before it replied. '
            'Tell the person if it matters.')


async def _steer_report(user_key: str, agent: Any, parent_agent: Any, parent_id: str, session: Any,
                        status: str, reply: str) -> bool:
    """Hand the report to the parent chat's running turn, if it has one that
    reads messages. Returns True when the report was handled (steered in, or
    held back because agents have replied too many times in a row)."""
    from cognitrix.sessions.base import Session

    run = chat_runs.get_run(user_key, parent_id)
    if run is None or not run.can_steer_report(getattr(session, 'caller_limit', None)):
        return False
    parent = await Session.get(parent_id)
    if parent is None:
        return False
    if _reports_in_a_row(parent, run) >= MAX_EXCHANGES:
        await _alert_once(user_key, parent_id, f'{agent.name} replied to {parent_agent.name}',
                          'Agents paused after several replies in a row. Open the chat to carry on.')
        return True
    try:
        return run.steer(_report_text(agent, session, status, reply), source='agent') is not None
    except Exception:
        return False


def _reports_in_a_row(parent: Any, run: chat_runs.ChatRun) -> int:
    """Like reports_since_person, but also counting what the running turn
    started with, has read, and has waiting, none of which is saved yet."""
    count = reports_since_person(parent)
    for text in [run.prompt, *(m.content for m in run.read), *(m.content for m in run.inbox)]:
        count = count + 1 if str(text or '').startswith(REPORT_PREFIX) else 0
    return count


def _deliver(user_key: str, agent: Any, parent_agent: Any, parent: Any, session: Any,
             status: str, reply: str) -> None:
    parent_id = str(parent.id)
    text = _report_text(agent, session, status, reply)

    async def told(parent_status: str, parent_reply: str) -> None:
        # The person may not be looking at the chat that just woke up.
        if parent_status != 'complete':
            return
        await _alert_once(user_key, parent_id, f'{parent_agent.name} heard back from {agent.name}',
                          parent_reply[:300] or 'Open the chat to see the reply.')

    run_in_background(user_key, parent_agent, parent, text, on_done=told,
                      caller_limit=getattr(session, 'caller_limit', None) or None)


async def deliver_report(user_key: str, parent_agent_id: str, parent_id: str, text: str, *,
                         sender: str, wait_seconds: float = REPORT_WAIT_SECONDS,
                         on_done: Callable[[str, str], Awaitable[None]] | None = None,
                         extra_tools: list[Any] | None = None, caller_limit: str | None = None) -> str:
    """Hand ``text`` (which must start with REPORT_PREFIX) to a chat as news
    from agents it started: steered into its running turn when it has one,
    else as a new turn once the chat is free.

    ``on_done`` replaces the default follow-up of a new turn (an Inbox alert
    with the reply). ``extra_tools`` are given to that turn's agent only,
    e.g. Notify Me so it can decide to alert the person itself.

    Returns 'steered', 'started', 'paused' (agents replied too many times in
    a row; the person was alerted instead) or 'dropped'.
    """
    from cognitrix.agents.access import find_visible_agent
    from cognitrix.safety.caller_limits import of_turn
    from cognitrix.sessions.base import Session

    if caller_limit is None:
        caller_limit = of_turn()
    parent_agent = await find_visible_agent(user_key, agent_id=parent_agent_id)
    if parent_agent is None:
        return 'dropped'
    async with _report_lock(user_key, parent_id):
        run = chat_runs.get_run(user_key, parent_id)
        if run is not None and run.can_steer_report(caller_limit):
            parent = await Session.get(parent_id)
            if parent is not None and _reports_in_a_row(parent, run) >= MAX_EXCHANGES:
                await _alert_once(user_key, parent_id, f'{sender} reported to {parent_agent.name}',
                                  'Agents paused after several replies in a row. Open the chat to carry on.')
                return 'paused'
            try:
                if run.steer(text, source='agent') is not None:
                    return 'steered'
            except Exception:
                logger.debug('Could not steer a report into chat %s', parent_id, exc_info=True)
        waited = 0.0
        while is_running(user_key, parent_id) and waited < wait_seconds:
            await asyncio.sleep(REPORT_POLL_SECONDS)
            waited += REPORT_POLL_SECONDS
        if is_running(user_key, parent_id):
            return 'dropped'
        parent = await Session.get(parent_id)
        if parent is None or str(parent.agent_id or '') != str(parent_agent_id) or str(parent.user_id or '') != user_key:
            return 'dropped'
        if reports_since_person(parent) >= MAX_EXCHANGES:
            await _alert_once(user_key, parent_id, f'{sender} reported to {parent_agent.name}',
                              'Agents paused after several replies in a row. Open the chat to carry on.')
            return 'paused'

        async def told(parent_status: str, parent_reply: str) -> None:
            if parent_status != 'complete':
                return
            await _alert_once(user_key, parent_id, f'{parent_agent.name} heard back from {sender}',
                              parent_reply[:300] or 'Open the chat to see the reply.')

        if extra_tools:
            names = {str(getattr(t, 'name', '')).lower() for t in parent_agent.tools or []}
            added = [t for t in extra_tools if str(getattr(t, 'name', '')).lower() not in names]
            if added:
                parent_agent = parent_agent.model_copy(update={'tools': [*(parent_agent.tools or []), *added]})
        run_in_background(user_key, parent_agent, parent, text, on_done=on_done or told, caller_limit=caller_limit or None)
        return 'started'
