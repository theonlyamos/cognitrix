"""Admission and destination-side checks for synced chat turns."""
import asyncio
import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_device_sync import _pair, _session, _until, pair, template, two  # noqa: F401 - paired device fixtures

from cognitrix import session_ownership
from cognitrix.agents import access
from cognitrix.devices import calls, turns
from cognitrix.sessions import agent_chats, runs
from cognitrix.sessions.base import Session

pytestmark = pytest.mark.sqlite_only


@pytest.fixture
async def devices(two):  # noqa: F811 - imported pytest fixture
    _, _, first, second = two
    await _pair(first, second)
    await _until(lambda: len(first.channels) == len(second.channels) == 1)
    return first, second


def chat(device, **fields):
    return SimpleNamespace(**{
        'id': 'admission-test', 'agent_id': 'test-agent', 'user_id': device.engine.owner,
        'chat': [], 'turn_on': None, 'turn_at': None, **fields,
    })


async def enter(device, session, entered, release):
    token = calls.serving_device.set(device)
    try:
        async with turns.hold(session):
            entered.set()
            await release.wait()
    finally:
        calls.serving_device.reset(token)


async def test_checkpoint_preserves_newer_device_pick_and_hold(pair, monkeypatch):  # noqa: F811 - imported pytest fixture
    from odbms import DBMS

    from cognitrix.devices import chat_merge

    device, _ = pair
    sid = str(uuid.uuid4())
    _session(device, sid, [], agent_id=device.add_agent('Helper'), datetime='2026-12-05 09:00')
    await DBMS.initialize_async('sqlite', database=str(device.path))
    chat_merge.set_active(True)
    try:
        session = await Session.get(sid)
        await Session.update_one({'id': sid}, {'turn_on': 'other', 'turn_at': 123.0, 'runs_on': 'other'})
        # Sync writes through its own connection after the checkpoint's
        # history read, including a fresh heartbeat and another device pick.
        read = Session.get
        wrote = False

        async def read_before_sync(session_id):
            nonlocal wrote
            stored = await read(session_id)
            if not wrote:
                wrote = True
                device.run('UPDATE sessions SET turn_at=?, runs_on=? WHERE id=?', 456.0, 'laptop', sid)
            return stored

        monkeypatch.setattr(Session, 'get', read_before_sync)
        session.chat.append({'role': 'assistant', 'content': 'checkpoint'})
        await session.save()
        saved = await Session.get(sid)
        assert (saved.turn_on, saved.turn_at, saved.runs_on) == ('other', 456.0, 'laptop')
        assert (session.turn_at, session.runs_on) == (456.0, 'laptop')
        session.runs_on = 'new-pick'
        await session.save()
        assert (await Session.get(sid)).runs_on == 'new-pick'
        await session.set_runs_on(None)
        await session.save()
        assert (await Session.get(sid)).runs_on is None
        await session.set_runs_on('laptop')
        device.run('DELETE FROM sessions WHERE id=?', sid)
        await session.save()
        recreated = await Session.get(sid)
        assert recreated.runs_on == 'laptop' and recreated.chat == session.chat
    finally:
        chat_merge.set_active(False)


