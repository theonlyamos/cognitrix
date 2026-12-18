"""Call Agent handoffs participate in ChatTurnLease restart recovery."""
import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from cognitrix.sessions import resume
from cognitrix.sessions import runs as chat_runs
from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context
from tests.test_session_ownership_routes import _initialize_routes_db, _owned_session


async def _init_db(tmp_path):
    from cognitrix.config import _ensure_schema

    await _initialize_routes_db(tmp_path)
    await _ensure_schema()


async def _settle():
    from cognitrix.sessions import agent_chats

    loop = asyncio.get_running_loop()

    def _own(tasks):
        return [t for t in list(tasks) if t.get_loop() is loop]

    for _ in range(80):
        await asyncio.sleep(0.01)
        if not _own(resume._TASKS) and not _own(agent_chats._TASKS) and not any(r.running for r in chat_runs._RUNS.values()):
            break
    pending_agent = _own(agent_chats._TASKS)
    if pending_agent:
        await asyncio.gather(*pending_agent, return_exceptions=True)
    pending_resume = _own(resume._TASKS)
    if pending_resume:
        await asyncio.gather(*pending_resume, return_exceptions=True)


def _prune_stale_resume_tasks():
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    for t in list(resume._TASKS):
        task_loop = t.get_loop()
        if task_loop.is_closed() or (loop is not None and task_loop is not loop) or t.done():
            resume._TASKS.discard(t)


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    _prune_stale_resume_tasks()
    chat_runs._RUNS.clear()
    resume._TRACKED.clear()
    resume._DELIVERING.clear()
    monkeypatch.setattr(resume, '_SHUTTING_DOWN', False)
    yield
    _prune_stale_resume_tasks()
    chat_runs._RUNS.clear()
    resume._TRACKED.clear()
    resume._DELIVERING.clear()


async def test_handoff_persists_recovery_metadata_and_tracks_agent_lease(tmp_path, monkeypatch):
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session
    from cognitrix.tools.misc import call_agent

    await _init_db(tmp_path)
    target = SimpleNamespace(id='agent-2', name='Researcher', tools=[])

    async def find(_user, **_kwargs):
        return target

    monkeypatch.setattr('cognitrix.agents.access.find_visible_agent', find)

    recorded_bg = []
    real_run_in_background = agent_chats.run_in_background

    def spy_run_in_background(*args, **kwargs):
        recorded_bg.append(kwargs)
        return real_run_in_background(*args, **kwargs)

    monkeypatch.setattr(agent_chats, 'run_in_background', spy_run_in_background)

    gate = asyncio.Event()

    async def fake_turn(self, message, agent, *args, **kwargs):
        self.update_history({'role': 'user', 'type': 'text', 'content': message})
        await self.save()
        await gate.wait()
        self.update_history({'role': 'assistant', 'type': 'text', 'content': 'All findings ready.'})
        await self.save()

    monkeypatch.setattr(Session, '__call__', fake_turn)

    delivered = []

    async def fake_deliver(user_key, parent_agent_id, parent_id, text, **kwargs):
        delivered.append((user_key, parent_agent_id, parent_id, text, kwargs))
        return 'started'

    monkeypatch.setattr(agent_chats, 'deliver_report', fake_deliver)

    parent_chat = await _owned_session('user-1', 'agent-1', chat=[
        {'role': 'user', 'type': 'text', 'content': 'Investigate vendors'},
    ])
    await Session.update_one({'id': str(parent_chat.id)}, {'started_by': {'depth': 1}})

    ctx = ToolExecutionContext(session_id=str(parent_chat.id), user_id='user-1', agent_id='agent-1')
    token = set_execution_context(ctx)
    try:
        out = (await call_agent.run(
            parent=SimpleNamespace(id='agent-1', name='Planner'),
            name='Researcher',
            task='Compare three vendors',
            mode='handoff',
        )).content
    finally:
        reset_execution_context(token)

    assert out.startswith('Handed off to Researcher (chat id ')
    helper_id = out.split('chat id ', 1)[1].split(')', 1)[0]

    # Handoff metadata persisted on the helper session before recovery could run.
    saved = await Session.get(helper_id)
    assert saved is not None
    assert saved.started_by['via'] == 'call_agent'
    assert saved.started_by['report_back'] is True
    assert saved.started_by['handoff'] is True
    assert saved.started_by['caller_agent_id'] == 'agent-1'
    assert saved.started_by['session_id'] == str(parent_chat.id)
    # start_chat depth is preserved (parent depth 1 -> child depth 2) while call recursion uses call_depth.
    assert saved.started_by['depth'] == 2
    assert saved.started_by['call_depth'] == 1
    assert saved.started_by['host_process_mode'] == 'deny'

    # run_in_background was called with recovery_kind='agent'.
    assert len(recorded_bg) == 1
    assert recorded_bg[0]['recovery_kind'] == 'agent'

    # Wait briefly for the lease write while the turn is still running.
    for _ in range(40):
        leases = await resume.ChatTurnLease.find({'session_id': helper_id})
        if leases:
            break
        await asyncio.sleep(0.01)
    assert len(leases) == 1
    assert leases[0].kind == 'agent'
    assert leases[0].status == 'running'

    gate.set()
    await _settle()

    leases = await resume.ChatTurnLease.find({'session_id': helper_id})
    assert leases[0].status == 'ended'
    assert len(delivered) == 1
    assert delivered[0][1] == 'agent-1'
    assert delivered[0][2] == str(parent_chat.id)
    assert 'All findings ready.' in delivered[0][3]


