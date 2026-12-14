"""Computer recordings (cognitrix/recordings): stored per person, pieces in
order under a size cap, chats only when ``record`` is on, owner-only reading,
and deleted after two weeks or with their chat."""
from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from cognitrix import recordings

WEBM = b'\x1a\x45\xdf\xa3' + b'\x00' * 60


@pytest.fixture
async def db(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema, settings

    monkeypatch.setattr(settings, 'workdir', str(tmp_path / 'work'))
    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'rec.db'))
    await _ensure_schema()
    yield


def _ctx(user_id):
    from cognitrix.common.security import AuthContext
    return AuthContext(user=SimpleNamespace(id=user_id, name='x', email=f'{user_id}@example.com'), sid='s')


async def _chat(user_id='u1', record=True):
    from cognitrix.sessions.base import Session
    session = Session(user_id=user_id, agent_id='a1', record=record)
    await session.save()
    return session


async def test_store_pieces_finish_and_owner_only_reading(db):
    from cognitrix.api.routes import recordings as routes

    off = await _chat(record=False)
    answer = await routes.start(routes.StartBody(chat_id=off.id, source='browser'), _ctx('u1'))
    assert answer.status_code == 409 and b'reason' in answer.body
    assert not await recordings.should_record('u1', chat_id=off.id)

    chat = await _chat()
    assert await recordings.should_record('u1', chat_id=chat.id)
    assert not await recordings.should_record('u2', chat_id=chat.id)
    with pytest.raises(recordings.Refused) as other:
        await recordings.start('u2', source='browser', chat_id=chat.id)
    assert other.value.status == 404

    started = await routes.start(routes.StartBody(chat_id=chat.id, source='browser'), _ctx('u1'))
    rec_id = started['id']
    assert started['upload_url'] == f'/recordings/{rec_id}/chunk' and started['max_seconds'] > 0

    rec = await recordings.owned('u1', rec_id)
    with pytest.raises(recordings.Refused):
        await recordings.append(rec, 0, b'not a video')
    rec = await recordings.append(rec, 0, WEBM)
    rec = await recordings.append(rec, 0, WEBM)        # a resend is not written twice
    with pytest.raises(recordings.Refused) as gap:
        await recordings.append(rec, 5, b'x')
    assert gap.value.status == 409
    rec = await recordings.append(rec, 1, b'more')
    path = recordings.file_of(rec)
    assert path.read_bytes() == WEBM + b'more' and path.parent.parent.name == 'recordings'

    full = recordings.MAX_BYTES
    recordings.MAX_BYTES = rec.size + 1
    try:
        with pytest.raises(recordings.Refused) as cap:
            await recordings.append(rec, 2, b'too much')
        assert cap.value.status == 413
    finally:
        recordings.MAX_BYTES = full

    done = await routes.finish(rec_id, routes.FinishBody(duration_s=3.5), _ctx('u1'))
    assert done == {'id': rec_id, 'status': 'ready'}
    listed = await routes.listing(chat_id=chat.id, ctx=_ctx('u1'))
    item = listed['recordings'][0]
    assert item['status'] == 'ready' and item['duration_s'] == 3.5 and item['mime'] == 'video/webm'
    assert item['started_at'].endswith('Z') and item['size'] == len(WEBM) + 4
    assert (await routes.listing(chat_id=chat.id, ctx=_ctx('u2')))['recordings'] == []

    assert (await routes.video(rec_id, _ctx('u1'))).path == path
    for call in (routes.video(rec_id, _ctx('u2')), routes.finish(rec_id, None, _ctx('u2'))):
        with pytest.raises(HTTPException) as denied:
            await call
        assert denied.value.status_code == 404

    # A recording left open ends when its turn does; deleting the chat deletes it.
    other_rec = await recordings.start('u1', source='browser', chat_id=chat.id)
    desktop = await recordings.start('u1', source='desktop', chat_id=chat.id)  # finishes itself after upload
    # A desktop recorder that outlived the ffmpeg cap plus upload time is gone.
    stuck = await recordings.start('u1', source='desktop', chat_id=chat.id)
    stuck = await recordings.append(stuck, 0, WEBM)
    started = (datetime.now(UTC).replace(tzinfo=None)
               - recordings.DESKTOP_STALE_AFTER - timedelta(minutes=1)).strftime('%Y-%m-%d %H:%M:%S')
    await recordings.Recording.update_one({'id': stuck.id}, {'started_at': started})
    assert await recordings.finish_open(chat_id=chat.id) == 2
    assert (await recordings.owned('u1', other_rec.id)).status == 'failed'   # no video came
    assert (await recordings.owned('u1', desktop.id)).status == 'recording'  # still fresh
    stuck = await recordings.owned('u1', stuck.id)
    assert stuck.status == 'ready' and stuck.duration_s == recordings.MAX_SECONDS  # kept the upload, capped
    assert await recordings.remove_for(chat_id=chat.id) == 4
    assert not path.exists() and await recordings.owned('u1', rec_id) is None


async def test_sweep_finishes_abandoned_desktop_recordings_of_runs(db):
    # A run calls finish_open once, as it ends, while its desktop recording is
    # still fresh; the maintenance sweep closes it once its recorder is gone.
    old = (datetime.now(UTC).replace(tzinfo=None)
           - recordings.DESKTOP_STALE_AFTER - timedelta(hours=2)).strftime('%Y-%m-%d %H:%M:%S')
    rows = {name: recordings.Recording(user_id='u1', source=source, run_id='run-1', started_at=started)
            for name, source, started in (('stuck', 'desktop', old), ('fresh', 'desktop', recordings._now()),
                                          ('browser', 'browser', old))}
    for rec in rows.values():
        await rec.save()
    stuck = await recordings.append(rows['stuck'], 0, WEBM)

    assert await recordings.finish_abandoned() == 1
    stuck = await recordings.owned('u1', stuck.id)
    assert stuck.status == 'ready' and stuck.duration_s == recordings.MAX_SECONDS  # not start-until-now
    assert (await recordings.owned('u1', rows['fresh'].id)).status == 'recording'
    assert (await recordings.owned('u1', rows['browser'].id)).status == 'recording'  # finish_open's job
    assert await recordings.finish_abandoned() == 0


async def test_prune_deletes_recordings_older_than_two_weeks(db):
    chat = await _chat()
    old = await recordings.start('u1', source='browser', chat_id=chat.id)
    old = await recordings.append(old, 0, WEBM)
    new = await recordings.start('u1', source='browser', chat_id=chat.id)
    new = await recordings.append(new, 0, WEBM)
    await recordings.Recording.update_one({'id': old.id}, {'started_at': '2020-01-01 00:00:00'})
    stray = recordings.file_of(new).parent / 'left-behind.webm'
    stray.write_bytes(WEBM)
    weeks_ago = time.time() - 15 * 86400
    os.utime(stray, (weeks_ago, weeks_ago))

    assert await recordings.prune() == 1
    assert await recordings.owned('u1', old.id) is None and not recordings.file_of(old).exists()
    assert await recordings.owned('u1', new.id) is not None and recordings.file_of(new).exists()
    assert not stray.exists()

    assert await recordings.remove_all('u1') == 1
    assert not recordings.file_of(new).parent.exists()
