"""Call isolation, flow control, and ordering on the real device sync connection."""
from __future__ import annotations

import asyncio

import pytest
from test_device_sync import _pair, _until, template, two  # noqa: F401 - shared fixtures

from cognitrix.devices import calls, wire

pytestmark = pytest.mark.sqlite_only


@pytest.fixture
async def connected(two):  # noqa: F811 - imported pytest fixture
    _, _, sender, receiver = two
    await _pair(sender, receiver)
    await _until(lambda: _greeted(sender) and _greeted(receiver))
    return two


def _greeted(device) -> bool:
    """Each connection has had everything from before it opened."""
    exchanges = [device._exchanges.get(c) for c in device.channels.values()]  # noqa: SLF001
    return bool(exchanges) and all(x is not None and x.greeted.is_set() for x in exchanges)


async def test_sync_before_call_reads_the_latest_committed_state(connected, monkeypatch):
    local, remote, sender, receiver = connected
    agent_id = local.add_agent('Old name')
    await _until(lambda: remote.one('SELECT id FROM agents WHERE id=?', agent_id))
    local.run('UPDATE agents SET name=? WHERE id=?', 'New name', agent_id)

    async def read_name(peer, args, send):
        return remote.one('SELECT name FROM agents WHERE id=?', args['agent_id'])[0]

    monkeypatch.setitem(calls.OPS, 'read_name', read_name)
    assert await sender.call(receiver.home.identity().id, 'read_name',
                             {'agent_id': agent_id}, sync_first=True) == 'New name'


async def test_older_peer_can_sync_but_turns_are_rejected_immediately(connected, monkeypatch):
    local, remote, sender, receiver = connected
    target = receiver.home.identity().id
    old = sender.channels[target]
    monkeypatch.delitem(old.peer, 'caps')
    with pytest.raises(calls.CallError) as error:
        await sender.call(target, 'chat_turn', sync_first=True, timeout=None)
    assert error.value.code == 'unknown'
    assert not sender._calls
    agent_id = local.add_agent('Still syncing')
    await _until(lambda: remote.one('SELECT id FROM agents WHERE id=?', agent_id))


async def test_device_status_reports_call_support_only_for_live_peers(connected, monkeypatch):
    from types import SimpleNamespace

    from cognitrix.api.routes import devices

    _, _, sender, receiver = connected
    target = receiver.home.identity().id
    monkeypatch.setattr(devices, 'service', lambda: sender)
    ctx = SimpleNamespace(user=SimpleNamespace(id=sender.engine.owner))

    async def rows():
        view = await devices.get_devices(ctx)
        return {row['id']: row for row in view['devices']}

    current = await rows()
    assert 'supports_calls' not in current[sender.home.identity().id]
    assert current[target]['supports_calls'] is True
    monkeypatch.delitem(sender.channels[target].peer, 'caps')
    assert (await rows())[target]['supports_calls'] is False
    monkeypatch.setattr(sender, 'channels', {})
    offline = (await rows())[target]
    assert not offline['online']
    assert 'supports_calls' not in offline


async def test_receiver_requires_signed_call_capability(connected, monkeypatch):
    _, _, sender, receiver = connected
    channel = receiver.channels[sender.home.identity().id]
    assert wire.CALLS_CAPABILITY in channel.peer['caps']
    monkeypatch.delitem(channel.peer, 'caps')

    async def forbidden(*_):
        pytest.fail('A caller without the capability reached its handler')

    monkeypatch.setitem(calls.OPS, 'forbidden', forbidden)
    with pytest.raises(calls.CallError) as error:
        await sender.call(receiver.home.identity().id, 'forbidden')
    assert error.value.code == 'unknown'


async def test_timeout_cancels_the_request_at_the_peer(connected, monkeypatch):
    _, _, sender, receiver = connected
    stopped = asyncio.Event()

    async def slow(peer, args, send):
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    monkeypatch.setitem(calls.OPS, 'slow', slow)
    with pytest.raises(calls.CallError) as error:
        await sender.call(receiver.home.identity().id, 'slow', timeout=0.25)
    assert error.value.code == 'timeout'
    await asyncio.wait_for(stopped.wait(), 5)