async def test_resume_call_agent_handoff_restores_depth_timeout_and_delivers_report(tmp_path, monkeypatch):
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session
    from cognitrix.tools.misc import _CALL_AGENT_DEPTH, HANDOFF_TURN_SECONDS

    await _init_db(tmp_path)
    helper_agent = SimpleNamespace(id='agent-2', name='Researcher', tools=[])

    async def find(_user, *, agent_id=None, name=None):
        return helper_agent if agent_id == 'agent-2' else None

    monkeypatch.setattr('cognitrix.agents.access.find_visible_agent', find)

    observed = {}
    real_run_in_background = agent_chats.run_in_background

    def spy_run_in_background(*args, **kwargs):
        setup = kwargs.get('setup')
        assert setup is not None

        def wrapped_setup():
            timeout = setup()
            observed['timeout'] = timeout
            observed['depth_after_setup'] = _CALL_AGENT_DEPTH.get()
            return timeout

        kwargs['setup'] = wrapped_setup
        return real_run_in_background(*args, **kwargs)

    monkeypatch.setattr(agent_chats, 'run_in_background', spy_run_in_background)

    async def fake_turn(self, message, agent, *args, **kwargs):
        observed['depth_in_turn'] = _CALL_AGENT_DEPTH.get()
        self.chat = [
            *self.chat,
            {'role': 'assistant', 'type': 'text', 'content': '<think>internal</think>Resumed vendor comparison.'},
            {'role': 'system', 'type': 'turn_timing', 'content': 'Took 2s'},
        ]
        await Session.update_one({'id': str(self.id)}, {'chat': self.chat})

    monkeypatch.setattr(Session, '__call__', fake_turn)

    delivered = []

    async def fake_deliver(user_key, parent_agent_id, parent_id, text, **kwargs):
        delivered.append({
            'user_key': user_key,
            'parent_agent_id': parent_agent_id,
            'parent_id': parent_id,
            'text': text,
            **kwargs,
        })
        return 'started'

    monkeypatch.setattr(agent_chats, 'deliver_report', fake_deliver)

    parent_chat = await _owned_session('user-1', 'agent-1')
    helper_chat = Session(
        agent_id='agent-2',
        user_id='user-1',
        caller_limit='channel:slack-1',
        started_by={
            'via': 'call_agent',
            'report_back': True,
            'handoff': True,
            'agent_id': 'agent-1',
            'caller_agent_id': 'agent-1',
            'session_id': str(parent_chat.id),
            'depth': 1,
            'call_depth': 2,
        },
        chat=[{'role': 'User', 'type': 'text', 'content': 'Compare three vendors'}],
    )
    await helper_chat.save()

    now = datetime.now(UTC)
    lease = resume.ChatTurnLease(
        user_id='user-1',
        agent_id='agent-2',
        session_id=str(helper_chat.id),
        run_id='old-run',
        kind='agent',
        owner='old-engine',
        heartbeat_at=resume._iso(now - timedelta(seconds=600)),
        started_at=resume._iso(now - timedelta(seconds=120)),
        resumes=0,
        prompt='Compare three vendors',
        caller_limit='channel:slack-1',
    )
    await lease.save()

    assert await resume.resume(lease) is True
    await _settle()

    assert observed['timeout'] == HANDOFF_TURN_SECONDS
    assert observed['depth_after_setup'] == 2
    assert observed['depth_in_turn'] == 2
    # Caller context outside the background task is untouched.
    assert _CALL_AGENT_DEPTH.get() == 0

    assert len(delivered) == 1
    report = delivered[0]
    assert report['user_key'] == 'user-1'
    assert report['parent_agent_id'] == 'agent-1'
    assert report['parent_id'] == str(parent_chat.id)
    assert report['sender'] == 'Researcher'
    assert report['caller_limit'] == 'channel:slack-1'
    assert report['text'].startswith(agent_chats.REPORT_PREFIX)
    assert str(helper_chat.id) in report['text']
    assert 'Resumed vendor comparison.' in report['text']
    assert '<think>' not in report['text']


