"""Calls between a person's devices, and chats whose turns run on another device
(cognitrix/devices/calls.py, cognitrix/devices/turns.py)."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from test_device_sync import _pair, _until, template, two  # noqa: F401 - fixtures

from cognitrix.devices import calls, turns
from cognitrix.devices import service as service_module

pytestmark = pytest.mark.sqlite_only


@pytest.fixture
async def paired(two):  # noqa: F811 - the fixture of that name
    a, b, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    return sa, sb


async def test_a_device_calls_another_and_hears_its_events(paired, monkeypatch):
    sa, sb = paired
    seen_by = []

    async def echo(peer, args, send):
        seen_by.append(peer)
        for i in range(3):
            await send({'n': i})
        return {'got': args['x']}

    monkeypatch.setitem(calls.OPS, 'echo', echo)
    events = []

    async def on_event(e):
        events.append(e)

    result = await sa.call(sb.home.identity().id, 'echo', {'x': 7}, on_event=on_event)
    assert result == {'got': 7}
    assert events == [{'n': 0}, {'n': 1}, {'n': 2}]
    assert seen_by == [sa.home.identity().id]


async def test_unknown_requests_and_failures_come_back_as_errors(paired, monkeypatch):
    sa, sb = paired

    async def broken(peer, args, send):
        raise calls.CallError('busy', 'Already running.')

    monkeypatch.setitem(calls.OPS, 'broken', broken)
    with pytest.raises(calls.CallError) as no_such:
        await sa.call(sb.home.identity().id, 'no-such-op')
    assert no_such.value.code == 'unknown'
    with pytest.raises(calls.CallError) as busy:
        await sa.call(sb.home.identity().id, 'broken')
    assert (busy.value.code, busy.value.message) == ('busy', 'Already running.')
    with pytest.raises(calls.CallError) as offline:
        await sa.call('not-a-device', 'echo')
    assert offline.value.code == 'offline'


async def test_cancelling_a_call_stops_it_on_the_other_device(paired, monkeypatch):
    sa, sb = paired
    started, stopped = asyncio.Event(), asyncio.Event()

    async def slow(peer, args, send):
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            stopped.set()
            raise

    monkeypatch.setitem(calls.OPS, 'slow', slow)
    task = asyncio.create_task(sa.call(sb.home.identity().id, 'slow', timeout=None))
    await asyncio.wait_for(started.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(stopped.wait(), 10)


async def test_a_call_fails_when_the_other_device_goes_away(paired, monkeypatch):
    sa, sb = paired

    async def forever(peer, args, send):
        await asyncio.sleep(60)

    monkeypatch.setitem(calls.OPS, 'forever', forever)
    task = asyncio.create_task(sa.call(sb.home.identity().id, 'forever', timeout=None))
    await _until(lambda: sb._serving)
    for channel in list(sb.channels.values()):
        await channel.close()
    with pytest.raises(calls.CallError) as gone:
        await asyncio.wait_for(task, 10)
    assert gone.value.code == 'interrupted'


def _chat(owner: str, **extra):
    async def save():
        return None

    fields = {'id': 'chat-1', 'user_id': owner, 'agent_id': 'agent-1', 'incognito': False, 'public_link_id': None,
              'visitor_key': None, 'runs_on': None, 'turn_on': None, 'turn_at': None, 'save': save}
    return SimpleNamespace(**{**fields, **extra})


async def test_a_chat_turn_runs_on_the_picked_device_and_streams_back(paired, monkeypatch):
    sa, sb = paired
    monkeypatch.setattr(service_module, '_service', sa)
    chat = _chat(sa.engine.owner, runs_on=sb.home.identity().id)
    assert turns.runs_elsewhere(chat) == sb.home.identity().id
    asked = []

    approved = asyncio.Event()
    answered = []

    async def chat_turn(peer, args, send):
        asked.append(args)
        await send({'type': turns.IDLE})
        await send({'type': 'approval_request', 'request_id': 'ap-1'})
        await approved.wait()
        await send({'type': 'text', 'content': 'Hello from the VPS'})
        return {'type': 'turn_complete', 'content': '', 'reply': 'Hello from the VPS'}

    async def approval(peer, args, send):
        answered.append(args)
        approved.set()
        return True

    monkeypatch.setitem(calls.OPS, 'chat_turn', chat_turn)
    monkeypatch.setitem(calls.OPS, 'approval', approval)
    shown = []

    async def emit(event):
        shown.append(event)

    turn = asyncio.create_task(
        turns.forward(sb.home.identity().id, chat, 'hi', emit, {'reasoning_effort': 'high'}))
    await _until(lambda: shown)
    # The approval it asked for is answered on the device that asked, and a
    # replay of this chat still shows it until then.
    owner = sa.engine.owner
    assert turns.pending_remote(owner, 'approval', 'ap-1').device == sb.home.identity().id
    from cognitrix.sessions.runs import _still_relevant

    assert _still_relevant({'type': 'approval_request', 'request_id': 'ap-1'}, owner)
    assert await turns.answer(owner, 'approval', 'ap-1', {'approved': True})
    assert answered == [{'request_id': 'ap-1', 'approved': True}]
    assert not turns.pending_remote(owner, 'approval', 'ap-1')
    assert not _still_relevant({'type': 'approval_request', 'request_id': 'ap-1'}, owner)
    terminal = await turn
    assert asked[0]['session_id'] == 'chat-1' and asked[0]['text'] == 'hi' and asked[0]['reasoning_effort'] == 'high'
    # Idle pings stay between the devices; the rest shows here as it came.
    assert [e['type'] for e in shown] == ['approval_request', 'text']
    assert terminal['type'] == 'turn_complete' and terminal['session_id'] == 'chat-1'


async def test_prompts_a_finished_remote_turn_left_unanswered_are_dropped(paired, monkeypatch):
    sa, sb = paired
    monkeypatch.setattr(service_module, '_service', sa)

    async def chat_turn(peer, args, send):
        await send({'type': 'question_request', 'request_id': 'q-1'})
        return {'type': 'turn_stopped', 'content': ''}

    monkeypatch.setitem(calls.OPS, 'chat_turn', chat_turn)

    async def emit(event):
        return None

    await turns.forward(sb.home.identity().id, _chat(sa.engine.owner), 'hi', emit)
    assert not turns.pending_remote(sa.engine.owner, 'question', 'q-1')


async def test_a_turn_sent_here_executes_locally_without_changing_its_pin(paired, monkeypatch):
    from unittest.mock import AsyncMock

    from cognitrix import session_ownership
    from cognitrix.agents import access
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session

    sa, sb = paired
    monkeypatch.setattr(service_module, '_service', sb)
    # A valid call runs on its destination even when the persistent pick differs.
    chat = _chat(sb.engine.owner, runs_on=sa.home.identity().id)
    seen = []

    class Run:
        running = False
        status = 'complete'
        stop = None
        events = [{'type': 'turn_complete', 'content': ''}]

        async def follow(self):
            yield self.events[-1]

    def run_in_background(owner, agent, session, text, **options):
        seen.append((options['force_local'], session.runs_on))
        return Run()

    monkeypatch.setattr(Session, 'get', AsyncMock(return_value=chat))
    monkeypatch.setattr(session_ownership, 'require_active_owned', AsyncMock())
    monkeypatch.setattr(access, 'find_visible_agent', AsyncMock(return_value=SimpleNamespace(id=chat.agent_id, llm=None)))
    monkeypatch.setattr(agent_chats, 'run_in_background', run_in_background)
    monkeypatch.setattr(agent_chats, 'last_reply', lambda session: 'done')

    terminal = await calls.OPS['chat_turn'](sa.home.identity().id, {
        'session_id': chat.id, 'agent_id': chat.agent_id, 'history_revision': turns._history_revision(chat),
        'text': 'hi', 'attended': False, 'caller_limit': '',
    }, AsyncMock())
    assert seen == [(True, sa.home.identity().id)]
    assert terminal['type'] == 'turn_complete' and terminal['reply'] == 'done'


async def test_an_offline_device_says_so_instead_of_running(paired, monkeypatch):
    sa, sb = paired
    monkeypatch.setattr(service_module, '_service', sa)
    chat = _chat(sa.engine.owner, runs_on=sb.home.identity().id)
    sa.channels.pop(sb.home.identity().id)
    terminal = await turns.forward(sb.home.identity().id, chat, 'hi', lambda e: None)
    assert terminal['type'] == 'error' and 'VPS is offline' in terminal['content']


async def test_only_group_devices_can_be_picked_and_a_held_chat_is_busy(paired, monkeypatch):
    sa, sb = paired
    monkeypatch.setattr(service_module, '_service', sa)
    vps = sb.home.identity().id
    chat = _chat(sa.engine.owner)
    assert turns.validate_pick(chat, vps) == vps
    assert turns.validate_pick(chat, sa.home.identity().id) == sa.home.identity().id
    assert turns.validate_pick(chat, '') is None
    with pytest.raises(ValueError, match='group'):
        turns.validate_pick(chat, 'someone-else')
    # Someone else's chat on this install, an incognito one: never sent elsewhere.
    assert turns.runs_elsewhere(_chat('another-person', runs_on=vps)) is None
    assert turns.runs_elsewhere(SimpleNamespace(**{**vars(_chat(sa.engine.owner, runs_on=vps)), 'incognito': True})) \
        is None
    # A turn running on the VPS holds the chat until its hold lapses.
    held = _chat(sa.engine.owner, turn_on=vps, turn_at=time.time())
    assert turns.held_elsewhere(held) == vps
    assert 'VPS' in turns.busy_text(vps)
    held.turn_at = time.time() - turns.HOLD_S - 1
    assert turns.held_elsewhere(held) is None


async def test_runs_on_api_preserves_a_local_pin_and_rejects_incognito(paired, monkeypatch):
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from cognitrix.api.routes import devices, sessions
    from cognitrix.sessions.base import Session

    sa, sb = paired
    monkeypatch.setattr(service_module, '_service', sa)
    owner = sa.engine.owner
    ctx = SimpleNamespace(user=SimpleNamespace(id=owner))
    chat = Session(id='chat-1', user_id=owner, agent_id='agent-1')
    monkeypatch.setattr(sessions, '_load_authorized_session', AsyncMock(return_value=(None, chat)))
    save = AsyncMock()
    monkeypatch.setattr(Session, 'update_one', save)

    local_id = turns.this_device()
    await devices.put_runs_on(chat.id, devices.RunsOnBody(device=local_id), ctx)
    assert (await devices.get_runs_on(chat.id, ctx))['runs_on'] == local_id
    assert turns.runs_elsewhere(chat) is None
    save.assert_awaited_once_with({'id': chat.id}, {'runs_on': local_id})

    chat.incognito = True
    with pytest.raises(HTTPException) as caught:
        await devices.put_runs_on(chat.id, devices.RunsOnBody(device=sb.home.identity().id), ctx)
    assert caught.value.status_code == 400
    assert save.await_count == 1


async def test_a_running_turn_holds_its_chat_and_lets_go_after(paired, monkeypatch):
    from unittest.mock import AsyncMock

    from cognitrix.sessions import base

    sa, sb = paired
    monkeypatch.setattr(service_module, '_service', sa)
    writes = []

    async def update_one(query, values):
        writes.append(dict(values))

    monkeypatch.setattr(base.Session, 'update_one', staticmethod(update_one))
    chat = _chat(sa.engine.owner)
    monkeypatch.setattr(base.Session, 'get', AsyncMock(return_value=chat))
    async with turns.hold(chat):
        assert chat.turn_on == sa.home.identity().id and chat.turn_at
    assert chat.turn_on is None and chat.turn_at is None
    assert writes[0]['turn_on'] == sa.home.identity().id and writes[-1] == {'turn_on': None, 'turn_at': None}


async def test_agents_name_another_device_by_name_or_id(paired, monkeypatch):
    from cognitrix.sessions.agent_chats import AgentChatError
    from cognitrix.tools.chats import _group_device

    sa, sb = paired
    monkeypatch.setattr(service_module, '_service', sa)
    owner = sa.engine.owner
    vps = sb.home.identity().id
    assert _group_device(owner, 'vps') == vps
    assert _group_device(owner, vps) == vps
    assert _group_device(owner, 'Laptop') == ''  # this device: runs here
    with pytest.raises(AgentChatError) as missing:
        _group_device(owner, 'Office mini')
    assert missing.value.code == 'device_not_found' and 'VPS' in missing.value.message
    with pytest.raises(AgentChatError) as other:
        _group_device('someone-else', 'vps')
    assert other.value.code == 'no_devices'
