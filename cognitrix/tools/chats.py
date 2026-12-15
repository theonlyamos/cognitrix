"""Tools that let an agent start new chats and talk with other agents in them.

See ``cognitrix/sessions/agent_chats.py`` for how the chats run and the limits.
"""
from __future__ import annotations

from typing import Any

from cognitrix.sessions import agent_chats
from cognitrix.sessions.agent_chats import AgentChatError
from cognitrix.tools.tool import tool
from cognitrix.tools.utils import EntityRef, ToolOutcome, current_execution_context

CHAT_TOOL_CATEGORY = 'system'


def _who() -> str:
    """The person the calling turn works for; refuses turns without one."""
    ctx = current_execution_context()
    if ctx.run_id or ctx.task_id:
        raise AgentChatError(
            'not_in_task', 'Task runs cannot start chats. Use Notify Me to alert the person instead.')
    if ctx.restricted:
        raise AgentChatError('not_allowed', 'API key calls cannot start chats.')
    if getattr(ctx, 'read_only', False):
        # A chat it started would have the person's full access.
        raise AgentChatError('look_only', 'This turn may only look, so it cannot start or message chats.')
    if not ctx.user_id:
        raise AgentChatError('no_owner', 'Starting a chat needs a signed-in person to own it.')
    return str(ctx.user_id)


def _agent_name(parent: Any) -> str:
    return str(getattr(parent, 'name', '') or 'An agent')


async def _own_chat(user_key: str, chat_id: str, parent: Any):
    """A chat the calling agent started for this person."""
    from cognitrix.session_ownership import OwnershipConflict, OwnershipNotFound, require_active_owned
    from cognitrix.sessions.base import Session

    chat_id = str(chat_id or '').strip()
    if not chat_id:
        raise AgentChatError('chat_required', 'Give the chat id that Start Chat returned.')
    session = None
    try:
        binding = await require_active_owned(chat_id, user_key)
        session = await Session.get(chat_id)
        if session is not None and str(session.agent_id or '') != binding.agent_id:
            session = None
    except (OwnershipNotFound, OwnershipConflict):
        session = None
    started_by = (getattr(session, 'started_by', None) or {}) if session is not None else {}
    parent_id = str(getattr(parent, 'id', '') or '')
    if session is None or not parent_id or str(started_by.get('agent_id') or '') != parent_id:
        raise AgentChatError('chat_not_found', f'No chat {chat_id} that you started.')
    return session


def _failure(exc: AgentChatError) -> ToolOutcome:
    return ToolOutcome.failure(exc.code, exc.message)


def _project_of(current: Any) -> str:
    """The project the starting chat (or its task run) is in: the new chat keeps to it."""
    try:
        from cognitrix.projects.context import get as turn_project
        project = turn_project()
    except Exception:
        project = None
    if project is not None:
        return str(project.id)
    return str(getattr(current, 'project_id', None) or '')


def _computer_of(current: Any, ctx: Any) -> str:
    """The paired PC the starting turn works on ('' for none). Read from the
    turn, not the chat: a chat's computer can also be a linked browser, which
    the new chat is told about another way (``_browser_of``)."""
    return str(getattr(ctx, 'device', None) or '')


def _sandbox_chosen(current: Any, ctx: Any) -> bool:
    """Whether the starting chat is in the sandbox because it chose to (its Run
    in sandbox switch, or Switch Computer For Code this turn), not by default."""
    if getattr(current, 'run_in_sandbox', None) is True:
        return True
    from cognitrix.common.sandbox_work import chat_switch

    return chat_switch(getattr(ctx, 'session_id', None)) is True


def _shares_sandbox(current: Any, ctx: Any, agent: Any = None) -> bool:
    """Whether a chat this turn starts for ``agent`` works in this turn's sandbox.
    An agent set to work on the person's own computer (the Operator) goes there
    only when the starting chat chose the sandbox: one that is in it only by
    default leaves it on the person's computer and linked browser."""
    if not getattr(ctx, 'sandbox', False):
        return False
    return not getattr(agent, 'code_on_my_computer', False) or _sandbox_chosen(current, ctx)