async def test_resumed_handoff_alerts_when_delivery_is_dropped(tmp_path, monkeypatch):
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session
    from cognitrix.tasks.automation import AgentNotification

    await _init_db(tmp_path)
    helper_agent = SimpleNamespace(id='agent-2', name='Researcher', tools=[])

    async def find(_user, *, agent_id=None, name=None):
        return helper_agent if agent_id == 'agent-2' else None

    monkeypatch.setattr('cognitrix.agents.access.find_visible_agent', find)

    async def fake_turn(self, message, agent, *args, **kwargs):
        self.chat = [
            *self.chat,
            {'role': 'assistant', 'type': 'text', 'content': 'Done.'},
            {'role': 'system', 'type': 'turn_timing', 'content': 'Took 1s'},
        ]
        await Session.update_one({'id': str(self.id)}, {'chat': self.chat})

    monkeypatch.setattr(Session, '__call__', fake_turn)

    async def fake_deliver(*args, **kwargs):
        return 'dropped'

    monkeypatch.setattr(agent_chats, 'deliver_report', fake_deliver)

    parent_chat = await _owned_session('user-1', 'agent-1')
    helper_chat = Session(
        agent_id='agent-2',
        user_id='user-1',
        started_by={
            'via': 'call_agent',
            'report_back': True,
            'handoff': True,
            'caller_agent_id': 'agent-1',
            'session_id': str(parent_chat.id),
            'depth': 1,
        },
        chat=[{'role': 'User', 'type': 'text', 'content': 'Finish research'}],
    )
    await helper_chat.save()

    now = datetime.now(UTC)
    lease = resume.ChatTurnLease(
        user_id='user-1',
        agent_id='agent-2',
        session_id=str(helper_chat.id),
        run_id='old-run-2',
        kind='agent',
        owner='old-engine',
        heartbeat_at=resume._iso(now - timedelta(seconds=600)),
        started_at=resume._iso(now - timedelta(seconds=120)),
        resumes=0,
        prompt='Finish research',
    )
    await lease.save()

    assert await resume.resume(lease) is True
    await _settle()

    alerts = await AgentNotification.find({'user_id': 'user-1', 'session_id': str(parent_chat.id)})
    assert len(alerts) == 1
    assert alerts[0].title == 'Researcher finished a handed-off job'


