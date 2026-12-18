"""Agents starting chats: Start Chat, Check Chat and Message Chat."""
import asyncio
from types import SimpleNamespace

import pytest

from cognitrix.tools.utils import ToolExecutionContext, set_execution_context


@pytest.fixture
async def db(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema
    from cognitrix.sessions import agent_chats, resume

    db_file = str(tmp_path / 'agent_chats.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()
    yield
    loop = asyncio.get_running_loop()
    pending_resume = [t for t in list(resume._TASKS) if t.get_loop() is loop]
    if pending_resume:
        await asyncio.gather(*pending_resume, return_exceptions=True)
    for tasks in (agent_chats._TASKS, resume._TASKS):
        for t in list(tasks):
            if t.get_loop() is not loop or t.done():
                tasks.discard(t)
    resume._TRACKED.clear()
    set_execution_context(ToolExecutionContext())


BOSS = SimpleNamespace(id='a-boss', name='Boss')
HELPER = SimpleNamespace(id='a-helper', name='Helper')
AGENTS = {a.id: a for a in (BOSS, HELPER)}


@pytest.fixture
def world(monkeypatch):
    """Fake agents and a fake model: each turn replies "<agent> got: <text>"."""
    import cognitrix.agents.access as access
    from cognitrix.sessions.base import Session

    turns: list[tuple[str, str, str]] = []

    async def find(user_key, *, agent_id=None, name=None):
        if agent_id in AGENTS:
            return AGENTS[agent_id]
        return next((a for a in AGENTS.values() if a.name == name), None)

    async def fake_call(self, text, agent, *args, **kwargs):
        turns.append((str(self.id), agent.name, text))
        self.chat = [*self.chat, {'role': 'user', 'content': text},
                     {'role': 'assistant', 'content': f'{agent.name} got: {text[-20:]}'}]
        await kwargs['output']({'type': 'generate', 'content': 'ok'})
        await Session.update_one({'id': str(self.id)}, {'chat': self.chat})

    monkeypatch.setattr(access, 'find_visible_agent', find)
    monkeypatch.setattr(Session, '__call__', fake_call)
    monkeypatch.setattr('cognitrix.sessions.agent_chats.REPORT_POLL_SECONDS', 0.01)
    return turns


async def _parent(user='u1', **kw):
    from cognitrix.session_ownership import claim_new
    from cognitrix.sessions.base import Session

    session = Session(agent_id=BOSS.id, user_id=user, **kw)
    await session.save()
    await claim_new(str(session.id), user, BOSS.id)
    set_execution_context(ToolExecutionContext(user_id=user, session_id=str(session.id), agent_id=BOSS.id))
    return session


async def _call(tool, **params):
    return (await tool.run(parent=BOSS, **params)).outcome


async def _settle():
    from cognitrix.sessions import agent_chats, resume

    loop = asyncio.get_running_loop()
    for _ in range(200):
        pending_agent = [t for t in list(agent_chats._TASKS) if t.get_loop() is loop]
        pending_resume = [t for t in list(resume._TASKS) if t.get_loop() is loop]
        if not pending_agent and not pending_resume:
            return
        await asyncio.sleep(0.01)
    raise AssertionError('background chats did not finish')


def _chat_id(outcome) -> str:
    return outcome.entities[0].id


async def test_start_chat_runs_in_background_and_reports_back(db, world):
    from cognitrix.sessions.base import Session
    from cognitrix.tasks.automation import unread_notifications
    from cognitrix.tools.chats import start_chat

    parent = await _parent()
    outcome = await _call(start_chat, message='find the release date', agent='Helper')
    assert outcome.status == 'success', outcome.text
    chat_id = _chat_id(outcome)
    await _settle()

    child = await Session.get(chat_id)
    assert child.user_id == 'u1' and child.agent_id == HELPER.id
    assert child.started_by['agent_id'] == BOSS.id
    assert child.started_by['session_id'] == str(parent.id)
    assert child.started_by['depth'] == 1

    # The helper got the message, then its reply went back to the boss's chat.
    assert world[0][:2] == (chat_id, 'Helper')
    assert world[0][2].startswith('Boss (agent) started this chat:')
    assert world[1][:2] == (str(parent.id), 'Boss')
    assert 'Helper (agent) replied' in world[1][2] and chat_id in world[1][2]

    alerts = await unread_notifications('u1')
    assert [a.session_id for a in alerts] == [str(parent.id)]


async def test_start_chat_with_yourself_without_report_back_alerts_when_done(db, world):
    from cognitrix.tasks.automation import unread_notifications
    from cognitrix.tools.chats import check_chat, start_chat

    await _parent()
    outcome = await _call(start_chat, message='draft the summary', report_back=False)
    chat_id = _chat_id(outcome)
    await _settle()
    assert [t[1] for t in world] == ['Boss']  # nothing sent back
    alerts = await unread_notifications('u1')
    assert [a.session_id for a in alerts] == [chat_id]
    assert 'Boss finished a chat' == alerts[0].title

    checked = await _call(check_chat, chat_id=chat_id)
    assert 'is done' in checked.text and 'Boss got:' in checked.text


async def test_message_chat_steers_or_queues_a_chat_that_is_working(db, world, monkeypatch):
    """A message to a busy chat is never refused: it goes into the running
    turn (steer) or waits for the turn to end (queue), like a person's."""
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.sessions.base import Session
    from cognitrix.tools.chats import message_chat, start_chat

    gate = asyncio.Event()
    real = Session.__call__

    async def slow(self, text, agent, *args, **kwargs):
        if 'long job' in text:
            await gate.wait()
        return await real(self, text, agent, *args, **kwargs)

    monkeypatch.setattr(Session, '__call__', slow)
    await _parent()
    chat_id = _chat_id(await _call(start_chat, message='long job', agent='Helper', report_back=False))
    for _ in range(100):
        if agent_chats.is_running('u1', chat_id):
            break
        await asyncio.sleep(0.01)
    run = chat_runs.get_run('u1', chat_id)

    # The turn reads messages: steer puts it in the turn's inbox.
    run.steerable = True
    steered = await _call(message_chat, chat_id=chat_id, message='use the new numbers')
    assert steered.status == 'success' and 'next step' in steered.text
    assert [m.content for m in run.inbox] == ['Boss (agent):\n\nuse the new numbers']

    # A turn that can't take messages: steer falls back to the queue.
    run.steerable = False
    fell_back = await _call(message_chat, chat_id=chat_id, message='first follow-up')
    assert fell_back.status == 'success' and 'queued instead' in fell_back.text
    queued = await _call(message_chat, chat_id=chat_id, message='second follow-up', mode='queue')
    assert queued.status == 'success' and queued.text.startswith('Queued.')
    assert agent_chats.queued_for('u1', chat_id) == 2
    assert [t[2] for t in world if t[0] == chat_id] == []

    bad = await _call(message_chat, chat_id=chat_id, message='x', mode='shout')
    assert bad.status != 'success' and 'steer or queue' in bad.text

    gate.set()
    for _ in range(300):
        if agent_chats.queued_for('u1', chat_id) == 0 and not agent_chats.is_running('u1', chat_id):
            break
        await asyncio.sleep(0.01)
    await _settle()
    said = [t[2] for t in world if t[0] == chat_id]
    assert said[0].endswith('long job')
    # Queued messages arrive after the turn, in the order they were sent.
    # (The steered one was not read by this fake turn, so it runs first, as a person's would.)
    assert said[1:] == ['Boss (agent):\n\nuse the new numbers', 'Boss (agent):\n\nfirst follow-up',
                        'Boss (agent):\n\nsecond follow-up']


async def test_a_queued_message_is_dropped_with_an_alert_when_the_chat_is_stopped(db, world, monkeypatch):
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.sessions.base import Session
    from cognitrix.tools.chats import message_chat, start_chat

    gate = asyncio.Event()
    real = Session.__call__
    alerts = []

    async def slow(self, text, agent, *args, **kwargs):
        if 'long job' in text:
            await gate.wait()
        return await real(self, text, agent, *args, **kwargs)

    async def alert(user_key, session_id, title, message):
        alerts.append((session_id, title, message))

    monkeypatch.setattr(Session, '__call__', slow)
    monkeypatch.setattr(agent_chats, '_alert_once', alert)
    await _parent()
    chat_id = _chat_id(await _call(start_chat, message='long job', agent='Helper', report_back=False))
    for _ in range(100):
        if agent_chats.is_running('u1', chat_id):
            break
        await asyncio.sleep(0.01)
    queued = await _call(message_chat, chat_id=chat_id, message='do this next', mode='queue')
    assert queued.text.startswith('Queued.')

    # The person stops the chat: the queued message must not start it again.
    chat_runs.get_run('u1', chat_id).finish({'type': 'turn_stopped', 'content': '', 'session_id': chat_id})
    gate.set()
    for _ in range(300):
        if agent_chats.queued_for('u1', chat_id) == 0:
            break
        await asyncio.sleep(0.01)
    await _settle()
    assert not any('do this next' in t[2] for t in world)
    assert alerts and alerts[0][0] == chat_id and 'was not sent' in alerts[0][1] and 'do this next' in alerts[0][2]
    assert ('u1', chat_id) not in agent_chats._QUEUE_LOCKS


async def test_a_queued_message_waits_out_a_turn_that_got_in_first(db, world, monkeypatch):
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.tools.chats import start_chat

    await _parent()
    chat_id = _chat_id(await _call(start_chat, message='hi', agent='Helper', report_back=False))
    await _settle()
    from cognitrix.sessions.base import Session
    session = await Session.get(chat_id)
    real = agent_chats.send_turn
    tries = []

    def busy_once(user_key, agent, sess, text):
        tries.append(text)
        if len(tries) == 1:
            raise chat_runs.RunBusy('This chat is already running on this device.')
        return real(user_key, agent, sess, text)

    monkeypatch.setattr(agent_chats, 'send_turn', busy_once)
    await agent_chats.queue_turn('u1', HELPER, session, 'after the other turn', sender='Boss')
    await _settle()
    assert len(tries) == 2 and world[-1][2] == 'after the other turn'


async def test_a_look_only_turn_cannot_start_chats_or_workers(db, world):
    """A skill that runs on another agent, or an API key's helper, only looks:
    a chat or worker it started would have the person's full access."""
    import dataclasses

    from cognitrix.tools.chats import start_chat
    from cognitrix.tools.delegate import delegate
    from cognitrix.tools.swarm import spawn_workers
    from cognitrix.tools.utils import current_execution_context, delegated_execution_context

    await _parent()
    limited = delegated_execution_context(current_execution_context(), look_only=True)
    assert limited.read_only
    set_execution_context(dataclasses.replace(limited, session_id=current_execution_context().session_id))
    refused = await _call(start_chat, message='change the files', agent='Helper')
    assert refused.status != 'success' and refused.error.code == 'look_only'
    via_delegate = (await delegate.run(parent=BOSS, job='change the files', mode='chat', agent='Helper')).outcome
    assert via_delegate is not None and via_delegate.error.code == 'look_only'
    workers = await _call(spawn_workers, workers=[{'brief': 'change the files', 'may_edit': True}])
    assert workers.status != 'success' and workers.error.code == 'look_only'
    assert world == []


async def test_message_chat_sends_more_and_is_limited(db, world, monkeypatch):
    from cognitrix.sessions import agent_chats
    from cognitrix.tools.chats import message_chat, start_chat

    monkeypatch.setattr(agent_chats, 'MAX_EXCHANGES', 2)
    await _parent()
    chat_id = _chat_id(await _call(start_chat, message='hi', agent='Helper', report_back=False))
    await _settle()

    sent = await _call(message_chat, chat_id=chat_id, message='one more thing')
    assert sent.status == 'success', sent.text
    await _settle()
    assert world[-1][0] == chat_id and world[-1][2].endswith('one more thing')

    capped = await _call(message_chat, chat_id=chat_id, message='and another')
    assert capped.error.code == 'too_many_messages'


async def test_chats_are_private_to_the_agent_and_person_that_started_them(db, world):
    from cognitrix.tools.chats import check_chat, message_chat, start_chat

    await _parent()
    chat_id = _chat_id(await _call(start_chat, message='hi', agent='Helper', report_back=False))
    await _settle()

    # Another agent of the same person.
    other = (await message_chat.run(parent=HELPER, chat_id=chat_id, message='x')).outcome
    assert other.error.code == 'chat_not_found'
    # Another person.
    await _parent(user='u2')
    assert (await _call(check_chat, chat_id=chat_id)).error.code == 'chat_not_found'


async def test_restricted_follow_up_keeps_its_limit_through_unread_messages_and_report_back(db, world, monkeypatch):
    from cognitrix.safety.approval_gate import web_turn_ctx
    from cognitrix.safety.caller_limits import of_turn
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.sessions.base import Session
    from cognitrix.tools.chats import message_chat

    parent = await _parent()
    child = await agent_chats.create_chat('u1', HELPER, {
        'agent_id': BOSS.id, 'session_id': str(parent.id), 'report_back': True})
    assert not child.caller_limit
    seen = []

    async def record(self, message, agent, **kwargs):
        seen.append((agent.name, of_turn()))
        if len(seen) == 1:
            chat_runs.current_run.get().steer('another note')

    monkeypatch.setattr(Session, '__call__', record)
    token = web_turn_ctx.set({'origin': 'channel:c1'})
    try:
        outcome = await _call(message_chat, chat_id=str(child.id), message='summarize the notes')
    finally:
        web_turn_ctx.reset(token)
    assert outcome.status == 'success'
    assert (await Session.get(str(child.id))).caller_limit == 'channel:c1'
    await _settle()
    assert seen == [('Helper', 'channel:c1'), ('Helper', 'channel:c1'), ('Boss', 'channel:c1')]


async def test_restricted_report_only_steers_matching_turn(db, world):
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions import runs as chat_runs

    parent = await _parent()
    report = agent_chats.REPORT_PREFIX + 'finished reading'
    run = chat_runs.start_run('u1', BOSS.id, str(parent.id))
    run.steerable = True
    try:
        options = {'sender': 'Helper', 'wait_seconds': 0, 'caller_limit': 'channel:c1'}
        assert await agent_chats.deliver_report('u1', BOSS.id, str(parent.id), report, **options) == 'dropped'
        assert not run.inbox
        run.caller_limit = 'channel:c1'
        assert await agent_chats.deliver_report('u1', BOSS.id, str(parent.id), report, **options) == 'steered'
        assert [message.content for message in run.inbox] == [report]
    finally:
        run.finish({'type': 'turn_complete'})


async def test_refused_without_a_person_in_task_runs_too_deep_and_unknown_agent(db, world):
    from cognitrix.tools.chats import start_chat

    set_execution_context(ToolExecutionContext())
    assert (await _call(start_chat, message='x')).error.code == 'no_owner'
    set_execution_context(ToolExecutionContext(user_id='u1', task_id='t1', run_id='r1'))
    assert (await _call(start_chat, message='x')).error.code == 'not_in_task'
    set_execution_context(ToolExecutionContext(user_id='u1', api_key_id='k1'))
    assert (await _call(start_chat, message='x')).error.code == 'not_allowed'

    await _parent(started_by={'agent_id': BOSS.id, 'depth': 2})
    assert (await _call(start_chat, message='x')).error.code == 'too_deep'

    await _parent()
    assert (await _call(start_chat, message='x', agent='Nobody')).error.code == 'agent_not_found'
    assert (await _call(start_chat, message='  ')).error.code == 'message_required'
    assert world == []


async def test_running_agent_chats_are_capped(db, world, monkeypatch):
    from cognitrix.sessions import agent_chats
    from cognitrix.tools.chats import start_chat

    monkeypatch.setattr(agent_chats, 'running_agent_chats', lambda _u: agent_chats.max_running())
    await _parent()
    assert (await _call(start_chat, message='x')).error.code == 'too_many_chats'


async def test_chat_list_says_who_started_a_chat(db, world):
    from cognitrix.api.routes.sessions import _session_summary
    from cognitrix.sessions.base import Session
    from cognitrix.tools.chats import start_chat

    parent = await _parent()
    chat_id = _chat_id(await _call(start_chat, message='hi', agent='Helper', report_back=False))
    await _settle()
    summary = _session_summary(await Session.get(chat_id))
    assert summary['started_by'] == {'agent_id': BOSS.id, 'agent_name': 'Boss', 'session_id': str(parent.id)}
    assert _session_summary(await Session.get(parent.id))['started_by'] is None


def test_start_chat_does_not_ask_for_approval():
    from cognitrix.safety.destructive_ops import _KNOWN_LOW

    assert {'start_chat', 'check_chat', 'message_chat'} <= _KNOWN_LOW


async def test_replies_to_the_same_chat_are_delivered_one_at_a_time(db, world, monkeypatch):
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session

    real_get = Session.get.__func__

    async def slow_get(cls, *args, **kwargs):
        # Give the other delivery a chance to interleave.
        await asyncio.sleep(0.02)
        return await real_get(cls, *args, **kwargs)

    monkeypatch.setattr(Session, 'get', classmethod(slow_get))

    parent = await _parent()
    children = []
    for _ in range(2):
        child = await agent_chats.create_chat('u1', HELPER, {
            'agent_id': BOSS.id, 'agent_name': 'Boss', 'session_id': str(parent.id),
            'depth': 1, 'report_back': True, 'exchanges': 1})
        children.append(child)
    await asyncio.gather(*(agent_chats.report_back('u1', HELPER, c, 'complete', 'done') for c in children))
    await _settle()
    saved = await Session.get(parent.id)
    # Both replies made it into the history: the turns did not overwrite each other.
    delivered = [e for e in saved.chat if e['role'] == 'user']
    assert len(delivered) == 2
    assert {str(c.id) for c in children} == {
        next(str(c.id) for c in children if str(c.id) in e['content']) for e in delivered}


async def test_agents_pause_after_many_replies_in_a_row(db, world, monkeypatch):
    from cognitrix.sessions import agent_chats
    from cognitrix.tasks.automation import unread_notifications

    monkeypatch.setattr(agent_chats, 'MAX_EXCHANGES', 2)
    parent = await _parent(chat=[
        {'role': 'User', 'content': 'please research'},
        {'role': 'User', 'content': agent_chats.REPORT_PREFIX + 'one'},
        {'role': 'User', 'content': agent_chats.REPORT_PREFIX + 'two'},
    ])
    assert agent_chats.reports_since_person(parent) == 2
    child = await agent_chats.create_chat('u1', HELPER, {
        'agent_id': BOSS.id, 'agent_name': 'Boss', 'session_id': str(parent.id),
        'depth': 1, 'report_back': True, 'exchanges': 1})
    await agent_chats.report_back('u1', HELPER, child, 'complete', 'more')
    await _settle()
    assert world == []
    assert [a.title for a in await unread_notifications('u1')] == ['Helper replied to Boss']


async def test_report_limit_holds_while_the_parent_is_busy(db, world, monkeypatch):
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.tasks.automation import unread_notifications

    monkeypatch.setattr(agent_chats, 'MAX_EXCHANGES', 2)
    parent = await _parent(chat=[
        {'role': 'User', 'content': 'please research'},
        {'role': 'User', 'content': agent_chats.REPORT_PREFIX + 'one'},
    ])
    # The parent's running turn began with a report and has another waiting.
    run = chat_runs.start_run('u1', BOSS.id, str(parent.id), prompt=agent_chats.REPORT_PREFIX + 'two')
    run.steerable = True
    try:
        child = await agent_chats.create_chat('u1', HELPER, {
            'agent_id': BOSS.id, 'agent_name': 'Boss', 'session_id': str(parent.id),
            'depth': 1, 'report_back': True, 'exchanges': 1})
        await agent_chats.report_back('u1', HELPER, child, 'complete', 'more')
        assert run.inbox == []
        assert [a.title for a in await unread_notifications('u1')] == ['Helper replied to Boss']
    finally:
        run.finish({'type': 'turn_complete', 'content': '', 'session_id': str(parent.id)})


@pytest.mark.parametrize('kind', ['', 'agent'])
async def test_follow_up_keeps_recovery_only_for_tracked_turns(db, world, monkeypatch, kind):
    # A restricted hand-off runs with recovery off; the turn its late
    # messages start must not switch recovery on (restart would drop the limits).
    from cognitrix.sessions import agent_chats, resume
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.sessions.base import Session

    child = await agent_chats.create_chat('u1', HELPER, {'agent_id': BOSS.id, 'session_id': 'p1'})
    calls = []

    async def record(self, message, agent, **kwargs):
        calls.append(message)
        if len(calls) == 1:
            chat_runs.current_run.get().steer('late note')

    kinds = []
    real = agent_chats.run_in_background

    def spy(*args, **kwargs):
        kinds.append(kwargs.get('recovery_kind', ''))
        return real(*args, **kwargs)

    async def done(_status, _reply):
        return None

    monkeypatch.setattr(Session, '__call__', record)
    monkeypatch.setattr(agent_chats, 'run_in_background', spy)
    agent_chats.run_in_background('u1', HELPER, child, 'first', on_done=done, recovery_kind=kind)
    await _settle()
    assert len(calls) == 2
    assert kinds == [kind, kind]
    assert not resume._TRACKED


async def test_follow_up_of_a_resumed_turn_keeps_its_recovery_kind(db, world, monkeypatch):
    # Restart recovery tracks the run after starting it, without deferral, so
    # finishing the turn drops it from _TRACKED before the follow-up starts.
    from cognitrix.sessions import agent_chats, resume
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.sessions.base import Session

    child = await agent_chats.create_chat('u1', HELPER, {'agent_id': BOSS.id, 'session_id': 'p1'})
    calls = []

    async def record(self, message, agent, **kwargs):
        calls.append(message)
        if len(calls) == 1:
            chat_runs.current_run.get().steer('late note')

    kinds = []
    real = agent_chats.run_in_background

    def spy(*args, **kwargs):
        kinds.append(kwargs.get('recovery_kind', ''))
        return real(*args, **kwargs)

    monkeypatch.setattr(Session, '__call__', record)
    monkeypatch.setattr(agent_chats, 'run_in_background', spy)
    run = agent_chats.run_in_background('u1', HELPER, child, 'first')
    resume.track(run, 'agent', prompt='first')
    await _settle()
    assert len(calls) == 2
    assert kinds == ['', 'agent']


@pytest.mark.parametrize('failure', ['follow_up_launch', 'pending_messages_update'])
async def test_deferred_lease_closes_when_post_turn_step_raises(db, world, monkeypatch, failure):
    from cognitrix.sessions import agent_chats, resume
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.sessions.base import Session

    child = await agent_chats.create_chat('u1', HELPER, {'agent_id': BOSS.id, 'session_id': 'p1'})

    async def record(self, message, agent, **kwargs):
        run = chat_runs.current_run.get()
        if failure == 'pending_messages_update':
            run.forwarded_from = 'remote-device'
        run.steer('late note')

    async def done(_status, _reply):
        return None

    monkeypatch.setattr(Session, '__call__', record)
    if failure == 'pending_messages_update':
        async def boom_update(*args, **kwargs):
            raise RuntimeError('boom saving pending_messages')

        monkeypatch.setattr(Session, 'update_one', classmethod(boom_update))

    before = set(agent_chats._TASKS)
    agent_chats.run_in_background(
        'u1', HELPER, child, 'first', on_done=done,
        attended=(failure == 'pending_messages_update'),
        recovery_kind='agent',
    )
    turn_task = next(iter(agent_chats._TASKS - before))

    if failure == 'follow_up_launch':
        def boom_launch(*args, **kwargs):
            raise RuntimeError('boom launching follow-up')

        monkeypatch.setattr(agent_chats, 'run_in_background', boom_launch)

    with pytest.raises(RuntimeError, match='boom'):
        await turn_task
    await _settle()

    assert not resume._TRACKED
    leases = await resume.ChatTurnLease.find({'session_id': str(child.id)})
    assert len(leases) == 1
    assert leases[0].status == 'ended'


async def test_shutdown_skips_the_report_of_an_interrupted_tracked_turn(db, world, monkeypatch):
    from cognitrix.sessions import agent_chats, resume
    from cognitrix.sessions.base import Session

    monkeypatch.setattr(resume, '_SHUTTING_DOWN', False)
    child = await agent_chats.create_chat('u1', HELPER, {'agent_id': BOSS.id, 'session_id': 'p1'})

    async def interrupted(self, message, agent, **kwargs):
        for _ in range(100):
            if await resume.ChatTurnLease.find({'session_id': str(self.id)}):
                break
            await asyncio.sleep(0.01)
        resume.shutting_down()
        raise RuntimeError('connection closed while the engine stopped')

    monkeypatch.setattr(Session, '__call__', interrupted)
    reports = []

    async def done(status, reply):
        reports.append(status)

    agent_chats.run_in_background('u1', HELPER, child, 'first', on_done=done, recovery_kind='agent')
    await _settle()

    # No bogus 'error' report: the lease stays open for the next engine to pick up.
    assert reports == []
    leases = await resume.ChatTurnLease.find({'session_id': str(child.id)})
    assert len(leases) == 1
    assert leases[0].status == 'running'
    assert leases[0].history_len == 0  # baseline taken before the turn added anything