def _sandbox_switch(current: Any, ctx: Any, caller: Any = None, agent: Any = None) -> dict[str, Any] | None:
    """The starting chat's "run in sandbox" choice, for a chat it starts for ``agent``.

    A caller that works on the person's computer on purpose (the chat's own
    switch, or its agent's "on my computer" setting) says so to the new chat:
    with no choice of its own the helper would default to its own sandbox and
    work on a copy. A caller that merely has no code tools says nothing, so a
    helper with code tools still gets the sandbox. A caller in the sandbox by
    default doesn't move an "on my computer" agent there (``_shares_sandbox``)."""
    if _shares_sandbox(current, ctx, agent):
        return {'run_in_sandbox': True}
    choice = getattr(current, 'run_in_sandbox', None)
    if choice is not None:
        return {'run_in_sandbox': bool(choice)}
    if getattr(caller, 'code_on_my_computer', False):
        return {'run_in_sandbox': False}
    return None


def _work_as(ctx: Any, current: Any = None, agent: Any = None) -> dict[str, str]:
    """For a chat this turn starts while it works in the sandbox: whose
    sandbox work folder the new chat shares (common/sandbox_work.py)."""
    if not _shares_sandbox(current, ctx, agent):
        return {}
    from cognitrix.common.sandbox_work import work_agent

    host = str(work_agent(getattr(ctx, 'agent_id', None)) or '')
    return {'work_as': host} if host else {}


def _browser_of(ctx: Any) -> dict[str, str]:
    """For a chat this turn starts while it works in the person's linked
    browser: which one, so the new chat browses there too instead of on a
    computer where the person isn't signed in (Session.__call__, the browser
    offer). It names a place, it grants nothing: the new chat may use only the
    browsers its person has linked, opens tabs of its own there, and every
    ask-first step still asks. The tabs shared with this chat stay its own.
    Not from a task run: its helpers and workers run unattended in the
    background, and the browser is the task's own (start_swarm keeps the same rule)."""
    if getattr(ctx, 'restricted', False) or getattr(ctx, 'read_only', False) or getattr(ctx, 'run_id', None):
        return {}
    from cognitrix.browser.act import browser_now

    device = browser_now(ctx)
    return {'browser': device} if device else {}


def _shared_folders(current: Any, ctx: Any) -> list[dict[str, Any]] | None:
    """The starting chat's real working folders (not its private scratch folder).

    The running turn's own list comes first: on a chat's first turn the
    folders are not saved with the chat yet.
    """
    from pathlib import Path

    folders: list[dict[str, Any]] = []
    for item in (getattr(ctx, 'folders', None) or ()):
        to_dict = getattr(item, 'to_dict', None)
        if callable(to_dict):
            folders.append(to_dict())
        elif isinstance(item, dict):
            folders.append(dict(item))
    if not folders:
        folders = [dict(f) for f in (getattr(current, 'folders', None) or []) if isinstance(f, dict)]
    if not folders:
        return None

    def same(a: str, b: str) -> bool:
        try:
            return Path(a).resolve() == Path(b).resolve()
        except Exception:
            return a == b

    try:
        scratch = str(current.scratch_path())
    except Exception:
        scratch = ''
    kept = [f for f in folders if not scratch or not same(str(f.get('path') or ''), scratch)]
    return kept or None


def _message(text: Any) -> str:
    text = str(text or '').strip()
    if not text:
        raise AgentChatError('message_required', 'Write the message to send.')
    if len(text) > agent_chats.MESSAGE_MAX_CHARS:
        raise AgentChatError(
            'message_too_long', f'Messages hold at most {agent_chats.MESSAGE_MAX_CHARS} characters.')
    return text