async def test_simultaneous_devices_grant_one_turn_then_release(devices, monkeypatch):
    monkeypatch.setattr(Session, 'get', AsyncMock(return_value=None))
    monkeypatch.setattr(Session, 'update_one', AsyncMock())
    release = asyncio.Event()
    entered = [asyncio.Event(), asyncio.Event()]
    tasks = [asyncio.create_task(enter(svc, chat(svc), active, release))
             for svc, active in zip(devices, entered, strict=True)]
    try:
        done, pending = await asyncio.wait(tasks, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        assert len(done) == len(pending) == 1
        with pytest.raises(calls.CallError, match='running') as busy:
            done.pop().result()
        assert busy.value.code == 'busy'
        await _until(lambda: sum(e.is_set() for e in entered) == 1)
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert all(not svc.turn_claims for svc in devices)
    other = devices[1] if entered[0].is_set() else devices[0]
    await enter(other, chat(other), asyncio.Event(), release)


async def test_restarted_executor_reclaims_remote_vote_with_a_new_token(devices, monkeypatch):
    runner, peer = devices
    sid, device = chat(runner).id, runner.home.identity().id
    old_token = 'a' * 32
    peer.turn_claims[sid] = (device, old_token, time.monotonic() + turns.HOLD_S)
    monkeypatch.setattr(Session, 'get', AsyncMock(return_value=chat(runner, turn_on=device, turn_at=time.time())))
    monkeypatch.setattr(Session, 'update_one', AsyncMock())
    entered, release = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(enter(runner, chat(runner), entered, release))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert peer.turn_claims[sid][:2] == runner.turn_claims[sid][:2]
        assert peer.turn_claims[sid][1] != old_token
        turns._release(peer, sid, device, old_token)
        assert sid in peer.turn_claims
        with pytest.raises(calls.CallError, match='running'):
            await enter(runner, chat(runner), asyncio.Event(), asyncio.Event())
        assert sid in peer.turn_claims
    finally:
        release.set()
        await task
    assert not peer.turn_claims and not runner.local_turns


async def test_background_admission_rechecks_known_foreign_hold(devices, monkeypatch):
    a, b = devices
    stale = chat(a)
    held = chat(a, turn_on=b.home.identity().id, turn_at=time.time())
    monkeypatch.setattr(Session, 'get', AsyncMock(return_value=held))
    update = AsyncMock()
    monkeypatch.setattr(Session, 'update_one', update)
    with pytest.raises(calls.CallError, match='running') as busy:
        await enter(a, stale, asyncio.Event(), asyncio.Event())
    assert busy.value.code == 'busy'
    update.assert_not_awaited()
    assert not a.turn_claims


async def test_task_mode_checks_foreign_hold_before_creating_a_task(devices, monkeypatch):
    from cognitrix.tasks.base import Task
    from cognitrix.tasks.handler import handle_multi_step_task

    runner, peer = devices
    session = chat(runner, turn_on=peer.home.identity().id, turn_at=time.time())
    monkeypatch.setattr(Session, 'get', AsyncMock(return_value=session))
    create = AsyncMock()
    monkeypatch.setattr(Task, 'save', create)
    token = calls.serving_device.set(runner)
    try:
        with pytest.raises(calls.CallError, match='running'):
            await handle_multi_step_task('Run a task', SimpleNamespace(id='agent'), session, None)
    finally:
        calls.serving_device.reset(token)
    create.assert_not_awaited()


async def test_mixed_version_offline_turns_can_start_and_reconcile_on_reconnect(devices, monkeypatch):
    # Phase-1 connections have no claim protocol, like two offline replicas.
    # Once the updated peers reconnect, their heartbeats choose one survivor.
    devices = sorted(devices, key=lambda svc: svc.home.identity().id)
    monkeypatch.setattr(Session, 'get', AsyncMock(return_value=None))
    monkeypatch.setattr(Session, 'update_one', AsyncMock())
    monkeypatch.setattr(turns, 'BEAT_S', 0.05)
    channels = [next(iter(svc.channels.values())) for svc in devices]
    capabilities = [ch.peer['caps'] for ch in channels]
    for channel in channels:
        monkeypatch.setitem(channel.peer, 'caps', [])
    entered = [asyncio.Event(), asyncio.Event()]
    release = asyncio.Event()
    tasks = [asyncio.create_task(enter(svc, chat(svc), active, release))
             for svc, active in zip(devices, entered, strict=True)]
    try:
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in entered)), 5)
        for channel, support in zip(channels, capabilities, strict=True):
            channel.peer['caps'] = support
        await _until(tasks[1].done)
        assert tasks[1].cancelled()
        assert not tasks[0].done()
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert all(not svc.turn_claims for svc in devices)


@pytest.fixture
async def receiver(devices, monkeypatch):
    sender, destination = devices
    session = chat(destination, chat=[{'role': 'user', 'content': 'current history'}])
    monkeypatch.setattr(Session, 'get', AsyncMock(return_value=session))
    binding = AsyncMock()
    visible = AsyncMock(return_value=SimpleNamespace(id=session.agent_id, llm=None))
    monkeypatch.setattr(session_ownership, 'require_active_owned', binding)
    monkeypatch.setattr(access, 'find_visible_agent', visible)
    args = {'session_id': session.id, 'agent_id': session.agent_id, 'text': 'next turn',
            'history_revision': turns._history_revision(session), 'attended': True, 'caller_limit': ''}
    token = calls.serving_device.set(destination)
    try:
        yield sender, destination, session, args, binding, visible
    finally:
        calls.serving_device.reset(token)
        runs._RUNS.pop((session.user_id, session.id), None)


@pytest.mark.parametrize('mismatch', ['binding', 'visibility', 'agent', 'history'])
async def test_receiver_rejects_unavailable_or_changed_chat(mismatch, receiver, monkeypatch):
    sender, _, session, args, binding, visible = receiver
    if mismatch == 'binding':
        binding.side_effect = session_ownership.OwnershipConflict('deleting')
    elif mismatch == 'visibility':
        visible.return_value = None
    elif mismatch == 'agent':
        args['agent_id'] = 'other-agent'
    else:
        session.chat.clear()
    dispatch = AsyncMock()
    monkeypatch.setattr(agent_chats, 'run_in_background', dispatch)
    with pytest.raises(calls.CallError) as rejected:
        await turns._chat_turn(sender.home.identity().id, args, AsyncMock())
    assert rejected.value.code == 'refused'
    dispatch.assert_not_called()
    if mismatch in ('binding', 'visibility'):
        binding.assert_awaited_once_with(session.id, session.user_id, session.agent_id)
    if mismatch == 'visibility':
        visible.assert_awaited_once_with(session.user_id, agent_id=session.agent_id)