async def test_shutdown_skips_false_stopped_handoff_report_and_keeps_lease(tmp_path, monkeypatch):
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session
    from cognitrix.tools.misc import call_agent

    await _init_db(tmp_path)
    target = SimpleNamespace(id='agent-2', name='Researcher', tools=[])

    async def find(_user, **_kwargs):
        return target

    monkeypatch.setattr('cognitrix.agents.access.find_visible_agent', find)

    started = asyncio.Event()
    gate = asyncio.Event()

    async def fake_turn(self, message, agent, *args, **kwargs):
        self.update_history({'role': 'user', 'type': 'text', 'content': message})
        await self.save()
        started.set()
        await gate.wait()

    monkeypatch.setattr(Session, '__call__', fake_turn)

    delivered = []

    async def fake_deliver(*args, **kwargs):
        delivered.append((args, kwargs))
        return 'started'

    monkeypatch.setattr(agent_chats, 'deliver_report', fake_deliver)

    parent_chat = await _owned_session('user-1', 'agent-1')
    ctx = ToolExecutionContext(session_id=str(parent_chat.id), user_id='user-1', agent_id='agent-1')
    token = set_execution_context(ctx)
    try:
        out = (await call_agent.run(
            parent=SimpleNamespace(id='agent-1', name='Planner'),
            name='Researcher',
            task='Long job',
            mode='handoff',
        )).content
    finally:
        reset_execution_context(token)

    helper_id = out.split('chat id ', 1)[1].split(')', 1)[0]
    await asyncio.wait_for(started.wait(), timeout=2.0)

    # Wait for lease row creation.
    for _ in range(40):
        leases = await resume.ChatTurnLease.find({'session_id': helper_id})
        if leases:
            break
        await asyncio.sleep(0.01)
    assert len(leases) == 1

    # Simulate engine shutdown cancelling the in-flight handoff turn.
    assert resume.is_shutting_down() is False
    resume.shutting_down()
    assert resume.is_shutting_down() is True
    run = chat_runs.get_run('user-1', helper_id)
    assert run is not None and run.stop is not None
    run.stop()
    await _settle()

    # No false "stopped" report was sent and the lease stayed running for recovery.
    assert delivered == []
    leases = await resume.ChatTurnLease.find({'session_id': helper_id})
    assert leases[0].status == 'running'


@pytest.mark.parametrize('flag', ['read_only', 'device_read_only'])
async def test_handoff_rejects_read_only_and_device_read_only_callers(tmp_path, monkeypatch, flag):
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session
    from cognitrix.tools.misc import call_agent

    await _init_db(tmp_path)
    target = SimpleNamespace(id='agent-2', name='Researcher', tools=[])

    async def find(_user, **_kwargs):
        return target

    monkeypatch.setattr('cognitrix.agents.access.find_visible_agent', find)

    bg_calls = []
    monkeypatch.setattr(agent_chats, 'run_in_background', lambda *a, **kw: bg_calls.append((a, kw)))

    async def fake_turn(self, message, agent, interface, stream, output, *args, **kwargs):
        await output({'type': 'generate', 'content': 'Waited answer.'})

    monkeypatch.setattr(Session, '__call__', fake_turn)

    parent_chat = await _owned_session('user-1', 'agent-1')
    ctx = ToolExecutionContext(
        session_id=str(parent_chat.id),
        user_id='user-1',
        agent_id='agent-1',
        **{flag: True},
    )
    token = set_execution_context(ctx)
    try:
        out = (await call_agent.run(
            parent=SimpleNamespace(id='agent-1', name='Planner'),
            name='Researcher',
            task='Inspect safely',
            mode='handoff',
        )).content
    finally:
        reset_execution_context(token)

    assert bg_calls == []
    assert "Hand-off isn't possible here" in out
    assert 'Waited answer.' in out


async def test_start_handoff_skips_recovery_for_unpersisted_restrictions_and_resume_restores_deny(tmp_path, monkeypatch):
    from cognitrix.common.process_security import HostProcessMode
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session
    from cognitrix.tools.misc import _start_handoff

    await _init_db(tmp_path)
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    helper_agent = SimpleNamespace(id='agent-2', name='Researcher', tools=[])

    recorded = []
    monkeypatch.setattr(agent_chats, 'run_in_background', lambda *a, **kw: recorded.append(kw))

    parent_chat = await _owned_session('user-1', 'agent-1')
    helper_chat = await _owned_session('user-1', 'agent-2')
    auth = ToolExecutionContext(session_id=str(parent_chat.id), user_id='user-1', agent_id='agent-1')
    restricted_child = ToolExecutionContext(
        session_id=str(helper_chat.id),
        user_id='user-1',
        agent_id='agent-2',
        read_only=True,
    )
    _start_handoff(auth, helper_agent, helper_chat, parent_chat, 'Check', restricted_child, 0)
    assert len(recorded) == 1
    assert recorded[0]['recovery_kind'] == ''

    # On desktop, a persisted host_process_mode='deny' must NOT escalate to TRUSTED_LOCAL on resume.
    async def find(_user, *, agent_id=None, name=None):
        return helper_agent if agent_id == 'agent-2' else None

    monkeypatch.setattr('cognitrix.agents.access.find_visible_agent', find)
    seen_contexts = []

    def capture_bg(*args, **kwargs):
        seen_contexts.append(kwargs.get('tool_context'))
        return SimpleNamespace(run_id='r-deny', user_key='user-1', agent_id='agent-2',
                               session_id=str(helper_chat.id), started_at='', caller_limit='',
                               swarm_id='', running=False, on_finish=[], started_by_agent=False)

    monkeypatch.setattr(agent_chats, 'run_in_background', capture_bg)
    deny_chat = Session(
        agent_id='agent-2',
        user_id='user-1',
        started_by={
            'via': 'call_agent',
            'report_back': True,
            'handoff': True,
            'caller_agent_id': 'agent-1',
            'session_id': str(parent_chat.id),
            'call_depth': 1,
            'host_process_mode': HostProcessMode.DENY.value,
        },
        chat=[{'role': 'User', 'type': 'text', 'content': 'Work without shell'}],
    )
    await deny_chat.save()
    now = datetime.now(UTC)
    lease = resume.ChatTurnLease(
        user_id='user-1',
        agent_id='agent-2',
        session_id=str(deny_chat.id),
        run_id='old-deny',
        kind='agent',
        owner='old-engine',
        heartbeat_at=resume._iso(now - timedelta(seconds=600)),
        started_at=resume._iso(now - timedelta(seconds=60)),
        resumes=0,
        prompt='Work without shell',
    )
    await lease.save()

    assert await resume.resume(lease) is True
    assert len(seen_contexts) == 1
    assert seen_contexts[0] is not None
    assert seen_contexts[0].host_process_mode is HostProcessMode.DENY