@tool(category=CHAT_TOOL_CATEGORY, retryable=False, max_attempts=1, supported_interfaces=['web'])
async def start_chat(message: str, agent: str = '', report_back: bool = True, computer: str = '',
                     device: str = '', *, parent=None) -> ToolOutcome:
    """Start a new chat that works on its own in the background, with yourself or another agent.
    Use it to hand off a separate piece of work, or to talk with another agent. (Delegate with mode "chat"
    does the same; this name stays for now.) The chat works in your folders, sandbox or the person's
    computer, with your access.
    The person sees the chat in their chat list and can open it.

    :param message: The first message, with everything the chat needs to know to do the work.
    :param agent: Name or id of the agent to talk to. Leave empty to start a chat with yourself.
    :param report_back: Send the chat's reply back to this chat when it is ready (default true).
    :param computer: One of the person's paired computers (name or id, see Manage Paired Computers) for the new
        chat to work on: its shell and file tools run there, within the folders and permissions that computer
        allows, and its commands ask the person. Leave empty for the usual computer.
    :param device: Another of the person's own devices (name or id, see Run On Device) to run the new chat
        on, for work that needs that device's folders, apps or keys. Leave empty to run it here.
    """
    return await _start(message, agent, report_back, computer, device, parent)


async def _start(message: str, agent: str, report_back: bool, computer: str, device_ref: str,
                 parent: Any, *, project: Any = None, project_team: bool | None = None) -> ToolOutcome:
    """Start the chat. With ``project`` (Start Project Chat) the chat starts in that
    project with the project's folders and computer, like a new chat the person
    starts there, instead of the starting chat's; ``project_team`` turns the
    project team on or off in it."""
    from cognitrix.agents.access import find_visible_agent
    from cognitrix.sessions.base import Session

    try:
        user_key = _who()
        text = _message(message)
        ctx = current_execution_context()
        current = await Session.get(ctx.session_id) if ctx.session_id else None
        if current is not None and getattr(current, 'incognito', False):
            raise AgentChatError(
                'incognito', "This is an incognito chat, so it can't start other chats that would be saved.")
        depth = agent_chats.depth_of(current) + 1 if current is not None else 1
        if depth > agent_chats.MAX_DEPTH:
            raise AgentChatError(
                'too_deep', 'This chat was itself started by an agent and cannot start more chats.')
        if agent_chats.running_agent_chats(user_key) >= agent_chats.max_running():
            raise AgentChatError(
                'too_many_chats',
                f'{agent_chats.max_running()} agent chats are already working. '
                'Wait for one to finish (Check Chat).')
        ref = str(agent or '').strip()
        target = parent
        if ref:
            target = (await find_visible_agent(user_key, agent_id=ref)
                      or await find_visible_agent(user_key, name=ref))
            if target is None:
                raise AgentChatError('agent_not_found', f'No agent called "{ref}". List Agents shows who you can talk to.')
        elif target is None or not getattr(target, 'id', None):
            raise AgentChatError('agent_required', 'Name the agent to start the chat with.')
        device = None
        if str(computer or '').strip():
            from cognitrix.tools.paired import pick_computer, refusal
            refused = refusal('start_chat')
            if refused is not None:
                raise AgentChatError(refused['code'], refused['text'])
            device, why = await pick_computer(user_key, computer)
            if device is None:
                raise AgentChatError('computer_not_found', why)
        runs_on = None
        if str(device_ref or '').strip():
            runs_on = _group_device(user_key, device_ref)
        if runs_on and device is not None:
            raise AgentChatError('conflicting_devices', 'Choose either a device to run the chat on or a paired '
                                 'computer for its tools. Paired computers belong to this device.')
        if current is None or current.group_chat or current.task_id:
            report_back = False
        started_by = {
            'agent_id': str(getattr(parent, 'id', '') or ''),
            'agent_name': _agent_name(parent),
            'session_id': str(current.id) if current is not None else None,
            'depth': depth,
            'report_back': bool(report_back),
            'exchanges': 1,
            **({'project_team': True} if project is not None and project_team else {}),
            # A chat started in another project works in that project's place.
            **(_work_as(ctx, current, target) if project is None else {}),
            # Linked browsers belong to this device, and a named computer is where to work instead.
            **(_browser_of(ctx) if project is None and device is None and not runs_on else {}),
        }
        if project is not None:
            from cognitrix.projects.store import new_chat_settings

            settings = new_chat_settings(project)
            folders = settings.pop('folders', None)
            on = str(settings.pop('computer', None) or '')
            extra = {**settings, **({'project_team': project_team} if project_team is not None else {})}
            session = await agent_chats.create_chat(
                user_key, target, started_by, folders=folders, computer=on, project_id=str(project.id),
                runs_on=runs_on, extra=extra)
            if on:
                from cognitrix.computer.paired.store import device_of
                device = await device_of(user_key, on)
        else:
            # The new chat works where this one works: the same folders,
            # project and computer (its sandbox switch, or its paired PC
            # unless another was named).
            on = str(device.id) if device is not None else ('' if runs_on else _computer_of(current, ctx))
            session = await agent_chats.create_chat(
                user_key, target, started_by, folders=_shared_folders(current, ctx),
                computer=on, project_id=_project_of(current),
                runs_on=runs_on, extra=_sandbox_switch(current, ctx, parent, target))
    except AgentChatError as exc:
        return _failure(exc)

    who = 'yourself' if str(target.id) == str(getattr(parent, 'id', '')) else target.name
    if device is not None:
        who += f' on {device.name}'
    if runs_on:
        from cognitrix.devices import turns

        who += f' running on {turns.name_of(runs_on)}'
    agent_chats.send_turn(user_key, target, session,
                          f'{_agent_name(parent)} (agent) started this chat:\n\n{text}')
    after = ('Its reply will be sent to you here when it is ready.' if report_back
             else 'Use Check Chat to read its reply.')
    return ToolOutcome.success(
        f'Started a chat with {who} (chat id {session.id}). It is working in the background. {after}',
        entities=[EntityRef(type='session', id=str(session.id), name=target.name)])


