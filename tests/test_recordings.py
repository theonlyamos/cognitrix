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


async def test_store_pieces_finish_and_owner_only_reading(db, monkeypatch):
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
    # The browser recorder sends its last piece after the turn ends: closed only
    # once quiet, counted from the turn's end, even for one started long ago.
    waited = []
    monkeypatch.setattr(recordings, '_spawn', lambda coro: waited.append(coro))
    long_ago = (datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=10)).strftime('%Y-%m-%d %H:%M:%S')
    await recordings.Recording.update_one({'id': other_rec.id}, {'started_at': long_ago})
    assert await recordings.finish_open(chat_id=chat.id) == 1  # the stuck desktop one
    assert len(waited) == 1 and (await recordings.owned('u1', other_rec.id)).status == 'recording'
    monkeypatch.setattr(recordings, 'BROWSER_FLUSH', timedelta(seconds=0.05))
    real_sleep = recordings.asyncio.sleep
    monkeypatch.setattr(recordings.asyncio, 'sleep', lambda s: real_sleep(1.1))
    await waited[0]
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

    assert await recordings.finish_abandoned() == 2
    stuck = await recordings.owned('u1', stuck.id)
    assert stuck.status == 'ready' and stuck.duration_s == recordings.MAX_SECONDS  # not start-until-now
    assert (await recordings.owned('u1', rows['fresh'].id)).status == 'recording'
    # A browser one whose close was lost (say the server restarted) ends too.
    assert (await recordings.owned('u1', rows['browser'].id)).status == 'failed'
    assert await recordings.finish_abandoned() == 0


async def test_browser_recording_keeps_its_last_piece_after_the_run_ends(db, monkeypatch):
    # The extension waits after the run lets go of its tabs, then sends its last
    # piece and finishes the recording itself: the run's end must not refuse it.
    chat = await _chat()
    rec = await recordings.start('u1', source='browser', chat_id=chat.id)
    spawned = []
    monkeypatch.setattr(recordings, '_spawn', spawned.append)
    assert await recordings.finish_open(chat_id=chat.id) == 0
    rec = await recordings.append(rec, 0, WEBM)  # the last piece arrives after the turn ended
    await recordings.finish(rec, 1.0)
    assert (await recordings.owned('u1', rec.id)).status == 'ready'
    monkeypatch.setattr(recordings, 'BROWSER_FLUSH', timedelta(seconds=0.05))
    real_sleep = recordings.asyncio.sleep
    monkeypatch.setattr(recordings.asyncio, 'sleep', lambda s: real_sleep(1.1))
    await spawned[0]  # the later close finds it finished and leaves it
    assert (await recordings.owned('u1', rec.id)).status == 'ready'

    # A recorder that went away without finishing: closed once quiet, keeping what came.
    gone = await recordings.start('u1', source='browser', chat_id=chat.id)
    gone = await recordings.append(gone, 0, WEBM)
    spawned.clear()
    assert await recordings.finish_open(chat_id=chat.id) == 0
    await spawned[0]
    assert (await recordings.owned('u1', gone.id)).status == 'ready'


async def test_pieces_never_change_a_finished_recording(db):
    chat = await _chat()
    rec = await recordings.start('u1', source='browser', chat_id=chat.id)
    loaded = await recordings.owned('u1', rec.id)  # the chunk route's copy, read before the body
    await recordings.finish(await recordings.owned('u1', rec.id))  # finished meanwhile
    with pytest.raises(recordings.Refused) as refused:
        await recordings.append(loaded, 0, WEBM)
    assert refused.value.status == 409
    row = await recordings.owned('u1', rec.id)
    assert row.status == 'failed' and row.size == 0 and row.chunks == 0
    assert not (recordings.file_of(row) or recordings._root() / 'x').exists()


async def test_a_short_upload_is_marked_incomplete(db):
    chat = await _chat()
    rec = await recordings.start('u1', source='desktop', chat_id=chat.id)
    rec = await recordings.append(rec, 0, WEBM)
    rec = await recordings.finish(rec, 4.0, complete=False)
    assert rec.status == 'ready' and rec.incomplete and recordings.view(rec)['incomplete'] is True


async def test_ended_runs_and_deleted_tasks_take_no_new_recording(db, monkeypatch):
    from cognitrix.tasks.base import Task
    from cognitrix.tasks.run import TaskRun

    run = SimpleNamespace(task_id='t1', requested_by='u1', status='running')
    task = SimpleNamespace(owner_id='u1', deleted_at=None)

    async def get_run(run_id):
        return run if run_id == 'r1' else None

    async def get_task(task_id):
        return task
    monkeypatch.setattr(TaskRun, 'get', get_run)
    monkeypatch.setattr(Task, 'get', get_task)
    assert await recordings.should_record('u1', run_id='r1')
    run.status = 'completed'
    with pytest.raises(recordings.Refused) as refused:
        await recordings.start('u1', source='browser', run_id='r1')
    assert refused.value.status == 404
    run.status, task.deleted_at = 'running', '2026-12-14 10:00:00'
    assert not await recordings.should_record('u1', run_id='r1')