async def test_resume_medium_guards_kind_caller_limit_drop_and_deferred_lease_end(tmp_path, monkeypatch):
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session

    await _init_db(tmp_path)
    helper_agent = SimpleNamespace(id='agent-2', name='Researcher', tools=[])

    async def find(_user, *, agent_id=None, name=None):
        return helper_agent if agent_id == 'agent-2' else None

    monkeypatch.setattr('cognitrix.agents.access.find_visible_agent', find)
    parent_chat = await _owned_session('user-1', 'agent-1')

    # 1. lease.kind == 'web' on a handoff session must NOT apply handoff setup or on_done.
    web_bg = []
    real_bg = agent_chats.run_in_background
    monkeypatch.setattr(agent_chats, 'run_in_background', lambda *a, **kw: (
        web_bg.append(kw),
        SimpleNamespace(run_id='r-web', user_key='user-1', agent_id='agent-2',
                        session_id=str(a[2].id), started_at='', caller_limit='',
                        swarm_id='', running=False, on_finish=[], started_by_agent=False),
    )[1])

    handoff_chat = Session(
        agent_id='agent-2',
        user_id='user-1',
        started_by={
            'via': 'call_agent',
            'report_back': True,
            'handoff': True,
            'caller_agent_id': 'agent-1',
            'session_id': str(parent_chat.id),
            'call_depth': 2,
        },
        chat=[{'role': 'User', 'type': 'text', 'content': 'Follow-up'}],
    )
    await handoff_chat.save()
    now = datetime.now(UTC)
    web_lease = resume.ChatTurnLease(
        user_id='user-1',
        agent_id='agent-2',
        session_id=str(handoff_chat.id),
        run_id='old-web',
        kind='web',
        owner='old-engine',
        heartbeat_at=resume._iso(now - timedelta(seconds=600)),
        started_at=resume._iso(now - timedelta(seconds=60)),
        resumes=0,
        prompt='Follow-up',
    )
    await web_lease.save()
    assert await resume.resume(web_lease) is True
    assert web_bg[0]['setup'] is None
    assert web_bg[0]['on_done'] is None

    # 2. _drop on a handoff lease notifies the caller chat with error status and honours lease.caller_limit.
    delivered = []

    async def fake_deliver(user_key, parent_agent_id, parent_id, text, **kwargs):
        delivered.append({'parent_agent_id': parent_agent_id, 'parent_id': parent_id, 'text': text, **kwargs})
        return 'started'

    monkeypatch.setattr(agent_chats, 'deliver_report', fake_deliver)

    drop_lease = resume.ChatTurnLease(
        user_id='user-1',
        agent_id='agent-2',
        session_id=str(handoff_chat.id),
        run_id='old-drop',
        kind='agent',
        owner='old-engine',
        heartbeat_at=resume._iso(now - timedelta(seconds=600)),
        started_at=resume._iso(now - timedelta(seconds=60)),
        resumes=resume.MAX_RESUMES,
        prompt='Too many tries',
        caller_limit='channel:from-lease',
    )
    await drop_lease.save()
    assert await resume.resume(drop_lease) is False
    await _settle()  # the report is delivered in the background
    assert len(delivered) == 1
    assert delivered[0]['parent_id'] == str(parent_chat.id)
    assert delivered[0]['caller_limit'] == 'channel:from-lease'
    assert 'failed' in delivered[0]['text']

    # 3. Lease stays 'running' while deliver_report is waiting, and ends only after delivery returns.
    delivered.clear()
    monkeypatch.setattr(agent_chats, 'run_in_background', real_bg)
    delivery_started = asyncio.Event()
    delivery_release = asyncio.Event()

    async def slow_deliver(user_key, parent_agent_id, parent_id, text, **kwargs):
        delivered.append({'parent_id': parent_id, 'text': text, **kwargs})
        delivery_started.set()
        await delivery_release.wait()
        return 'started'

    monkeypatch.setattr(agent_chats, 'deliver_report', slow_deliver)

    async def finish_turn(self, message, agent, *args, **kwargs):
        self.chat = [
            *self.chat,
            {'role': 'assistant', 'type': 'text', 'content': 'Finished payload.'},
            {'role': 'system', 'type': 'turn_timing', 'content': 'Took 1s'},
        ]
        await Session.update_one({'id': str(self.id)}, {'chat': self.chat})

    monkeypatch.setattr(Session, '__call__', finish_turn)

    deferred_chat = Session(
        agent_id='agent-2',
        user_id='user-1',
        started_by={
            'via': 'call_agent',
            'report_back': True,
            'handoff': True,
            'caller_agent_id': 'agent-1',
            'session_id': str(parent_chat.id),
            'call_depth': 1,
        },
        chat=[{'role': 'User', 'type': 'text', 'content': 'Produce payload'}],
    )
    await deferred_chat.save()
    agent_lease = resume.ChatTurnLease(
        user_id='user-1',
        agent_id='agent-2',
        session_id=str(deferred_chat.id),
        run_id='old-agent',
        kind='agent',
        owner='old-engine',
        heartbeat_at=resume._iso(now - timedelta(seconds=600)),
        started_at=resume._iso(now - timedelta(seconds=60)),
        resumes=0,
        prompt='Produce payload',
        caller_limit='channel:override',
    )
    await agent_lease.save()
    assert await resume.resume(agent_lease) is True
    await asyncio.wait_for(delivery_started.wait(), timeout=2.0)

    # While report delivery is waiting, the new lease must still be 'running'.
    leases = await resume.ChatTurnLease.find({'session_id': str(deferred_chat.id)})
    new_leases = [row for row in leases if row.id != agent_lease.id]
    assert len(new_leases) == 1
    assert new_leases[0].status == 'running'
    assert delivered[0]['caller_limit'] == 'channel:override'

    delivery_release.set()
    await _settle()
    reloaded = await resume.ChatTurnLease.get(new_leases[0].id)
    assert reloaded.status == 'ended'

    # 4. Crash after reply saved (not mid_turn) still delivers pending handoff report on resume.
    delivered.clear()
    delivery_release.set()
    post_save_lease = resume.ChatTurnLease(
        user_id='user-1',
        agent_id='agent-2',
        session_id=str(deferred_chat.id),
        run_id='crashed-during-deliver',
        kind='agent',
        owner='old-engine',
        heartbeat_at=resume._iso(now - timedelta(seconds=600)),
        started_at=resume._iso(now - timedelta(seconds=60)),
        resumes=0,
        prompt='Produce payload',
        caller_limit='channel:post-save',
    )
    await post_save_lease.save()
    assert await resume.resume(post_save_lease) is False
    await _settle()
    assert len(delivered) == 1
    assert 'Finished payload.' in delivered[0]['text']
    assert delivered[0]['caller_limit'] == 'channel:post-save'
    assert (await resume.ChatTurnLease.get(post_save_lease.id)).status == 'ended'