def _group_device(user_key: str, ref: str) -> str:
    """Another device of the person's device group, by name or id."""
    from cognitrix.devices import turns

    svc = turns.sync()
    if svc is None or str(svc.engine.owner) != str(user_key):
        raise AgentChatError('no_devices', 'This install isn\'t in a device group, so there\'s no other device '
                                           'to run on. The person pairs devices in Settings, Devices.')
    ref = str(ref or '').strip()
    found = turns.members().get(ref) or next(
        (d for d in turns.members().values() if str(d.get('name') or '').strip().lower() == ref.lower()), None)
    if found is None:
        names = ', '.join(str(d.get('name') or d['id']) for d in turns.members().values())
        raise AgentChatError('device_not_found', f'No device called "{ref}". The devices are: {names}.')
    if found['id'] == turns.this_device():
        return ''
    return str(found['id'])


@tool(category=CHAT_TOOL_CATEGORY, retryable=False, max_attempts=1, supported_interfaces=['web'])
async def run_on_device(task: str = '', device: str = '', agent: str = '', report_back: bool = True, *,
                        parent=None) -> ToolOutcome:
    """(Delegate with `device` does the same; this name stays for now.)
    Run a piece of work on another of the person's own devices (their device group: for example their home
    PC, laptop or a cloud VM), for work that needs that device's folders, apps or keys. It starts a chat there
    that works in the background; the person sees it in their chat list. Call it with no task to list the
    devices and which are online.

    :param task: What to do there, with everything the chat needs to know. Leave empty to list the devices.
    :param device: The device's name or id.
    :param agent: Name or id of the agent to do it. Leave empty to do it yourself.
    :param report_back: Send the result back to this chat when it is ready (default true).
    """
    from cognitrix.devices import turns

    if not str(task or '').strip() or not str(device or '').strip():
        try:
            user_key = _who()
        except AgentChatError as exc:
            return _failure(exc)
        svc = turns.sync()
        if svc is None or str(svc.engine.owner) != user_key:
            return ToolOutcome.success('This install isn\'t in a device group: there are no other devices. '
                                       'The person pairs devices in Settings, Devices.')
        me = turns.this_device()
        lines = [f"- {d.get('name') or d['id']} (id {d['id']}): "
                 + ('this device' if d['id'] == me else 'online' if svc.online(d['id']) else 'offline')
                 for d in turns.members().values()]
        return ToolOutcome.success('The person\'s devices:\n' + '\n'.join(lines))
    return await _start(task, agent, report_back, '', device, parent)