async def test_slow_consumer_limits_one_stream_while_other_calls_complete(connected, monkeypatch):
    _, _, sender, receiver = connected
    target = receiver.home.identity().id
    sent, received = [], []
    blocked, resume = asyncio.Event(), asyncio.Event()

    async def stream(peer, args, send):
        for n in range(calls.EVENT_WINDOW * 3):
            await send({'n': n})
            sent.append(n)

    async def consume(event):
        blocked.set()
        await resume.wait()
        received.append(event['n'])

    async def echo(peer, args, send):
        return 'ok'

    monkeypatch.setitem(calls.OPS, 'stream', stream)
    monkeypatch.setitem(calls.OPS, 'echo', echo)
    streaming = asyncio.create_task(sender.call(target, 'stream', on_event=consume))
    try:
        await asyncio.wait_for(blocked.wait(), 5)
        assert await sender.call(target, 'echo', timeout=5) == 'ok'
        assert len(sent) == calls.EVENT_WINDOW
    finally:
        resume.set()
        await asyncio.wait_for(streaming, 5)
    assert received == list(range(calls.EVENT_WINDOW * 3))


async def test_removing_a_connected_peer_cancels_inbound_and_outbound_calls(connected, monkeypatch):
    _, _, sender, receiver = connected
    stopped = set()

    async def wait(peer, args, send):
        try:
            await asyncio.Future()
        finally:
            stopped.add(args['direction'])

    monkeypatch.setitem(calls.OPS, 'wait', wait)
    peer = receiver.home.identity().id
    outbound = asyncio.create_task(sender.call(peer, 'wait', {'direction': 'out'}, timeout=None))
    inbound = asyncio.create_task(receiver.call(sender.home.identity().id, 'wait', {'direction': 'in'}, timeout=None))
    await _until(lambda: sender._serving and receiver._serving)
    await sender.remove(sender.engine.owner, peer)
    for task in (outbound, inbound):
        with pytest.raises(calls.CallError) as error:
            await asyncio.wait_for(task, 5)
        assert error.value.code == 'interrupted'
    await _until(lambda: stopped == {'in', 'out'})
    assert not sender._calls and not receiver._calls


async def test_replacing_a_channel_only_interrupts_its_own_calls(connected, monkeypatch):
    _, _, sender, receiver = connected
    target = receiver.home.identity().id
    old_channel = sender.channels[target]
    arrived = asyncio.Event()

    async def wait(peer, args, send):
        arrived.set()
        await asyncio.Future()

    monkeypatch.setitem(calls.OPS, 'wait', wait)
    old_call = asyncio.create_task(sender.call(target, 'wait', timeout=None))
    await asyncio.wait_for(arrived.wait(), 5)

    # Simulate the second successful handshake winning the dial tie-break.
    class Replacement:
        supports_calls = True

        def __init__(self):
            self.sent = asyncio.Event()
            self.call_id = None

        async def send(self, msg):
            self.call_id = msg['id']
            self.sent.set()

    replacement = Replacement()
    with monkeypatch.context() as patch:
        patch.setitem(sender.channels, target, replacement)
        new_call = asyncio.create_task(sender.call(target, 'new-op', timeout=None))
        await asyncio.wait_for(replacement.sent.wait(), 5)
        reply = {'t': 'reply', 'id': replacement.call_id, 'ok': True, 'r': 'ok'}
        await sender._handle(target, old_channel, {**reply, 'r': 'stale'})
        sender._drop_calls(old_channel)
        with pytest.raises(calls.CallError) as interrupted:
            await asyncio.wait_for(old_call, 5)
        assert interrupted.value.code == 'interrupted'
        await sender._handle(target, replacement, reply)
        assert await asyncio.wait_for(new_call, 5) == 'ok'


async def test_disconnect_interrupts_a_consumer_waiting_inside_an_event(connected, monkeypatch):
    _, _, sender, receiver = connected
    target = receiver.home.identity().id
    consuming = asyncio.Event()

    async def stream(peer, args, send):
        await send({'n': 1})
        await asyncio.Future()

    async def slow_consumer(event):
        consuming.set()
        await asyncio.Future()

    monkeypatch.setitem(calls.OPS, 'stream', stream)
    task = asyncio.create_task(sender.call(target, 'stream', on_event=slow_consumer, timeout=None))
    await asyncio.wait_for(consuming.wait(), 5)
    await sender.channels[target].close()
    with pytest.raises(calls.CallError, match='may already have run') as error:
        await asyncio.wait_for(task, 5)
    assert error.value.code == 'interrupted'
    assert not sender._calls
