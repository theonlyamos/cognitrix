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

    for _ in range(80):
        await asyncio.sleep(0.01)
        if not resume._TASKS and not agent_chats._TASKS and not any(r.running for r in chat_runs._RUNS.values()):
            break
    if agent_chats._TASKS:
        await asyncio.gather(*list(agent_chats._TASKS), return_exceptions=True)
    if resume._TASKS:
        await asyncio.gather(*list(resume._TASKS), return_exceptions=True)


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    chat_runs._RUNS.clear()
    resume._TRACKED.clear()
    monkeypatch.setattr(resume, '_SHUTTING_DOWN', False)
    yield
    chat_runs._RUNS.clear()
    resume._TRACKED.clear()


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
    assert saved.started_by['depth'] == 1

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
    from cognitrix.tools.misc import HANDOFF_TURN_SECONDS, _CALL_AGENT_DEPTH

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
            'depth': 2,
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