@tool(category=CHAT_TOOL_CATEGORY, retryable=False, max_attempts=1, supported_interfaces=['web'])
async def check_chat(chat_id: str, *, parent=None) -> ToolOutcome:
    """See whether a chat you started is still working, and read its latest reply.

    :param chat_id: The chat id that Start Chat returned.
    """
    try:
        user_key = _who()
        session = await _own_chat(user_key, chat_id, parent)
    except AgentChatError as exc:
        return _failure(exc)
    if agent_chats.is_running(user_key, str(session.id)):
        return ToolOutcome.success(f'Chat {session.id} is still working. Check again later.')
    reply = agent_chats.last_reply(session)
    if len(reply) > agent_chats.REPLY_PREVIEW_CHARS:
        reply = reply[:agent_chats.REPLY_PREVIEW_CHARS] + '\n… (cut short)'
    return ToolOutcome.success(
        f'Chat {session.id} is done. Latest reply:\n\n{reply or "(no reply yet)"}')


@tool(category=CHAT_TOOL_CATEGORY, retryable=False, max_attempts=1, supported_interfaces=['web'])
async def message_chat(chat_id: str, message: str, mode: str = 'steer', *, parent=None) -> ToolOutcome:
    """Send another message to a chat you started, for example to answer it or ask a follow-up.
    It works whether or not the chat is busy. When the chat is idle the message starts a new turn in the
    background. When it is still working, `mode` decides what happens, the same two ways a person has:

    - steer (default): the message goes into the turn that is running, and the agent reads it at its next
      step and adjusts. Use it to correct, add to or redirect work in progress.
    - queue: the message waits and is sent as a new turn once the running turn ends. Use it for a follow-up
      that should not interrupt.

    :param chat_id: The chat id that Start Chat returned.
    :param message: What to say.
    :param mode: steer or queue. Only matters while the chat is working.
    """
    from cognitrix.agents.access import find_visible_agent
    from cognitrix.safety.caller_limits import of_turn

    try:
        user_key = _who()
        text = _message(message)
        how = str(mode or 'steer').strip().lower()
        if how not in ('steer', 'queue'):
            raise AgentChatError('bad_mode', 'mode is steer or queue.')
        session = await _own_chat(user_key, chat_id, parent)
        target = await find_visible_agent(user_key, agent_id=str(session.agent_id or ''))
        if target is None:
            raise AgentChatError('agent_not_found', 'The agent in that chat no longer exists.')
        await agent_chats.bump_exchanges(session, caller_limit=of_turn())
    except AgentChatError as exc:
        return _failure(exc)
    said = f'{_agent_name(parent)} (agent):\n\n{text}'
    sid = str(session.id)
    busy = agent_chats.is_running(user_key, sid) or agent_chats.queued_for(user_key, sid) > 0
    if not busy:
        agent_chats.send_turn(user_key, target, session, said)
        return ToolOutcome.success(f'Sent. Chat {sid} is working on it in the background.')
    if how == 'steer' and agent_chats.is_running(user_key, sid) and agent_chats.steer_turn(
            user_key, session, said, of_turn()):
        return ToolOutcome.success(
            f'Sent into the turn chat {sid} is working on. It reads the message at its next step.')
    agent_chats.queue_turn(user_key, target, session, said, sender=_agent_name(parent))
    note = '' if how == 'queue' else ' Its running turn can\'t take messages, so yours was queued instead.'
    return ToolOutcome.success(f'Queued. Chat {sid} gets the message as soon as its running turn ends.{note}')