async def test_receiver_rechecks_history_after_peer_reservation(receiver, monkeypatch):
    from cognitrix.devices import service as services

    sender, destination, snapshot, args, _, _ = receiver
    stored = Session(id=snapshot.id, user_id=snapshot.user_id, agent_id=snapshot.agent_id, chat=snapshot.chat)
    monkeypatch.setattr(services, '_service', destination)

    async def load(session_id):
        assert session_id == snapshot.id
        return stored.model_copy(deep=True)

    monkeypatch.setattr(Session, 'get', load)
    monkeypatch.setattr(Session, 'update_one', AsyncMock())
    model_turn = AsyncMock()
    monkeypatch.setattr(Session, '_run_turn', model_turn)
    call = destination.call
    changed = False

    async def grant(peer, op, payload, **options):
        nonlocal changed
        result = await call(peer, op, payload, **options)
        if op == 'turn_claim' and not payload.get('release'):
            # The executor has already loaded the session and verified the
            # agent; the last peer sees a completed turn just before voting.
            stored.chat.append({'role': 'assistant', 'content': 'another turn finished'})
            changed = True
        return result

    monkeypatch.setattr(destination, 'call', grant)
    args['attended'] = False
    terminal = await turns._chat_turn(sender.home.identity().id, args, AsyncMock())
    assert changed
    assert terminal['type'] == 'error' and 'chat changed' in terminal['content']
    model_turn.assert_not_awaited()
    assert not sender.turn_claims and not destination.turn_claims and not destination.local_turns