async def test_turning_recording_off_stops_the_screen_video_and_tells_the_browser(db, monkeypatch):
    from cognitrix.api.routes import recordings as rec_routes
    from cognitrix.api.routes import sessions as routes
    from cognitrix.computer import run_video
    from cognitrix.sessions.base import Session

    chat = await _chat()
    rec = await recordings.start('u1', source='browser', chat_id=chat.id)
    ended, spawned = [], []
    monkeypatch.setattr(run_video, 'end_chat', lambda chat_id, why='': ended.append(str(chat_id)))
    monkeypatch.setattr(recordings, '_spawn', lambda coro: spawned.append(coro) or coro.close())
    monkeypatch.setattr(routes, '_chat_is_running', lambda ctx, sid: True)  # mid-turn is fine for record alone

    async def load(session_id, ctx, **_):
        return None, await Session.get(session_id)
    monkeypatch.setattr(routes, '_load_authorized_session', load)
    out = await routes.update_session(chat.id, routes.SessionUpdate(record=False), _ctx('u1'))
    assert out['record'] is False and ended == [chat.id]
    assert (await Session.get(chat.id)).record is False
    # The extension is told to stop (with each piece and when it asks); what it
    # already took is still accepted until it finishes.
    assert (await rec_routes.state(rec.id, _ctx('u1')))['stop'] is True
    row = await recordings.append(await recordings.owned('u1', rec.id), 0, WEBM)
    assert row.size == len(WEBM) and spawned


async def test_a_running_turn_keeps_a_record_choice_made_meanwhile(db):
    from cognitrix.sessions.base import Session

    chat = await _chat(record=True)
    turn = await Session.get(chat.id)  # the copy a running turn holds
    await Session.update_one({'id': chat.id}, {'record': False})  # the person turns it off
    turn.title = 'renamed by the turn'
    await turn.save()
    stored = await Session.get(chat.id)
    assert stored.record is False and stored.title == 'renamed by the turn'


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


async def test_record_screen_off_stops_the_running_screen_video(db, monkeypatch):
    from cognitrix.computer import run_video
    from cognitrix.sessions.base import Session, live_session
    from cognitrix.tools.recording import record_screen
    from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context

    chat = await _chat()
    turn = await Session.get(chat.id)
    ended = []
    monkeypatch.setattr(run_video, 'end_chat', lambda chat_id, why='': ended.append(str(chat_id)))
    token, live = set_execution_context(ToolExecutionContext(user_id='u1')), live_session.set(turn)
    try:
        await record_screen.run(on=False)
    finally:
        live_session.reset(live)
        reset_execution_context(token)
    assert ended == [chat.id]
    assert turn.record is False and (await Session.get(chat.id)).record is False


async def test_agent_asks_to_record_and_allowing_covers_the_whole_screen(db, monkeypatch):
    from cognitrix.api.routes import sessions as routes
    from cognitrix.computer import run_video
    from cognitrix.safety.approval_gate import ALWAYS_ASK_CATEGORIES
    from cognitrix.safety.destructive_ops import DestructiveOpDetector, RiskLevel
    from cognitrix.sessions.base import Session, live_session
    from cognitrix.tools.recording import record_screen
    from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context

    asking = DestructiveOpDetector().analyze('record_screen', {'on': True, 'reason': 'so you can check it'})
    assert asking.risk_level == RiskLevel.MEDIUM and 'screen_record' in asking.categories
    assert set(asking.categories) & ALWAYS_ASK_CATEGORIES and 'so you can check it' in asking.details
    assert DestructiveOpDetector().analyze('record_screen', {'on': False}).risk_level == RiskLevel.LOW

    chat = await _chat(record=False)
    assert not await recordings.whole_screen_allowed('u1', chat.id)
    turn = await Session.get(chat.id)
    token, live = set_execution_context(ToolExecutionContext(user_id='u1')), live_session.set(turn)
    try:
        await record_screen.run(on=True, reason='long job')  # the person allowed the card
    finally:
        live_session.reset(live)
        reset_execution_context(token)
    assert await recordings.whole_screen_allowed('u1', chat.id)
    assert not await recordings.whole_screen_allowed('u2', chat.id)
    # The chat switch turning it off takes the whole-screen allowance away too.
    monkeypatch.setattr(run_video, 'end_chat', lambda chat_id, why='': None)
    monkeypatch.setattr(routes, '_chat_is_running', lambda ctx, sid: False)

    async def load(session_id, ctx, **_):
        return None, await Session.get(session_id)
    monkeypatch.setattr(routes, '_load_authorized_session', load)
    await routes.update_session(chat.id, routes.SessionUpdate(record=False), _ctx('u1'))
    assert not await recordings.whole_screen_allowed('u1', chat.id)
    assert (await Session.get(chat.id)).record_whole_screen is False


async def test_start_and_stop_reach_the_chat_page_live_tagged(db, monkeypatch):
    from cognitrix.sessions import runs as chat_runs

    sent, logged = [], []

    async def live_emit(event):
        sent.append(event)
    live = SimpleNamespace(running=True, live_emit=live_emit, record=logged.append)
    monkeypatch.setattr(chat_runs, 'get_run', lambda user, chat: live)
    chat = await _chat()
    rec = await recordings.start('u1', source='browser', chat_id=chat.id)
    assert sent == [{'type': 'recording', 'id': rec.id, 'state': 'started'}]  # the turn's emit tags the chat
    live.live_emit = None  # a turn without one: still logged with the chat's id for replay
    await recordings.finish(rec)
    assert logged == [{'type': 'recording', 'id': rec.id, 'state': 'stopped', 'session_id': chat.id}]


async def test_chat_lists_carry_the_record_switch(db):
    from cognitrix.sessions import index as chat_index
    from cognitrix.sessions.base import Session

    chat = await _chat(record=True)
    assert chat_index._fields(chat, 'u1')['record'] is True
    await Session.update_one({'id': chat.id}, {'record': False})
    row = chat_index.ChatIndex(**chat_index._fields(await Session.get(chat.id), 'u1'))
    assert row.record is False
