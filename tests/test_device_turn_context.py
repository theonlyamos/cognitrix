"""The originating turn's authority and recovery on its selected device."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_chat_resume import _lease, _session, _settle, db, world  # noqa: F401 - fixtures

from cognitrix.devices import turns
from cognitrix.safety.approval_gate import web_turn_ctx
from cognitrix.safety.permissions import unattended_turn
from cognitrix.session_ownership import claim_new
from cognitrix.sessions import agent_chats, resume
from cognitrix.sessions import runs as chat_runs
from cognitrix.sessions.base import Session
from cognitrix.tools.utils import ToolExecutionContext

pytestmark = pytest.mark.usefixtures('db')


async def test_stop_before_executor_starts_releases_the_chat(monkeypatch):
    session = await _session([])
    agent = SimpleNamespace(id=session.agent_id)
    done = AsyncMock()
    turn = AsyncMock()
    monkeypatch.setattr(Session, '__call__', turn)

    run = agent_chats.run_in_background(str(session.user_id), agent, session, 'cancel me', on_done=done)
    assert run.stop()
    replacement = agent_chats.run_in_background(str(session.user_id), agent, session, 'next message')
    await _settle()

    assert run.status == 'stopped' and replacement.status == 'complete'
    assert [event['type'] for event in run.events] == ['turn_stopped']
    done.assert_awaited_once_with('stopped', '')
    turn.assert_awaited_once()
    assert turn.await_args.args[0] == 'next message'


async def test_only_the_executor_tracks_a_forwarded_agent_turn(monkeypatch):
    session = await _session([])
    agent = SimpleNamespace(id=session.agent_id, name='Helper')
    session.caller_limit = 'email:sender'
    monkeypatch.setattr(turns, 'runs_elsewhere', lambda session: 'other-device')
    forward = AsyncMock(return_value={'type': 'turn_complete', 'reply': 'done'})
    monkeypatch.setattr(turns, 'forward', forward)

    run = agent_chats.send_turn(str(session.user_id), agent, session, 'read the report')
    await _settle()
    assert run.status == 'complete'
    options = forward.await_args.args[-1]
    assert options['caller_limit'] == 'email:sender'
    assert options['attended'] is False and options['recovery_kind'] == 'agent'
    assert not await resume.ChatTurnLease.find({'session_id': str(session.id)})


async def test_unread_remote_agent_messages_finish_before_reporting_back(monkeypatch):
    session = await _session([])
    monkeypatch.setattr(turns, 'runs_elsewhere', lambda chat: 'other-device')
    first_reply = {'role': 'assistant', 'content': 'first answer'}

    async def answer(device, chat, text, emit, options):
        if text == 'first question':
            await Session.update_one({'id': str(chat.id)}, {'chat': [first_reply]})
            return {'type': 'turn_complete', 'reply': 'first answer',
                    'unsent': [{'content': 'one more question', 'source': 'web'}]}
        assert chat.chat == [first_reply]
        return {'type': 'turn_complete', 'reply': 'final answer'}

    forward = AsyncMock(side_effect=answer)
    monkeypatch.setattr(turns, 'forward', forward)
    done = AsyncMock()
    run = agent_chats.run_in_background(
        str(session.user_id), SimpleNamespace(id=session.agent_id), session, 'first question',
        caller_limit='channel:sender', recovery_kind='agent', on_done=done,
    )
    await _settle()
    assert 'unsent' not in run.events[-1]
    assert [call.args[2] for call in forward.await_args_list] == ['first question', 'one more question']
    assert all(call.args[-1]['caller_limit'] == 'channel:sender' for call in forward.await_args_list)
    done.assert_awaited_once_with('complete', 'final answer')


@pytest.mark.parametrize('attended,limit', [(True, ''), (False, 'channel:sender')])
@pytest.mark.usefixtures('world')
async def test_received_turn_preserves_origin_and_caller_permissions(monkeypatch, attended, limit):
    session = await _session([])
    # The database still has yesterday's caller limit and device choice.
    session.caller_limit = 'email:yesterday'
    session.runs_on = 'old-device'
    await session.save()
    await claim_new(str(session.id), str(session.user_id), str(session.agent_id))
    service = SimpleNamespace(engine=SimpleNamespace(owner=session.user_id),
                              home=SimpleNamespace(identity=lambda: SimpleNamespace(name='Runner')))
    monkeypatch.setattr(turns, 'sync', lambda: service)
    observed = []

    async def record(self, message, agent, **kwargs):
        ctx = web_turn_ctx.get()
        observed.append((ctx['caller_limit'], ctx['bypass'], unattended_turn.get(), self.runs_on))

    monkeypatch.setattr(Session, '__call__', record)
    result = await turns._chat_turn('sender', {
        'session_id': str(session.id), 'agent_id': str(session.agent_id), 'text': 'read the report',
        'history_revision': turns._history_revision(session), 'attended': attended, 'caller_limit': limit,
        'bypass_permissions': True, 'recovery_kind': 'agent' if not attended else '',
    }, AsyncMock())
    await _settle()
    assert result['type'] == 'turn_complete'
    run = chat_runs.get_run(str(session.user_id), str(session.id))
    assert observed == [(limit, attended, not attended, 'old-device')]
    assert not run.follows_up and run.started_by_agent is (not attended)
    lease, = await resume.ChatTurnLease.find({'session_id': str(session.id)})
    assert lease.kind == ('web' if attended else 'agent')
    assert lease.caller_limit == limit


@pytest.mark.parametrize('kwargs', [
    {'tool_context': ToolExecutionContext(read_only=True)},
    {'setup': lambda: 1},
    {'swarm_id': 'swarm'},
])
async def test_scoped_background_turn_never_forwards_with_owner_permissions(monkeypatch, kwargs):
    session = await _session([])
    monkeypatch.setattr(turns, 'runs_elsewhere', lambda chat: 'other-device')
    forward = AsyncMock()
    monkeypatch.setattr(turns, 'forward', forward)
    run = agent_chats.run_in_background(str(session.user_id), SimpleNamespace(id=session.agent_id),
                                        session, 'read the report', **kwargs)
    await _settle()
    assert run.status == 'error' and 'permissions' in run.events[-1]['content']
    forward.assert_not_awaited()


@pytest.mark.usefixtures('world')
async def test_recovery_stays_on_the_executor_and_preserves_lease_permissions(monkeypatch):
    chat = await _session([{'role': 'user', 'content': 'read the report'}])
    lease = await _lease(chat, kind='agent')
    lease.caller_limit = 'channel:sender'
    await lease.save()
    monkeypatch.setattr(turns, 'runs_elsewhere', lambda session: 'newly-picked-device')
    seen = []

    async def record(self, message, agent, **kwargs):
        seen.append((type(message), web_turn_ctx.get()['caller_limit']))

    monkeypatch.setattr(Session, '__call__', record)
    assert await resume.recover_pass() == 1
    await _settle()
    assert seen == [(resume.ContinueTurn, 'channel:sender')]


async def test_start_chat_rejects_a_paired_computer_with_another_executor(monkeypatch):
    from cognitrix.tools import chats, paired

    monkeypatch.setattr(chats, '_who', lambda: 'u1')
    monkeypatch.setattr(chats, '_group_device', lambda owner, ref: 'other-device')
    monkeypatch.setattr(paired, 'refusal', lambda action: None)
    monkeypatch.setattr(paired, 'pick_computer', AsyncMock(return_value=(SimpleNamespace(id='pc'), '')))
    create = AsyncMock()
    monkeypatch.setattr(agent_chats, 'create_chat', create)
    outcome = await chats._start('list files', '', False, 'pc', 'other-device', SimpleNamespace(id='a'))
    assert outcome.error.code == 'conflicting_devices'
    create.assert_not_awaited()