async def test_two_calls_to_one_destination_cannot_replace_a_running_task(receiver, monkeypatch):
    sender, _, session, args, _, visible = receiver
    both_read = asyncio.Barrier(2)
    agent = visible.return_value

    async def lookup(*_args, **_kwargs):
        await both_read.wait()
        return agent

    monkeypatch.setattr(access, 'find_visible_agent', lookup)
    # Keep the actual destination runner, registration and stream follower. No
    # model or tool is needed to count the tasks admitted to the turn body.
    started = []
    release = asyncio.Event()

    async def turn(user, agent, session, text, run, *_args, **_kwargs):
        started.append(text)
        await release.wait()
        run.finish({'type': 'turn_complete'})

    monkeypatch.setattr(agent_chats, '_turn', turn)
    args['attended'] = False
    tasks = [asyncio.create_task(turns._chat_turn(sender.home.identity().id, {**args, 'text': str(n)}, AsyncMock()))
             for n in (1, 2)]
    try:
        done, pending = await asyncio.wait(tasks, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        assert len(done) == len(pending) == 1
        with pytest.raises(calls.CallError) as busy:
            done.pop().result()
        assert busy.value.code == 'busy'
        await _until(lambda: len(started) == 1)
        assert runs.get_run(session.user_id, session.id).running
    finally:
        release.set()
        replies = await asyncio.gather(*tasks, return_exceptions=True)
    assert [r['type'] for r in replies if isinstance(r, dict)] == ['turn_complete']
    assert len(started) == 1


async def test_swarm_worker_session_skips_remote_turn_claim_and_cannot_pin(devices, monkeypatch):
    runner, peer = devices
    worker_session = chat(
        runner,
        id='swarm-worker-session',
        started_by={'via': 'swarm', 'swarm_id': 'swarm-1', 'worker': 'coder'},
    )
    call_mock = AsyncMock(side_effect=calls.CallError('timeout', 'peer timed out'))
    update_mock = AsyncMock()
    monkeypatch.setattr(runner, 'call', call_mock)
    monkeypatch.setattr(Session, 'get', AsyncMock(return_value=worker_session))
    monkeypatch.setattr(Session, 'update_one', update_mock)

    token = calls.serving_device.set(runner)
    try:
        assert not turns.can_run_on_device(worker_session)
        with pytest.raises(ValueError, match='personal, synced chat'):
            turns.validate_pick(worker_session, peer.home.identity().id)
        async with turns.hold(worker_session):
            assert worker_session.id not in runner.local_turns
    finally:
        calls.serving_device.reset(token)

    call_mock.assert_not_awaited()
    update_mock.assert_not_awaited()
    assert not runner.turn_claims and not peer.turn_claims


@pytest.mark.parametrize('code', ['timeout', 'interrupted', 'offline', 'unknown'])
async def test_hold_continues_locally_when_peer_turn_claim_is_unreachable(code, devices, monkeypatch):
    runner, _peer = devices
    session = chat(runner, id=f'unreachable-{code}')
    recorded: list[tuple[str, dict, float | None]] = []

    async def failing_call(target, op, args, _on_event=None, timeout=None):
        recorded.append((op, dict(args), timeout))
        if not args.get('release'):
            raise calls.CallError(code, f'peer {code}')
        return None

    monkeypatch.setattr(runner, 'call', failing_call)
    monkeypatch.setattr(Session, 'get', AsyncMock(return_value=None))
    monkeypatch.setattr(Session, 'update_one', AsyncMock())

    entered, release = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(enter(runner, session, entered, release))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert session.id in runner.local_turns
        assert session.id in runner.turn_claims
    finally:
        release.set()
        await task

    assert not runner.local_turns and not runner.turn_claims
    releases = [item for item in recorded if item[1].get('release')]
    if code in ('offline', 'unknown'):
        assert not releases
    else:
        assert len(releases) == 1 and releases[0][2] == 2


@pytest.mark.parametrize('code', ['timeout', 'interrupted', 'unknown'])
async def test_heartbeat_error_updates_release_bookkeeping(code, devices, monkeypatch):
    runner, _peer = devices
    session = chat(runner, id=f'heartbeat-{code}')
    monkeypatch.setattr(Session, 'get', AsyncMock(return_value=None))
    monkeypatch.setattr(Session, 'update_one', AsyncMock())
    monkeypatch.setattr(turns, 'BEAT_S', 0.02)

    recorded: list[tuple[str, dict, float | None]] = []
    beat_failed = asyncio.Event()
    acquires = 0

    async def flaky_call(target, op, args, _on_event=None, timeout=None):
        nonlocal acquires
        recorded.append((op, dict(args), timeout))
        if args.get('release'):
            return None
        acquires += 1
        if code == 'unknown':
            if acquires >= 2:
                beat_failed.set()
            raise calls.CallError('unknown', 'peer lacks turn_claim')
        if acquires >= 2:
            beat_failed.set()
            raise calls.CallError(code, f'peer {code} on beat')
        return None

    monkeypatch.setattr(runner, 'call', flaky_call)
    entered, release = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(enter(runner, session, entered, release))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await asyncio.wait_for(beat_failed.wait(), 5)
    finally:
        release.set()
        await task

    releases = [item for item in recorded if item[1].get('release')]
    if code == 'unknown':
        assert not releases
    else:
        assert len(releases) == 1 and releases[0][2] == 2


async def test_hold_still_raises_on_non_transient_claim_refusal(devices, monkeypatch):
    runner, _peer = devices
    session = chat(runner, id='refused-claim')
    monkeypatch.setattr(runner, 'call', AsyncMock(side_effect=calls.CallError('refused', 'Invalid turn reservation.')))
    monkeypatch.setattr(Session, 'get', AsyncMock(return_value=None))
    monkeypatch.setattr(Session, 'update_one', AsyncMock())

    with pytest.raises(calls.CallError) as refused:
        await enter(runner, session, asyncio.Event(), asyncio.Event())
    assert refused.value.code == 'refused'
    assert not runner.local_turns and not runner.turn_claims


async def test_hold_timeout_reconciles_with_conflicting_peer_on_heartbeat(devices, monkeypatch):
    low, high = sorted(devices, key=lambda svc: svc.home.identity().id)
    monkeypatch.setattr(Session, 'get', AsyncMock(return_value=None))
    monkeypatch.setattr(Session, 'update_one', AsyncMock())
    monkeypatch.setattr(turns, 'BEAT_S', 0.05)

    drop_claims = True
    for svc in (low, high):
        real_call = svc.call

        async def flaky_call(peer, op, args=None, *, _real=real_call, **kwargs):
            if op == 'turn_claim' and not (args or {}).get('release') and drop_claims:
                raise calls.CallError('timeout', 'peer timed out')
            return await _real(peer, op, args, **kwargs)

        monkeypatch.setattr(svc, 'call', flaky_call)

    low_entered, high_entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    low_task = asyncio.create_task(enter(low, chat(low), low_entered, release))
    high_task = None
    try:
        await asyncio.wait_for(low_entered.wait(), 5)
        high_task = asyncio.create_task(enter(high, chat(high), high_entered, release))
        await asyncio.wait_for(high_entered.wait(), 5)
        drop_claims = False
        await _until(high_task.done)
        assert high_task.cancelled()
        assert not low_task.done()
    finally:
        release.set()
        await asyncio.gather(low_task, *(t for t in (high_task,) if t is not None),
                             return_exceptions=True)
    assert all(not svc.turn_claims and not svc.local_turns for svc in (low, high))