async def _handoff_lease(parent_chat, chat, *, prompt='Compare vendors', history_len=None, **started_by):
    from cognitrix.sessions.base import Session

    helper_chat = Session(
        agent_id='agent-2',
        user_id='user-1',
        started_by={
            'via': 'call_agent', 'report_back': True, 'handoff': True,
            'caller_agent_id': 'agent-1', 'session_id': str(parent_chat.id), 'call_depth': 1,
            **started_by,
        },
        chat=chat,
    )
    await helper_chat.save()
    now = datetime.now(UTC)
    lease = resume.ChatTurnLease(
        user_id='user-1', agent_id='agent-2', session_id=str(helper_chat.id), run_id=f'old-{helper_chat.id}',
        kind='agent', owner='old-engine', status='resuming',
        heartbeat_at=resume._iso(now - timedelta(seconds=600)),
        started_at=resume._iso(now - timedelta(seconds=60)), resumes=0, prompt=prompt,
        history_len=history_len,
    )
    await lease.save()
    return helper_chat, lease


def _helper_world(monkeypatch):
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session

    helper_agent = SimpleNamespace(id='agent-2', name='Researcher', tools=[])

    async def find(_user, *, agent_id=None, name=None):
        return helper_agent if agent_id == 'agent-2' else None

    monkeypatch.setattr('cognitrix.agents.access.find_visible_agent', find)
    turns, delivered = [], []

    async def fake_turn(self, message, agent, *args, **kwargs):
        turns.append(message)
        self.chat = [
            *self.chat,
            *([{'role': 'user', 'type': 'text', 'content': message}] if isinstance(message, str) else []),
            {'role': 'assistant', 'type': 'text', 'content': 'Fresh answer.'},
            {'role': 'system', 'type': 'turn_timing', 'content': 'Took 1s'},
        ]
        await Session.update_one({'id': str(self.id)}, {'chat': self.chat})

    async def fake_deliver(user_key, parent_agent_id, parent_id, text, **kwargs):
        delivered.append(text)
        return 'started'

    monkeypatch.setattr(Session, '__call__', fake_turn)
    monkeypatch.setattr(agent_chats, 'deliver_report', fake_deliver)
    return turns, delivered


