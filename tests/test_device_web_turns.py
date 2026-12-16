"""Web controls use the chat's executing device and preserve the selected mode."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cognitrix.devices import inbox, turns
from cognitrix.devices.calls import CallError
from cognitrix.sessions import runs
from cognitrix.utils.sse import SSEManager


@pytest.fixture
def manager(monkeypatch):
    agent = SimpleNamespace(id='agent')
    session = SimpleNamespace(id='web-chat', user_id='owner', agent_id=agent.id, runs_on='runner',
                              project_id=None, computer=None, chat=[])
    manager = SSEManager(agent)
    manager.user_key = session.user_id
    monkeypatch.setattr(manager, '_resolve_session', AsyncMock(return_value=session))
    monkeypatch.setattr(turns, 'runs_elsewhere', lambda chat: chat.runs_on)
    monkeypatch.setattr(turns, 'held_elsewhere', lambda chat: None)
    return manager


async def test_remote_task_mode_fails_before_starting_a_chat(manager, monkeypatch):
    forward = AsyncMock()
    monkeypatch.setattr(turns, 'forward', forward)
    await manager._start_chat_action({'session_id': 'web-chat', 'content': 'plan', 'execution_mode': 'task'},
                                     *manager._open_turn_output())
    assert manager.turn_terminal['type'] == 'error'
    assert 'start a task' in manager.turn_terminal['content']
    forward.assert_not_called()


async def test_removed_pin_prevents_execution_until_changed(monkeypatch):
    session = SimpleNamespace(id='chat', user_id='owner', runs_on='removed', save=AsyncMock())
    monkeypatch.setattr(turns, 'sync', lambda: SimpleNamespace())
    monkeypatch.setattr(turns, 'can_run_on_device', lambda chat: True)
    monkeypatch.setattr(turns, 'this_device', lambda: 'here')
    monkeypatch.setattr(turns, 'members', lambda: {'here': {}})
    assert turns.runs_elsewhere(session) == 'removed'
    terminal = await turns.forward('removed', session, 'go', AsyncMock())
    assert terminal['type'] == 'error' and 'no longer in your group' in terminal['content']
    session.save.assert_not_awaited()


async def test_remote_web_turn_preserves_composer_choices(manager, monkeypatch):
    forward = AsyncMock(return_value={'type': 'turn_complete', 'session_id': 'web-chat'})
    monkeypatch.setattr(turns, 'forward', forward)
    await manager._start_chat_action({'session_id': 'web-chat', 'content': 'go', 'swarm': True,
                                      'reasoning_effort': 'high', 'bypass_permissions': True},
                                     *manager._open_turn_output())
    assert manager.turn_terminal['type'] == 'turn_complete'
    assert forward.await_args.args[-1] == {'swarm': True, 'reasoning_effort': 'high', 'attended': True,
                                          'caller_limit': '', 'bypass_permissions': True}


async def test_remote_web_inbox_is_bound_to_peer_and_original_run(monkeypatch):
    origin = runs.ChatRun('owner-here', 'agent', 'web-chat', remote_device='there')
    executor = runs.ChatRun('owner-there', 'agent', 'web-chat', steerable=True,
                            forwarded_from=('here', origin.run_id))
    remote = SimpleNamespace(engine=SimpleNamespace(owner=executor.user_key))
    local = SimpleNamespace(engine=SimpleNamespace(owner=origin.user_key))
    monkeypatch.setattr(runs, 'get_run', lambda owner, sid: executor if (owner, sid) == (
        executor.user_key, executor.session_id) else None)

    async def call(device, op, args):
        assert (device, op) == ('there', 'chat_inbox')
        with monkeypatch.context() as patch:
            patch.setattr(turns, 'sync', lambda: remote)
            assert await inbox._handle('another-peer', args, None) is None
            assert await inbox._handle('here', {**args, 'sender_run_id': 'ended-run'}, None) is None
            return await inbox._handle('here', args, None)

    local.call = call
    monkeypatch.setattr(turns, 'sync', lambda: local)
    queued = await inbox.edit(origin, text='change the date')
    assert executor.inbox[0].as_dict() == queued
    assert origin.inbox == []
    assert await inbox.edit(origin, withdraw=queued['id']) == queued
    assert executor.inbox == []

    with pytest.raises(CallError, match='empty'):
        await inbox.edit(origin, text='  ')
    executor.finish({'type': 'turn_complete'})
    assert await inbox.edit(origin, text='late') is None


async def test_remote_web_inbox_reorder_rpc_forwarding(monkeypatch):
    origin = runs.ChatRun('owner-here', 'agent', 'web-chat', remote_device='there')
    executor = runs.ChatRun('owner-there', 'agent', 'web-chat', steerable=True,
                            forwarded_from=('here', origin.run_id))
    remote = SimpleNamespace(engine=SimpleNamespace(owner=executor.user_key))
    local = SimpleNamespace(engine=SimpleNamespace(owner=origin.user_key))
    monkeypatch.setattr(runs, 'get_run', lambda owner, sid: executor if (owner, sid) == (
        executor.user_key, executor.session_id) else None)

    seen_calls = []

    async def call(device, op, args):
        seen_calls.append((device, op, args))
        with monkeypatch.context() as patch:
            patch.setattr(turns, 'sync', lambda: remote)
            assert await inbox._handle('another-peer', args, None) is None
            assert await inbox._handle('here', {**args, 'sender_run_id': 'wrong-run'}, None) is None
            return await inbox._handle('here', args, None)

    local.call = call
    monkeypatch.setattr(turns, 'sync', lambda: local)

    first = await inbox.edit(origin, text='first step')
    second = await inbox.edit(origin, text='second step')
    third = await inbox.edit(origin, text='third step')
    assert first and second and third

    reordered = await inbox.edit(origin, reorder=[third['id'], first['id']])
    assert [m['id'] for m in reordered] == [third['id'], first['id'], second['id']]
    assert [m.id for m in executor.inbox] == [third['id'], first['id'], second['id']]
    assert seen_calls[-1] == (
        'there',
        'chat_inbox',
        {'session_id': 'web-chat', 'sender_run_id': origin.run_id, 'reorder': [third['id'], first['id']]},
    )
    events = [e for e in executor.events if e.get('type') == 'inbox_reordered']
    assert len(events) == 1
    assert [m['id'] for m in events[0]['messages']] == [third['id'], first['id'], second['id']]

    with pytest.raises(CallError, match='list of message ids'):
        await inbox.edit(origin, reorder=[123])  # type: ignore[list-item]

    executor.finish({'type': 'turn_complete'})
    assert await inbox.edit(origin, reorder=[first['id'], second['id']]) is None


async def test_stop_returns_only_the_executors_unread_messages(manager, monkeypatch):
    ready = asyncio.Event()
    stopped = asyncio.Event()
    executor = runs.ChatRun('owner-there', 'agent', 'web-chat', steerable=True)

    def stop_executor():
        executor.finish({'type': 'turn_stopped', 'content': '', 'session_id': 'web-chat'})
        stopped.set()
        return True

    executor.stop = stop_executor

    async def forward(device, session, text, emit, options):
        mirror = runs.get_run('owner', session.id)
        mirror.remote_device = device
        executor.forwarded_from = ('here', mirror.run_id)
        executor.steer('already read')
        executor.take_inbox()
        executor.steer('send this one next')
        ready.set()
        await stopped.wait()
        return executor.events[-1]

    calls = []

    async def call(device, op, args, *, timeout):
        calls.append((device, op))
        with monkeypatch.context() as patch:
            patch.setattr(turns, 'sync', lambda: SimpleNamespace(engine=SimpleNamespace(owner='owner-there')))
            patch.setitem(runs._RUNS, ('owner-there', 'web-chat'), executor)
            assert not await inbox._stop('another-peer', args, None)
            assert not await inbox._stop('here', {**args, 'sender_run_id': 'other-run'}, None)
            assert executor.running
            assert await inbox._stop('here', args, None)
            # An already finished executor may still be returning its result.
            return await inbox._stop('here', args, None)

    monkeypatch.setattr(turns, 'forward', forward)
    monkeypatch.setattr(turns, 'sync', lambda: SimpleNamespace(engine=SimpleNamespace(owner='owner'), call=call))
    manager.begin_turn()
    task = manager._start_chat_action({'session_id': 'web-chat', 'content': 'go'}, *manager._open_turn_output())
    await asyncio.wait_for(ready.wait(), 2)
    mirror = runs.get_run('owner', 'web-chat')
    assert mirror.stop() and manager.stop_current_turn()
    await asyncio.wait_for(task, 2)
    assert calls == [('runner', 'chat_stop')]
    assert manager.turn_terminal == mirror.events[-1] == executor.events[-1]
    assert [message['content'] for message in manager.turn_terminal['unsent']] == ['send this one next']


@pytest.mark.parametrize('outcome', ['disconnect', 'timeout', 'cancel'])
async def test_unconfirmed_stop_cancels_proxy_without_resending(manager, monkeypatch, outcome):
    ready = asyncio.Event()
    cancelled = asyncio.Event()

    async def forward(device, session, text, emit, options):
        runs.get_run('owner', session.id).remote_device = device
        await emit({'type': 'message_queued', 'id': 'q', 'content': 'possibly read'})
        ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    stop = AsyncMock(return_value=True)
    if outcome == 'disconnect':
        stop.side_effect = CallError('interrupted', 'disconnected')
    monkeypatch.setattr(inbox, 'stop', stop)
    monkeypatch.setattr('cognitrix.utils.sse._REMOTE_STOP_TIMEOUT_S', 0.02)
    monkeypatch.setattr(turns, 'forward', forward)
    manager.begin_turn()
    task = manager._start_chat_action({'session_id': 'web-chat', 'content': 'go'}, *manager._open_turn_output())
    await asyncio.wait_for(ready.wait(), 2)
    if outcome == 'cancel':
        task.cancel()  # shutdown or another ordinary cancellation
    else:
        assert manager.stop_current_turn()
    await asyncio.wait_for(task, 2)
    assert cancelled.is_set()
    assert 'unsent' not in manager.turn_terminal
    if outcome == 'cancel':
        assert manager.turn_terminal['type'] == 'turn_stopped'
        stop.assert_not_awaited()
    else:
        assert manager.turn_terminal['type'] == 'error'
        assert 'confirm the stop' in manager.turn_terminal['content']
        stop.assert_awaited_once()


async def test_regenerating_with_kept_files_elsewhere_asks_to_attach_them_again(manager, monkeypatch):
    from cognitrix.utils import sse

    forward = AsyncMock()
    monkeypatch.setattr(turns, 'forward', forward)
    monkeypatch.setattr(turns, 'name_of', lambda device: 'VPS')
    monkeypatch.setattr(sse, '_kept_turn_document_ids', AsyncMock(return_value=('doc-1',)))
    await manager._start_chat_action({'session_id': 'web-chat', 'content': 'again'}, *manager._open_turn_output())
    assert manager.turn_terminal['type'] == 'error' and 'Attach them again' in manager.turn_terminal['content']
    forward.assert_not_called()


async def test_regenerating_with_kept_pictures_elsewhere_needs_a_device_that_takes_them(manager, monkeypatch):
    from cognitrix.utils import sse

    forward = AsyncMock(return_value={'type': 'turn_complete', 'session_id': 'web-chat'})
    monkeypatch.setattr(turns, 'forward', forward)
    monkeypatch.setattr(sse, '_kept_turn_document_ids', AsyncMock(return_value=()))
    monkeypatch.setattr(sse, '_kept_turn_image_ids', lambda session: (('pic-1',), None))
    await manager._start_chat_action({'session_id': 'web-chat', 'content': 'again'}, *manager._open_turn_output())
    assert manager.turn_terminal['type'] == 'turn_complete'
    assert forward.await_args.kwargs == {'media': True}


async def test_two_edit_sources_are_refused_before_sending(manager, monkeypatch):
    forward = AsyncMock()
    monkeypatch.setattr(turns, 'forward', forward)
    await manager._start_chat_action({'session_id': 'web-chat', 'content': 'edit', 'edit_source_artifact_id': 'p1',
                                      'edit_source_image_index': 0}, *manager._open_turn_output())
    forward.assert_not_called()  # shown as an error, as for a local turn
