"""A peer reconnecting as this device leaves still receives the data it needs."""
import asyncio
import json
import time
import uuid

import pytest

from cognitrix.devices.service import BATCH
from cognitrix.devices.tables import DEVICES_TABLE
from tests.test_device_sync import Device, _pair, _session, _until, template, two  # noqa: F401 (fixtures)

pytestmark = pytest.mark.sqlite_only


async def _disconnect_after_sync(receiver, sender):
    receiver_id = receiver.home.identity().id
    sender_id = sender.home.identity().id
    await _until(lambda: receiver_id in sender.channels and
                 sender.peer_vectors.get(receiver_id, {}).get(sender_id, 0) >= sender.engine.vector()[sender_id])
    await sender.channels[receiver_id].close()
    await _until(lambda: receiver_id not in sender.channels and sender_id not in receiver.channels)


def _departed(service, device_id):
    return any(row['id'] == device_id and row['removed_at'] for row in service.engine.devices())


@pytest.mark.parametrize('interrupted', [False, True], ids=['first-leave', 'previously-journaled'])
async def test_reconnecting_during_leave_delivers_all_relayed_edits(two, tmp_path, template, interrupted):  # noqa: F811
    a, b, sa, sb = two
    await _pair(sa, sb)
    await _disconnect_after_sync(sa, sb)

    # A must receive C's entries via B. C sorts after both peers, so B's
    # departure would close the socket before C's second batch could arrive.
    third = Device(tmp_path, template, 'zzzz-third-device', 'user-c')
    total = BATCH + 25
    for i in range(total):
        third.add_agent(f'Relayed {i}')
    sb.engine.apply(third.engine.capture())
    count = "SELECT COUNT(*) FROM agents WHERE name LIKE 'Relayed %'"
    assert b.one(count)[0] == total
    assert a.one(count)[0] == 0

    sender_id = sb.home.identity().id
    if interrupted:
        # The previous process journaled its departure but never sent it.
        sb.engine.put_device(sender_id, removed_at='2026-01-01 00:00:00', removed_by=sender_id)
        sb.engine.capture_row(DEVICES_TABLE, sender_id)
    leave = asyncio.create_task(sb.leave('user-b'))
    await _until(lambda: sb._leaving and _departed(sb, sender_id))
    await sb.dial_all(force=True)
    assert await asyncio.wait_for(leave, 15) == []
    assert _departed(sa, sender_id)
    assert a.one(count)[0] == total


async def test_leave_finishes_the_chat_repair_requested_on_reconnect(two, monkeypatch):  # noqa: F811
    a, b, sa, sb = two
    await _pair(sa, sb)
    chat_id = str(uuid.uuid4())
    _session(b, chat_id, [{'c': 1}])
    await _until(lambda: a.one('SELECT chat FROM sessions WHERE id=?', chat_id))
    await _disconnect_after_sync(sa, sb)

    # A rewrote a chat while B appended to its original version. A got the
    # append but still needs B's full chat to merge it with the rewrite.
    a.run('UPDATE sessions SET chat=? WHERE id=?', json.dumps([{'c': 'rewritten'}]), chat_id)
    rewrite = sa.engine.capture()
    await _until(lambda: int(time.time() * 1000) > int(rewrite[0]['h'][:13]))
    b.run('UPDATE sessions SET chat=? WHERE id=?', json.dumps([{'c': 1}, {'c': 2}]), chat_id)
    _, needs = sa.engine.apply(sb.engine.capture())
    assert needs == [('sessions', chat_id, 'chat')]

    greeting = asyncio.Event()
    resume = asyncio.Event()
    handle = sb._handle

    async def pause_greeting(peer, channel, msg):
        if msg.get('t') == 'have' and not greeting.is_set():
            assert ['sessions', chat_id, 'chat'] in msg['needs']
            greeting.set()
            await resume.wait()
        await handle(peer, channel, msg)

    monkeypatch.setattr(sb, '_handle', pause_greeting)
    await sb.dial_all(force=True)
    await asyncio.wait_for(greeting.wait(), 5)
    sender_id = sb.home.identity().id
    leave = asyncio.create_task(sb.leave('user-b'))
    try:
        await _until(lambda: _departed(sb, sender_id))
    finally:
        resume.set()
    assert await asyncio.wait_for(leave, 15) == []
    assert _departed(sa, sender_id)
    assert {'c': 2} in json.loads(a.one('SELECT chat FROM sessions WHERE id=?', chat_id)['chat'])
    assert sa.engine.needs() == []