@pytest.mark.parametrize('history, baseline', [
    ([], 0),  # crashed before the first checkpoint of a new chat
    ([  # a follow-up turn: only the previous turn is saved
        {'role': 'User', 'type': 'text', 'content': 'First job'},
        {'role': 'assistant', 'type': 'text', 'content': 'Old answer.'},
        {'role': 'system', 'type': 'turn_timing', 'content': 'Took 1s'},
    ], 3),
])
async def test_pre_checkpoint_crash_reruns_the_request_instead_of_a_false_completion(
        tmp_path, monkeypatch, history, baseline):
    await _init_db(tmp_path)
    turns, delivered = _helper_world(monkeypatch)
    parent_chat = await _owned_session('user-1', 'agent-1')
    _, lease = await _handoff_lease(parent_chat, history, prompt='Compare vendors', history_len=baseline)

    assert await resume.resume(lease) is True
    await _settle()

    # Re-run with the request itself (it was never saved), not ContinueTurn.
    assert turns == ['Compare vendors']
    assert len(delivered) == 1
    assert 'Fresh answer.' in delivered[0]
    assert 'Old answer.' not in delivered[0] and '(no answer)' not in delivered[0]
    assert (await resume.ChatTurnLease.get(lease.id)).status == 'resumed'


async def test_pre_checkpoint_crash_without_a_prompt_reports_an_error(tmp_path, monkeypatch):
    await _init_db(tmp_path)
    turns, delivered = _helper_world(monkeypatch)
    parent_chat = await _owned_session('user-1', 'agent-1')
    _, lease = await _handoff_lease(parent_chat, [], prompt='', history_len=0)

    assert await resume.resume(lease) is False
    await _settle()

    assert turns == []
    assert len(delivered) == 1
    assert 'failed' in delivered[0]
    assert (await resume.ChatTurnLease.get(lease.id)).status == 'dropped'


