import asyncio
from types import SimpleNamespace

import pytest
from test_device_sync import Device, template  # noqa: F401 (template is a fixture)

from cognitrix.devices import service
from cognitrix.devices.identity import Home


class Channel:
    def __init__(self, peer, receiver=None):
        self.peer = {'device': peer, 'pub': 'test-key'}
        self.receiver = receiver
        self.writable = asyncio.Event()
        self.writable.set()
        self.writing = asyncio.Event()
        self.hello = asyncio.Event()
        self.closed = asyncio.Event()
        self.batches = []

    async def send(self, message):
        if message['t'] == 'have':
            self.hello.set()
        if message['t'] == 'entries':
            self.writing.set()
            await self.writable.wait()
            assert not self.closed.is_set()
            items = message['items']
            self.batches.append(items)
            if self.receiver:
                self.receiver.engine.apply(items)

    async def recv(self):
        await self.closed.wait()
        return None

    async def close(self):
        self.closed.set()


@pytest.mark.sqlite_only
async def test_slow_receiver_coalesces_work_and_recovers_late_forwarded_entries(tmp_path, template, monkeypatch):  # noqa: F811
    monkeypatch.setattr(service, 'BATCH', 2)
    hub = Device(tmp_path, template, 'hub', 'u1')
    origin = Device(tmp_path, template, 'origin', 'u2')
    receiver = Device(tmp_path, template, 'receiver', 'u3')
    sync = service.DeviceSync(str(hub.path), home=Home(tmp_path / 'home'))
    sync.engine = hub.engine
    channel = Channel('receiver', receiver)
    sync.channels['receiver'] = channel

    early = origin.add_agent('early')
    first = origin.engine.capture()
    later = origin.add_agent('later')
    second = origin.engine.capture()
    fresh, _ = hub.engine.apply(second)
    await sync._push(fresh)
    await sync._pushing[channel]
    assert receiver.one('SELECT id FROM agents WHERE id=?', later)
    assert receiver.engine.vector().get('origin', 0) == 0
    sync.peer_vectors['receiver'] = receiver.engine.vector()

    channel.writing.clear()
    channel.writable.clear()
    local = hub.add_agent('local')
    await sync._push(hub.engine.capture())
    await asyncio.wait_for(channel.writing.wait(), 2)
    sender = sync._pushing[channel]
    fresh, _ = hub.engine.apply(first)
    await sync._push(fresh)
    more = []
    for i in range(6):
        more.append(hub.add_agent(f'additional {i}'))
        await sync._push(hub.engine.capture())
    assert sync._pushing == {channel: sender}
    assert sync._pending_push == {channel: None}
    channel.writable.set()
    await asyncio.wait_for(sender, 3)
    assert max(len(batch) for batch in channel.batches) <= 2
    assert not sync._pushing and not sync._pending_push
    for agent_id in [early, later, local, *more]:
        assert receiver.one('SELECT id FROM agents WHERE id=?', agent_id)


async def test_replacement_and_stop_join_senders_and_keep_batch_order(tmp_path, monkeypatch):
    sync = service.DeviceSync(':memory:', home=Home(tmp_path / 'home'))
    # Of two connections to one peer, the one the lower device id opened stays.
    # Device ids are random base32, so derive one that always sorts after the
    # local id: then this side's dial (initiator=True) replaces the old one.
    peer = sync.home.identity().id + '-peer'
    old = Channel(peer)
    new = Channel(peer)
    sync.engine = SimpleNamespace(devices=lambda: [{'id': peer, 'public_key': 'test-key'}],
                                  vector=lambda: {}, needs=lambda: [])
    monkeypatch.setattr(sync, '_current', lambda *_: True)
    sync.channels[peer] = old
    old.writable.clear()
    await sync._push([{'o': 'local', 's': 1}])
    old_sender = sync._pushing[old]
    await asyncio.wait_for(old.writing.wait(), 2)
    await sync._push([{'o': 'local', 's': 2}])

    session = asyncio.create_task(sync._session(new, True, 'group', 0))
    try:
        await asyncio.wait_for(new.hello.wait(), 2)
        assert old_sender.cancelled() and old.closed.is_set() and not old.batches
        assert sync.channels == {peer: new}
        new.writable.clear()
        for seq in (3, 4, 5):
            await sync._push([{'o': 'local', 's': seq}])
            await asyncio.wait_for(new.writing.wait(), 2)
        new.writable.set()
        await asyncio.wait_for(sync._pushing[new], 2)
        assert [i['s'] for batch in new.batches for i in batch] == [3, 4, 5]

        new.writing.clear()
        new.writable.clear()
        await sync._push([{'o': 'local', 's': 6}])
        stopped = sync._pushing[new]
        await asyncio.wait_for(new.writing.wait(), 2)
        await sync._push([{'o': 'local', 's': 7}])
        await sync.stop()
        assert stopped.cancelled()
        assert not sync._pushing and not sync._pending_push
        assert [i['s'] for batch in new.batches for i in batch] == [3, 4, 5]
    finally:
        new.closed.set()
        await asyncio.wait_for(session, 2)


async def test_handshake_cannot_register_after_shutdown_collected_channels(tmp_path, monkeypatch):
    sync = service.DeviceSync(':memory:', home=Home(tmp_path / 'home'))
    sync.home.save_group({'id': 'group'})
    peer = 'peer'
    sync.engine = SimpleNamespace(devices=lambda: [{'id': peer, 'public_key': 'test-key'}],
                                  vector=lambda: {}, needs=lambda: [])
    closing_listener = asyncio.Event()
    finish = asyncio.Event()

    async def close_listener():
        closing_listener.set()
        await finish.wait()

    monkeypatch.setattr(sync, '_stop_listener', close_listener)
    stopping = asyncio.create_task(sync.stop())
    channel = Channel(peer)
    try:
        await asyncio.wait_for(closing_listener.wait(), 2)
        await asyncio.wait_for(sync._session(channel, False, 'group', sync.generation), 2)
        assert channel.closed.is_set() and not channel.hello.is_set()
        assert not sync.channels and not sync._pushing
    finally:
        finish.set()
        await asyncio.wait_for(stopping, 2)