async def test_report_delivery_runs_in_background_and_keeps_the_lease_fresh(tmp_path, monkeypatch):
    from cognitrix.sessions import agent_chats

    await _init_db(tmp_path)
    _helper_world(monkeypatch)
    release = asyncio.Event()
    delivered = []

    async def busy_caller(user_key, parent_agent_id, parent_id, text, **kwargs):
        delivered.append(text)
        await release.wait()  # the caller chat stays busy
        return 'started'

    monkeypatch.setattr(agent_chats, 'deliver_report', busy_caller)
    parent_chat = await _owned_session('user-1', 'agent-1')
    chat = [
        {'role': 'User', 'type': 'text', 'content': 'Compare vendors'},
        {'role': 'assistant', 'type': 'text', 'content': 'Saved answer.'},
        {'role': 'system', 'type': 'turn_timing', 'content': 'Took 1s'},
    ]
    _, lease = await _handoff_lease(parent_chat, chat, history_len=0)

    # recover_pass (and so heartbeat) is not held up by a busy caller chat.
    assert await asyncio.wait_for(resume.resume(lease), timeout=1.0) is False
    for _ in range(100):
        if delivered:
            break
        await asyncio.sleep(0.01)
    assert len(delivered) == 1 and 'Saved answer.' in delivered[0]

    # While delivery waits, heartbeat keeps the claimed lease fresh and ours.
    await resume.heartbeat()
    row = await resume.ChatTurnLease.get(lease.id)
    assert row.status == 'resuming'
    assert row.owner == resume.OWNER
    assert not resume._abandoned(row, datetime.now(UTC))
    assert resume._parse(row.heartbeat_at) > datetime.now(UTC) - timedelta(seconds=10)

    release.set()
    await _settle()
    assert (await resume.ChatTurnLease.get(lease.id)).status == 'ended'
    assert not resume._DELIVERING


async def test_shutdown_during_background_delivery_leaves_the_lease_open(tmp_path, monkeypatch):
    from cognitrix.sessions import agent_chats

    await _init_db(tmp_path)
    _helper_world(monkeypatch)
    started, release = asyncio.Event(), asyncio.Event()

    async def busy_caller(*args, **kwargs):
        started.set()
        await release.wait()
        return 'dropped'

    monkeypatch.setattr(agent_chats, 'deliver_report', busy_caller)
    parent_chat = await _owned_session('user-1', 'agent-1')
    chat = [
        {'role': 'User', 'type': 'text', 'content': 'Compare vendors'},
        {'role': 'assistant', 'type': 'text', 'content': 'Saved answer.'},
    ]
    _, lease = await _handoff_lease(parent_chat, chat, history_len=0)

    assert await resume.resume(lease) is False
    await asyncio.wait_for(started.wait(), timeout=2.0)
    resume.shutting_down()
    release.set()
    await _settle()

    # Not closed: the next engine claims it and delivers the report again.
    assert (await resume.ChatTurnLease.get(lease.id)).status == 'resuming'


@pytest.mark.parametrize('recorded, desktop, expected', [
    (None, '1', 'deny'),  # nothing recorded: no shell access, even on desktop
    ('bogus', '1', 'deny'),
    ('trusted_local', '0', 'deny'),  # this engine would not grant it
    ('trusted_local', '1', 'trusted_local'),
])
async def test_resumed_handoff_host_process_mode_fails_closed(tmp_path, monkeypatch, recorded, desktop, expected):
    from cognitrix.sessions import agent_chats

    await _init_db(tmp_path)
    _helper_world(monkeypatch)
    monkeypatch.setenv('COGNITRIX_DESKTOP', desktop)
    seen = []

    def capture_bg(*args, **kwargs):
        seen.append(kwargs.get('tool_context'))
        return SimpleNamespace(run_id='r-mode', user_key='user-1', agent_id='agent-2', session_id=str(args[2].id),
                               started_at='', caller_limit='', swarm_id='', running=False, on_finish=[],
                               started_by_agent=False, history_len=0)

    monkeypatch.setattr(agent_chats, 'run_in_background', capture_bg)
    parent_chat = await _owned_session('user-1', 'agent-1')
    extra = {} if recorded is None else {'host_process_mode': recorded}
    _, lease = await _handoff_lease(parent_chat, [{'role': 'User', 'type': 'text', 'content': 'Go'}], **extra)

    assert await resume.resume(lease) is True
    assert seen[0] is not None
    assert seen[0].host_process_mode.value == expected


def test_can_recover_handoff_rejects_unsaved_folder_limits():
    from cognitrix.tools.misc import _can_recover_handoff

    assert _can_recover_handoff(ToolExecutionContext(user_id='u')) is True
    assert _can_recover_handoff(SimpleNamespace(extra_dirs=('/tmp/x',))) is False
    assert _can_recover_handoff(SimpleNamespace(workdirs=['/w'])) is False
    assert _can_recover_handoff(SimpleNamespace(extra_dirs=())) is True
