"""Append-only SessionMessage storage and paginated transcript API tests."""
from __future__ import annotations

import json
import sqlite3
import uuid

import pytest
from fastapi import HTTPException

from tests.test_session_ownership_routes import _ctx, _initialize_routes_db, _json_body, _owned_session


def _msg(role: str, text: str, **extra) -> dict:
    return {'role': role, 'type': 'text', 'content': text, **extra}


def _pairs(n: int) -> list[dict]:
    out = []
    for i in range(n):
        out.append(_msg('user', f'Question {i}'))
        out.append(_msg('assistant', f'Answer {i}'))
    return out


async def test_append_only_inserts_leave_prefix_rows_untouched(tmp_path, monkeypatch):
    """Appending messages inserts only the new rows; existing rows are never
    deleted or rewritten and sessions.chat stays empty."""
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.messages import SessionMessage

    await _initialize_routes_db(tmp_path)
    session = Session(agent_id='agent-1', user_id='user-1', chat=_pairs(2))
    await session.save()

    initial_rows = await SessionMessage.find_many({'session_id': str(session.id)}, sort='seq')
    assert len(initial_rows) == 4
    initial_ids = {r.seq: r.id for r in initial_rows}

    # Inline sessions.chat column is empty when device sync is off.
    meta = await Session.get_metadata(str(session.id))
    assert meta is not None
    assert meta.chat == []

    # Track insert_many and delete_many calls on SessionMessage during append.
    inserted_seqs: list[list[int]] = []
    deletes: list[dict] = []
    orig_insert_many = SessionMessage.insert_many
    orig_delete_many = SessionMessage.delete_many

    async def tracked_insert_many(cls, data):
        inserted_seqs.append([int(item.seq if hasattr(item, 'seq') else item['seq']) for item in data])
        return await orig_insert_many(data)

    async def tracked_delete_many(cls, conditions, cascade=False):
        deletes.append(dict(conditions))
        return await orig_delete_many(conditions, cascade=cascade)

    monkeypatch.setattr(SessionMessage, 'insert_many', classmethod(tracked_insert_many))
    monkeypatch.setattr(SessionMessage, 'delete_many', classmethod(tracked_delete_many))

    session.update_history([_msg('user', 'Question 2'), _msg('assistant', 'Answer 2')])
    await session.save()

    assert inserted_seqs == [[4, 5]]
    assert deletes == []

    after_rows = await SessionMessage.find_many({'session_id': str(session.id)}, sort='seq')
    assert len(after_rows) == 6
    # Unchanged prefix rows kept their exact original row ids.
    for seq, orig_id in initial_ids.items():
        assert after_rows[seq].id == orig_id

    # Metadata-only save (rename/pin) writes zero SessionMessage rows.
    inserted_seqs.clear()
    session.title = 'Renamed chat'
    session.pinned = True
    await session.save()
    assert inserted_seqs == []
    assert deletes == []

    loaded = await Session.get(str(session.id))
    assert loaded is not None
    assert [m['content'] for m in loaded.chat] == [
        'Question 0', 'Answer 0', 'Question 1', 'Answer 1', 'Question 2', 'Answer 2',
    ]


async def test_rewind_edit_fold_clear_and_delete(tmp_path):
    """Destructive mutations cleanly truncate/replace affected rows and delete
    cleans up all SessionMessage rows."""
    from cognitrix.api.routes import sessions as routes
    from cognitrix.artifacts import Artifact, DocumentArtifact
    from cognitrix.sessions.base import Session, _history_fingerprint
    from cognitrix.sessions.messages import SessionMessage

    await _initialize_routes_db(tmp_path)
    await Artifact.create_table_async()
    await DocumentArtifact.create_table_async()
    session = await _owned_session('user-1', 'agent-1', chat=_pairs(4))
    sid = str(session.id)
    ctx = _ctx('user-1')

    orig_rows = await SessionMessage.find_many({'session_id': sid}, sort='seq')
    orig_ids = {r.seq: r.id for r in orig_rows}
    assert len(orig_rows) == 8

    # 1. Rewind drop (drop turn 3 -> keep seq 0..5).
    await routes.rewind_session(sid, routes.SessionRewind(turn=3, expected='Question 3'), ctx)
    rows = await SessionMessage.find_many({'session_id': sid}, sort='seq')
    assert [r.seq for r in rows] == [0, 1, 2, 3, 4, 5]
    # Untouched prefix rows kept their exact ids.
    assert {r.seq: r.id for r in rows} == {k: orig_ids[k] for k in range(6)}

    # 2. Rewind with edit (keep=True, new wording on turn 2 -> seq 0..3 untouched, seq 4 replaced).
    await routes.rewind_session(
        sid,
        routes.SessionRewind(turn=2, expected='Question 2', keep=True, text='Edited Question 2'),
        ctx,
    )
    rows = await SessionMessage.find_many({'session_id': sid}, sort='seq')
    assert [r.seq for r in rows] == [0, 1, 2, 3, 4]
    assert {r.seq: r.id for r in rows[:4]} == {k: orig_ids[k] for k in range(4)}
    assert rows[4].payload['content'] == 'Edited Question 2'
    assert rows[4].payload.get('resume') is True

    # 3. Compaction fold (replace first 4 entries with 1 summary entry).
    reloaded = await Session.get(sid)
    assert reloaded is not None
    fp = _history_fingerprint(reloaded.chat[:4])
    assert reloaded._fold_history(4, fp, 'Earlier discussion summary')
    await reloaded.save()
    rows = await SessionMessage.find_many({'session_id': sid}, sort='seq')
    assert [r.seq for r in rows] == [0, 1]
    assert rows[0].entry_type == 'summary'
    assert 'Earlier discussion summary' in rows[0].payload['content']
    assert rows[1].payload['content'] == 'Edited Question 2'

    # 4. Clear chat (DELETE /sessions/{id}/chat).
    await routes.delete_chat(sid, ctx)
    assert await SessionMessage.count({'session_id': sid}) == 0
    cleared = await Session.get(sid)
    assert cleared is not None and cleared.chat == []

    # 5. Re-add messages, then delete session via Session.delete and Session.delete_many.
    cleared.update_history(_pairs(2))
    await cleared.save()
    assert await SessionMessage.count({'session_id': sid}) == 4
    assert await Session.delete(sid) is True
    assert await SessionMessage.count({'session_id': sid}) == 0

    other = Session(agent_id='agent-1', user_id='user-delete-many', chat=_pairs(2))
    await other.save()
    assert await SessionMessage.count({'session_id': str(other.id)}) == 4
    await Session.delete_many({'user_id': 'user-delete-many'})
    assert await SessionMessage.count({'session_id': str(other.id)}) == 0


@pytest.mark.sqlite_only
async def test_legacy_session_fallback_and_lazy_backfill(tmp_path):
    """Legacy sessions whose messages live only in sessions.chat are read
    transparently and lazily backfilled into session_messages on first load
    or paginated read."""
    from cognitrix.api.routes import sessions as routes
    from cognitrix.session_ownership import claim_new
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.messages import SessionMessage, count_for_session

    await _initialize_routes_db(tmp_path)
    db_file = tmp_path / 'session-routes.db'
    legacy_msgs = _pairs(5)

    # Insert a legacy row directly into sessions.chat with zero rows in session_messages.
    legacy_id = str(uuid.uuid4())
    con = sqlite3.connect(str(db_file))
    try:
        con.execute(
            'INSERT INTO sessions (id, agent_id, user_id, chat, datetime) VALUES (?, ?, ?, ?, ?)',
            (legacy_id, 'agent-1', 'user-1', json.dumps(legacy_msgs), 'Wed Dec 16 2026 08:00:00'),
        )
        con.commit()
    finally:
        con.close()
    await claim_new(legacy_id, 'user-1', 'agent-1')

    assert await count_for_session(legacy_id) == 0

    # Paginated read slices accurately AND lazily backfills session_messages.
    ctx = _ctx('user-1')
    page1 = _json_body(await routes.get_chat(legacy_id, ctx, limit=4))
    assert page1['total'] == 10
    assert page1['start_index'] == 6
    assert page1['has_more'] is True
    assert page1['next_before'] == 6
    assert page1['prior_turns'] == 3
    assert [m['content'] for m in page1['messages']] == [
        'Question 3', 'Answer 3', 'Question 4', 'Answer 4',
    ]
    assert await SessionMessage.count({'session_id': legacy_id}) == 10

    # Full Session.get on a second legacy row also backfills cleanly, and saving clears legacy inline blob.
    legacy_id_2 = str(uuid.uuid4())
    con = sqlite3.connect(str(db_file))
    try:
        con.execute(
            'INSERT INTO sessions (id, agent_id, user_id, chat, datetime) VALUES (?, ?, ?, ?, ?)',
            (legacy_id_2, 'agent-1', 'user-1', json.dumps(legacy_msgs[:4]), 'Wed Dec 16 2026 08:00:00'),
        )
        con.commit()
    finally:
        con.close()

    loaded = await Session.get(legacy_id_2)
    assert loaded is not None
    assert [m['content'] for m in loaded.chat] == ['Question 0', 'Answer 0', 'Question 1', 'Answer 1']
    assert await SessionMessage.count({'session_id': legacy_id_2}) == 4

    loaded.update_history(_msg('user', 'Question 2'))
    await loaded.save()
    assert await SessionMessage.count({'session_id': legacy_id_2}) == 5
    meta = await Session.get_metadata(legacy_id_2)
    assert meta is not None and meta.chat == []


async def test_paginated_chat_api_and_unpaginated_compat(tmp_path, monkeypatch):
    """GET /sessions/{id}/chat supports paginated slicing (limit + before) without
    hydrating full history, while omitting limit returns the full list as before."""
    from cognitrix.api.routes import sessions as routes
    from cognitrix.sessions.base import Session

    await _initialize_routes_db(tmp_path)
    full_chat = _pairs(6)  # 12 entries: seq 0..11
    session = await _owned_session('user-1', 'agent-1', chat=full_chat)
    sid = str(session.id)
    ctx = _ctx('user-1')

    # Unpaginated call returns a plain JSON list (100% backwards compatible).
    unpaginated = _json_body(await routes.get_chat(sid, ctx))
    assert isinstance(unpaginated, list)
    assert unpaginated == full_chat

    # Paginated call must NOT call Session.get (must use metadata + indexed slice).
    async def boom_get(*_args, **_kwargs):
        raise AssertionError('paginated get_chat should not hydrate full Session')

    monkeypatch.setattr(Session, 'get', boom_get)

    # Walk backwards with limit=5 across 12 items: [7..11], [2..6], [0..1].
    p1 = _json_body(await routes.get_chat(sid, ctx, limit=5))
    assert p1['total'] == 12
    assert p1['start_index'] == 7
    assert p1['has_more'] is True
    assert p1['next_before'] == 7
    assert p1['prior_turns'] == 4  # seq 0, 2, 4, 6 are user turns
    assert p1['messages'] == full_chat[7:12]

    p2 = _json_body(await routes.get_chat(sid, ctx, limit=5, before=p1['next_before']))
    assert p2['total'] == 12
    assert p2['start_index'] == 2
    assert p2['has_more'] is True
    assert p2['next_before'] == 2
    assert p2['prior_turns'] == 1  # seq 0 is a user turn
    assert p2['messages'] == full_chat[2:7]

    p3 = _json_body(await routes.get_chat(sid, ctx, limit=5, before=p2['next_before']))
    assert p3['total'] == 12
    assert p3['start_index'] == 0
    assert p3['has_more'] is False
    assert p3['next_before'] is None
    assert p3['prior_turns'] == 0
    assert p3['messages'] == full_chat[0:2]

    # Exact multiple boundary: limit=6 on 12 items -> page 1 [6..11], page 2 [0..5] has_more=False.
    e1 = _json_body(await routes.get_chat(sid, ctx, limit=6))
    assert (e1['start_index'], e1['has_more'], e1['next_before']) == (6, True, 6)
    e2 = _json_body(await routes.get_chat(sid, ctx, limit=6, before=6))
    assert (e2['start_index'], e2['has_more'], e2['next_before']) == (0, False, None)
    assert e2['messages'] == full_chat[0:6]

    # Boundary & validation cases.
    zero = _json_body(await routes.get_chat(sid, ctx, limit=5, before=0))
    assert zero == {
        'messages': [],
        'total': 12,
        'has_more': False,
        'next_before': None,
        'start_index': 0,
        'prior_turns': 0,
        'history_version': p1['history_version'],
    }
    assert isinstance(p1['history_version'], str) and p1['history_version'] != 'empty'
    assert p1['history_version'] == p2['history_version'] == p3['history_version']

    with pytest.raises(HTTPException) as bad_limit:
        await routes.get_chat(sid, ctx, limit=0)
    assert bad_limit.value.status_code == 422

    with pytest.raises(HTTPException) as huge_limit:
        await routes.get_chat(sid, ctx, limit=501)
    assert huge_limit.value.status_code == 422

    with pytest.raises(HTTPException) as bad_before:
        await routes.get_chat(sid, ctx, limit=5, before=-1)
    assert bad_before.value.status_code == 422

    # Unauthorized principal still receives 404.
    with pytest.raises(HTTPException) as unauth:
        await routes.get_chat(sid, _ctx('user-2'), limit=5)
    assert unauth.value.status_code == 404


@pytest.mark.sqlite_only
async def test_device_sync_preserves_messages_saved_in_append_store(tmp_path):
    """Chats saved in SessionMessage before pairing sync losslessly to paired
    devices, and incoming synced updates keep SessionMessage aligned."""
    from odbms import DBMS

    from cognitrix.config import _ensure_schema
    from cognitrix.devices.engine import Engine
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.messages import SessionMessage

    db_a = tmp_path / 'device_a.db'
    db_b = tmp_path / 'device_b.db'

    # Device A creates a chat while device sync is OFF (messages live only in session_messages).
    await DBMS.initialize_async('sqlite', database=str(db_a))
    await _ensure_schema()
    session_a = Session(agent_id='agent-1', user_id='user-a', chat=_pairs(3))
    await session_a.save()
    sid = str(session_a.id)
    assert (await Session.get_metadata(sid)).chat == []
    assert await SessionMessage.count({'session_id': sid}) == 6

    # Device B starts with an empty schema.
    await DBMS.initialize_async('sqlite', database=str(db_b))
    await _ensure_schema()

    eng_a = Engine(str(db_a), 'dev-a', 'user-a')
    eng_b = Engine(str(db_b), 'dev-b', 'user-b')
    eng_a.setup()
    eng_b.setup()

    # Sync A -> B: B receives all 6 messages in both sessions.chat and session_messages.
    entries = eng_a.capture()
    eng_b.apply(entries)

    await DBMS.initialize_async('sqlite', database=str(db_b))
    loaded_b = await Session.get(sid)
    assert loaded_b is not None
    assert [m['content'] for m in loaded_b.chat] == [
        'Question 0', 'Answer 0', 'Question 1', 'Answer 1', 'Question 2', 'Answer 2',
    ]
    assert await SessionMessage.count({'session_id': sid}) == 6

    # Device B clears the chat while synced; A receives the clear and clears session_messages too.
    from cognitrix.devices import chat_merge

    chat_merge.set_active(True)
    try:
        loaded_b.chat = []
        await loaded_b.save()
    finally:
        chat_merge.set_active(False)

    clear_entries = eng_b.capture()
    eng_a.apply(clear_entries)

    await DBMS.initialize_async('sqlite', database=str(db_a))
    assert await SessionMessage.count({'session_id': sid}) == 0
    reloaded_a = await Session.get(sid)
    assert reloaded_a is not None and reloaded_a.chat == []


@pytest.mark.sqlite_only
async def test_celery_worker_non_sync_save_materializes_for_previously_synced_session(tmp_path):
    """Finding #3: A previously synced session updated by a Celery worker
    (chat_merge.active() == False -> sessions.chat = []) must materialize full
    messages from session_messages when captured by the sync engine, while an
    explicit clear truncates session_messages first and still syncs []."""
    from odbms import DBMS

    from cognitrix.config import _ensure_schema
    from cognitrix.devices import chat_merge
    from cognitrix.devices.engine import Engine
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.messages import SessionMessage

    db_a = tmp_path / 'worker_a.db'
    db_b = tmp_path / 'worker_b.db'

    await DBMS.initialize_async('sqlite', database=str(db_a))
    await _ensure_schema()
    await DBMS.initialize_async('sqlite', database=str(db_b))
    await _ensure_schema()

    eng_a = Engine(str(db_a), 'dev-a', 'user-a')
    eng_b = Engine(str(db_b), 'dev-b', 'user-b')
    eng_a.setup()
    eng_b.setup()

    # (a) Session created and previously synced between A and B.
    await DBMS.initialize_async('sqlite', database=str(db_a))
    chat_merge.set_active(True)
    try:
        session_a = Session(agent_id='agent-1', user_id='user-a', chat=_pairs(2))
        await session_a.save()
    finally:
        chat_merge.set_active(False)
    sid = str(session_a.id)

    initial_entries = eng_a.capture()
    eng_b.apply(initial_entries)
    await DBMS.initialize_async('sqlite', database=str(db_b))
    assert len((await Session.get(sid)).chat) == 4

    # (b) Non-sync worker save (chat_merge.active() == False) appends new messages
    # and clears inline sessions.chat to [].
    await DBMS.initialize_async('sqlite', database=str(db_a))
    chat_merge.set_active(False)
    worker_copy = await Session.get(sid)
    assert worker_copy is not None
    worker_copy.update_history([_msg('user', 'Worker Q'), _msg('assistant', 'Worker A')])
    await worker_copy.save()

    meta_a = await Session.get_metadata(sid)
    assert meta_a is not None and meta_a.chat == []
    assert await SessionMessage.count({'session_id': sid}) == 6

    # (c) Sync engine captures the dirty row and materializes all 6 messages (NOT []).
    worker_entries = eng_a.capture()
    assert any(e['t'] == 'sessions' and e['r'] == sid for e in worker_entries)
    eng_b.apply(worker_entries)

    await DBMS.initialize_async('sqlite', database=str(db_b))
    reloaded_b = await Session.get(sid)
    assert reloaded_b is not None
    assert [m['content'] for m in reloaded_b.chat] == [
        'Question 0', 'Answer 0', 'Question 1', 'Answer 1', 'Worker Q', 'Worker A',
    ]
    assert await SessionMessage.count({'session_id': sid}) == 6

    # (d) Explicit clear (both non-sync and synced) truncates session_messages BEFORE
    # updating sessions and still syncs [] cleanly to peers.
    await DBMS.initialize_async('sqlite', database=str(db_a))
    to_clear = await Session.get(sid)
    assert to_clear is not None
    to_clear.chat = []
    await to_clear.save()
    assert await SessionMessage.count({'session_id': sid}) == 0

    clear_entries = eng_a.capture()
    eng_b.apply(clear_entries)
    await DBMS.initialize_async('sqlite', database=str(db_b))
    cleared_b = await Session.get(sid)
    assert cleared_b is not None and cleared_b.chat == []
    assert await SessionMessage.count({'session_id': sid}) == 0


@pytest.mark.sqlite_only
async def test_stale_inline_chat_read_never_deletes_newer_session_messages(tmp_path):
    """Finding #4: Reading a session whose inline sessions.chat holds a stale
    legacy snapshot must NEVER delete or truncate newer rows in session_messages."""
    from cognitrix.api.routes import sessions as routes
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.messages import SessionMessage, backfill_messages_if_empty

    await _initialize_routes_db(tmp_path)
    db_file = tmp_path / 'session-routes.db'
    full_chat = _pairs(3)  # 6 newer messages in session_messages
    stale_snapshot = full_chat[:2]  # stale 2-message inline snapshot

    session = await _owned_session('user-1', 'agent-1', chat=full_chat)
    sid = str(session.id)
    assert await SessionMessage.count({'session_id': sid}) == 6

    # Simulate a stale inline sessions.chat blob coexisting with newer session_messages rows.
    con = sqlite3.connect(str(db_file))
    try:
        con.execute('UPDATE sessions SET chat=? WHERE id=?', (json.dumps(stale_snapshot), sid))
        con.commit()
    finally:
        con.close()

    # Direct backfill_messages_if_empty must be a no-op when rows already exist.
    assert await backfill_messages_if_empty(sid, stale_snapshot) is False
    assert await SessionMessage.count({'session_id': sid}) == 6

    # Session.get, Session.find_one, Session.find_many, and paginated GET must all
    # preserve the 6 newer rows and never truncate session_messages.
    for loaded in (
        await Session.get(sid),
        await Session.find_one({'id': sid}),
        (await Session.find_many({'id': sid}))[0],
    ):
        assert loaded is not None
        assert len(loaded.chat) == 6
        assert await SessionMessage.count({'session_id': sid}) == 6

    page = _json_body(await routes.get_chat(sid, _ctx('user-1'), limit=10))
    assert page['total'] == 6
    assert len(page['messages']) == 6
    assert await SessionMessage.count({'session_id': sid}) == 6


async def test_concurrent_appends_and_integrity_error_retry(tmp_path, monkeypatch):
    """Finding #5: Concurrent appends serialize per session and retry cleanly on
    IntegrityError instead of crashing Session.save()."""
    import asyncio

    from cognitrix.sessions.base import Session
    from cognitrix.sessions.messages import SessionMessage, sync_messages

    await _initialize_routes_db(tmp_path)
    session = Session(agent_id='agent-1', user_id='user-1', chat=_pairs(1))
    await session.save()
    sid = str(session.id)

    # Concurrent in-process sync_messages and Session.save() calls on the same session.
    s1 = await Session.get(sid)
    s2 = await Session.get(sid)
    assert s1 is not None and s2 is not None
    s1.update_history([_msg('user', 'Concurrent A'), _msg('assistant', 'Reply A')])
    s2.update_history([_msg('user', 'Concurrent B'), _msg('assistant', 'Reply B')])

    await asyncio.gather(s1.save(), s2.save())
    assert await SessionMessage.count({'session_id': sid}) == 4

    # Simulate a cross-process unique-constraint clash on the first insert_many attempt:
    # sync_messages must roll back, re-read, and retry once cleanly.
    orig_insert_many = SessionMessage.insert_many
    clashed = False

    async def flaky_insert_many(cls, data):
        nonlocal clashed
        if not clashed:
            clashed = True
            raise sqlite3.IntegrityError('UNIQUE constraint failed: session_messages.session_id, session_messages.seq')
        return await orig_insert_many(data)

    monkeypatch.setattr(SessionMessage, 'insert_many', classmethod(flaky_insert_many))

    current = await Session.get(sid)
    assert current is not None
    updated_chat = [*current.chat, _msg('user', 'After clash'), _msg('assistant', 'Recovered')]
    await sync_messages(sid, updated_chat)
    assert clashed is True
    assert await SessionMessage.count({'session_id': sid}) == 6
    final = await Session.get(sid)
    assert final is not None and final.chat[-1]['content'] == 'Recovered'


@pytest.mark.sqlite_only
async def test_paginated_get_does_no_writes_and_lists_avoid_n_plus_1_hydration(tmp_path, monkeypatch):
    """Finding #7: Paginated GET performs zero DB writes and does not load inline
    sessions.chat when session_messages rows exist; session lists, ChatIndex scan,
    and check-in repeated_requests avoid N+1 Session._hydrate queries."""
    from cognitrix.api.routes import sessions as routes
    from cognitrix.assistant import checkins
    from cognitrix.sessions import index as chat_index
    from cognitrix.sessions import messages as session_messages
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.messages import SessionMessage

    await _initialize_routes_db(tmp_path)
    db_file = tmp_path / 'session-routes.db'

    s1 = await _owned_session('user-1', 'agent-1', chat=_pairs(4))
    s2 = await _owned_session('user-1', 'agent-1', chat=_pairs(3))
    s3 = await _owned_session('user-2', 'agent-1', chat=_pairs(2))
    # Set durable user_id on sessions so ChatIndex group scan & checkins.repeated_requests inspect them.
    await Session.update_one({'id': str(s1.id)}, {'user_id': 'user-1'})
    await Session.update_one({'id': str(s2.id)}, {'user_id': 'user-1'})
    await Session.update_one({'id': str(s3.id)}, {'user_id': 'user-2'})
    # Also seed non-empty inline chat on s1 to prove paginated GET ignores it when rows exist.
    con = sqlite3.connect(str(db_file))
    try:
        con.execute('UPDATE sessions SET chat=? WHERE id=?', (json.dumps(_pairs(4)), str(s1.id)))
        con.commit()
    finally:
        con.close()

    # 1. Paginated GET performs zero writes and never calls sync_messages / backfill / Session.get.
    write_calls: list[str] = []

    async def fail_write(name):
        write_calls.append(name)
        raise AssertionError(f'unexpected write during paginated GET: {name}')

    monkeypatch.setattr(session_messages, 'sync_messages', lambda *a, **k: fail_write('sync_messages'))
    monkeypatch.setattr(session_messages, 'backfill_messages_if_empty', lambda *a, **k: fail_write('backfill'))
    monkeypatch.setattr(SessionMessage, 'insert_many', classmethod(lambda cls, *a, **k: fail_write('insert_many')))
    monkeypatch.setattr(SessionMessage, 'delete_many', classmethod(lambda cls, *a, **k: fail_write('delete_many')))
    monkeypatch.setattr(SessionMessage, 'update_one', classmethod(lambda cls, *a, **k: fail_write('update_one')))

    selected_columns: list[tuple[str, ...]] = []
    orig_find_columns = Session.find_columns.__func__

    async def track_find_columns(cls, conditions=None, columns=('id',), *args, **kwargs):
        selected_columns.append(tuple(columns))
        return await orig_find_columns(cls, conditions, columns, *args, **kwargs)

    monkeypatch.setattr(Session, 'find_columns', classmethod(track_find_columns))

    ctx = _ctx('user-1')
    page = _json_body(await routes.get_chat(str(s1.id), ctx, limit=4))
    assert page['total'] == 8
    assert len(page['messages']) == 4
    assert write_calls == []
    assert all('chat' not in cols for cols in selected_columns)

    # 2. Session lists, Session.all(), ChatIndex group-chat scan, and checkins.repeated_requests
    # must NOT trigger N+1 Session._hydrate calls.
    hydrate_calls: list[str] = []
    orig_hydrate = Session._hydrate.__func__

    async def track_hydrate(cls, session, **kwargs):
        if session is not None and getattr(session, 'id', None):
            hydrate_calls.append(str(session.id))
        return await orig_hydrate(cls, session, **kwargs)

    monkeypatch.setattr(Session, '_hydrate', classmethod(track_hydrate))

    all_rows = await Session.all()
    assert {str(r.id) for r in all_rows} >= {str(s1.id), str(s2.id), str(s3.id)}
    assert hydrate_calls == []

    listed_all = _json_body(await routes.get_all_sessions(ctx))
    assert {r['id'] for r in listed_all} == {str(s1.id), str(s2.id)}
    assert hydrate_calls == []

    by_agent = await routes.sessions_by_agent('agent-1', exclude_tasks=False, ctx=ctx)
    assert {r['id']: (r['message_count'], r['title']) for r in by_agent} == {
        str(s1.id): (8, 'Question 0'),
        str(s2.id): (6, 'Question 0'),
    }
    assert hydrate_calls == []

    # ChatIndex group-chat scan (when marker absent) does not hydrate ordinary chats.
    await chat_index.ChatIndex.delete_many({'session_id': chat_index._marker_id('user-1')})
    await chat_index.rows_for('user-1', [str(s1.id), str(s2.id)])
    assert hydrate_calls == []

    # checkins.repeated_requests reads first user text without N+1 Session._hydrate.
    await checkins.repeated_requests('user-1')
    assert hydrate_calls == []


async def test_history_version_stable_on_append_and_changes_on_compaction_fold_and_rewind(tmp_path):
    """Finding #9: history_version stays constant on pure appends, changes on
    compaction folds and prefix rewinds/edits, and becomes 'empty' on clear."""
    from cognitrix.api.routes import sessions as routes
    from cognitrix.artifacts import Artifact, DocumentArtifact
    from cognitrix.sessions.base import Session, _history_fingerprint

    await _initialize_routes_db(tmp_path)
    await Artifact.create_table_async()
    await DocumentArtifact.create_table_async()
    ctx = _ctx('user-1')

    session = await _owned_session('user-1', 'agent-1', chat=[])
    sid = str(session.id)

    empty_page = _json_body(await routes.get_chat(sid, ctx, limit=10))
    assert empty_page['history_version'] == 'empty'

    # Initial messages establish a non-empty history_version.
    session.update_history(_pairs(3))  # 6 entries
    await session.save()
    p1 = _json_body(await routes.get_chat(sid, ctx, limit=4))
    v_initial = p1['history_version']
    assert v_initial and v_initial != 'empty'

    # Pure append MUST preserve history_version so in-flight pagination cursors stay valid.
    session.update_history([_msg('user', 'Question 3'), _msg('assistant', 'Answer 3')])
    await session.save()
    p_appended = _json_body(await routes.get_chat(sid, ctx, limit=4))
    assert p_appended['total'] == 8
    assert p_appended['history_version'] == v_initial

    # Prefix rewind (turn 3 dropped -> seq 0 unchanged, seq 6..7 truncated) MUST change history_version.
    await routes.rewind_session(sid, routes.SessionRewind(turn=3, expected='Question 3'), ctx)
    p_rewound = _json_body(await routes.get_chat(sid, ctx, limit=4))
    v_rewound = p_rewound['history_version']
    assert p_rewound['total'] == 6
    assert v_rewound != v_initial

    # Subsequent append after rewind keeps the new history_version stable.
    reloaded = await Session.get(sid)
    assert reloaded is not None
    reloaded.update_history([_msg('user', 'Question 3b'), _msg('assistant', 'Answer 3b')])
    await reloaded.save()
    p_after_rewind_append = _json_body(await routes.get_chat(sid, ctx, limit=4))
    assert p_after_rewind_append['history_version'] == v_rewound

    # Compaction fold replaces the prefix with a summary -> MUST change history_version.
    reloaded = await Session.get(sid)
    assert reloaded is not None
    fp = _history_fingerprint(reloaded.chat[:4])
    assert reloaded._fold_history(4, fp, 'Compacted summary of turns 0..1')
    await reloaded.save()
    p_folded = _json_body(await routes.get_chat(sid, ctx, limit=10))
    v_folded = p_folded['history_version']
    assert p_folded['total'] == 5
    assert v_folded != v_rewound
    assert v_folded != v_initial

    # Explicit clear resets history_version to 'empty'.
    await routes.delete_chat(sid, ctx)
    p_cleared = _json_body(await routes.get_chat(sid, ctx, limit=10))
    assert p_cleared['total'] == 0
    assert p_cleared['history_version'] == 'empty'


async def test_save_keeping_handles_mysql_zero_rowcount_on_identical_update(tmp_path, monkeypatch):
    """Low finding: _save_keeping must not raise when db.update_one reports 0
    rows modified on an existing row (e.g. identical same-second UPDATE on MySQL)."""
    from cognitrix.sessions.base import Session

    await _initialize_routes_db(tmp_path)
    session = Session(agent_id='agent-1', user_id='user-1', chat=_pairs(1))
    await session.save()
    sid = str(session.id)

    db = session._db()
    insert_attempts = 0
    orig_insert_one = db.insert_one

    async def zero_update_one(*_args, **_kwargs):
        return 0

    async def tracked_insert_one(*args, **kwargs):
        nonlocal insert_attempts
        insert_attempts += 1
        return await orig_insert_one(*args, **kwargs)

    monkeypatch.setattr(db, 'update_one', zero_update_one)
    monkeypatch.setattr(db, 'insert_one', tracked_insert_one)

    # Row exists -> should NOT attempt insert_one and should NOT raise.
    await session._save_keeping(set(), include_chat=False)
    assert insert_attempts == 0

    # If the row is genuinely missing, _save_keeping still falls back to insert_one.
    await Session.delete_many({'id': sid})
    await session._save_keeping(set(), include_chat=False)
    assert insert_attempts == 1
    assert await Session.get_metadata(sid) is not None


async def test_stale_reader_backfill_does_not_resurrect_cleared_or_deleted_chat(tmp_path):
    """Medium finding: A stale reader calling backfill_messages_if_empty after
    clear or delete must re-check sessions.chat inside the session lock +
    transaction and insert 0 rows."""
    from cognitrix.devices import chat_merge
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.messages import SessionMessage, backfill_messages_if_empty

    await _initialize_routes_db(tmp_path)
    original_chat = _pairs(3)

    # Sync-mode session keeps inline sessions.chat populated alongside session_messages.
    chat_merge.set_active(True)
    try:
        session = Session(agent_id='agent-1', user_id='user-1', chat=list(original_chat))
        await session.save()
        sid = str(session.id)
        assert (await Session.get_metadata(sid)).chat == original_chat
        assert await SessionMessage.count({'session_id': sid}) == 6

        # A concurrent reader grabbed the pre-clear inline snapshot before clear ran.
        stale_snapshot = list((await Session.get_metadata(sid)).chat)

        # Explicit clear in sync mode atomically clears both session_messages and sessions.chat.
        session.chat = []
        await session.save()
        assert (await Session.get_metadata(sid)).chat == []
        assert await SessionMessage.count({'session_id': sid}) == 0

        # Stale backfill after clear must return False and insert 0 rows.
        assert await backfill_messages_if_empty(sid, stale_snapshot) is False
        assert await SessionMessage.count({'session_id': sid}) == 0
        reloaded = await Session.get(sid)
        assert reloaded is not None and reloaded.chat == []

        # Stale backfill after Session.delete must also insert 0 rows.
        assert await Session.delete(sid) is True
        assert await backfill_messages_if_empty(sid, stale_snapshot) is False
        assert await SessionMessage.count({'session_id': sid}) == 0
    finally:
        chat_merge.set_active(False)


@pytest.mark.sqlite_only
async def test_atomic_clear_in_sync_non_sync_and_update_one(tmp_path, monkeypatch):
    """Medium finding: Clearing via Session.save() (sync & non-sync) and
    Session.update_one() clears session_messages and sessions.chat inside one
    transaction and holds the per-session lock."""
    import asyncio

    from cognitrix.devices import chat_merge
    from cognitrix.sessions import messages as session_messages
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.messages import SessionMessage

    await _initialize_routes_db(tmp_path)
    db_file = tmp_path / 'session-routes.db'

    # 1. Sync-mode Session.save() clear: concurrent backfill racing with clear
    #    waits for the lock + transaction commit and never resurrects rows.
    chat_merge.set_active(True)
    try:
        s_sync = Session(agent_id='agent-1', user_id='user-1', chat=_pairs(2))
        await s_sync.save()
        sid_sync = str(s_sync.id)
        stale_sync = list((await Session.get_metadata(sid_sync)).chat)
        assert len(stale_sync) == 4

        cleared_msgs_event = asyncio.Event()
        resume_update_event = asyncio.Event()
        orig_save_ckpt = Session._save_synced_checkpoint

        async def paused_checkpoint(self, *args, **kwargs):
            if str(self.id) == sid_sync and not self.chat:
                cleared_msgs_event.set()
                await resume_update_event.wait()
            return await orig_save_ckpt(self, *args, **kwargs)

        monkeypatch.setattr(Session, '_save_synced_checkpoint', paused_checkpoint)

        s_sync.chat = []
        clear_task = asyncio.create_task(s_sync.save())
        backfill_task: asyncio.Task[bool] | None = None
        try:
            await asyncio.wait_for(cleared_msgs_event.wait(), timeout=2.0)

            # While the clear transaction is mid-flight, an outside SQLite reader still
            # sees the pre-commit state (not half-cleared), and an in-process backfill
            # blocks on _session_lock until commit.
            backfill_task = asyncio.create_task(
                session_messages.backfill_messages_if_empty(sid_sync, stale_sync)
            )
            await asyncio.sleep(0.02)
            assert not backfill_task.done()

            con = sqlite3.connect(str(db_file))
            try:
                row_count = con.execute(
                    'SELECT COUNT(*) FROM session_messages WHERE session_id=?', (sid_sync,)
                ).fetchone()[0]
                inline_raw = con.execute(
                    'SELECT chat FROM sessions WHERE id=?', (sid_sync,)
                ).fetchone()[0]
                assert row_count == 4
                assert len(json.loads(inline_raw)) == 4
            finally:
                con.close()

            resume_update_event.set()
            await clear_task
            assert await backfill_task is False
        finally:
            resume_update_event.set()
            for task in (clear_task, backfill_task):
                if task is not None and not task.done():
                    task.cancel()
            pending = [task for task in (clear_task, backfill_task) if task is not None]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        assert (await Session.get_metadata(sid_sync)).chat == []
        assert await SessionMessage.count({'session_id': sid_sync}) == 0
    finally:
        chat_merge.set_active(False)

    # 2. Non-sync Session.save() explicit clear leaves both sessions.chat == []
    #    and 0 session_messages rows (even if legacy inline chat existed).
    s_nonsync = Session(agent_id='agent-1', user_id='user-1', chat=_pairs(2))
    await s_nonsync.save()
    sid_ns = str(s_nonsync.id)
    con = sqlite3.connect(str(db_file))
    try:
        con.execute('UPDATE sessions SET chat=? WHERE id=?', (json.dumps(_pairs(2)), sid_ns))
        con.commit()
    finally:
        con.close()
    reloaded_ns = await Session.get(sid_ns)
    assert reloaded_ns is not None
    reloaded_ns.chat = []
    await reloaded_ns.save()
    assert (await Session.get_metadata(sid_ns)).chat == []
    assert await SessionMessage.count({'session_id': sid_ns}) == 0

    # 3. Session.update_one clear in both sync and non-sync modes leaves both
    #    sessions.chat == [] and 0 session_messages rows.
    for sync_flag in (True, False):
        chat_merge.set_active(sync_flag)
        try:
            s_upd = Session(agent_id='agent-1', user_id='user-1', chat=_pairs(2))
            await s_upd.save()
            sid_upd = str(s_upd.id)
            assert await SessionMessage.count({'session_id': sid_upd}) == 4
            await Session.update_one({'id': sid_upd}, {'chat': []})
            assert (await Session.get_metadata(sid_upd)).chat == []
            assert await SessionMessage.count({'session_id': sid_upd}) == 0
        finally:
            chat_merge.set_active(False)


async def test_ensure_table_creates_mongodb_unique_index_once_under_concurrency(monkeypatch):
    """ensure_table() creates the unique (session_id, seq) index on MongoDB and
    serializes concurrent callers so table/index setup runs once."""
    import asyncio

    from cognitrix.sessions import messages as session_messages
    from cognitrix.sessions.messages import INDEX_NAME, SessionMessage

    create_table_calls = 0
    index_calls: list[tuple[str, list[str], bool, str | None]] = []

    class FakeMongoDB:
        dbms = 'mongodb'

        async def create_index(self, table, columns, unique=False, name=None):
            await asyncio.sleep(0.02)
            index_calls.append((table, list(columns), unique, name))

    fake_db = FakeMongoDB()

    async def fake_create_table_async(cls):
        nonlocal create_table_calls
        await asyncio.sleep(0.01)
        create_table_calls += 1

    monkeypatch.setattr(SessionMessage, '_db', classmethod(lambda cls: fake_db))
    monkeypatch.setattr(SessionMessage, 'create_table_async', classmethod(fake_create_table_async))

    results = await asyncio.gather(*(session_messages.ensure_table() for _ in range(5)))
    assert results == [True] * 5
    assert create_table_calls == 1
    assert index_calls == [(SessionMessage.table_name(), ['session_id', 'seq'], True, INDEX_NAME)]

    # Subsequent calls hit the _ENSURED_DBS fast path without re-running DDL.
    assert await session_messages.ensure_table() is True
    assert create_table_calls == 1
    assert len(index_calls) == 1


async def test_sync_and_backfill_retry_on_mongodb_transient_transaction_error(tmp_path, monkeypatch):
    """sync_messages() and backfill_messages_if_empty() retry cleanly on
    MongoDB WriteConflict / TransientTransactionError outside an outer tx."""
    from cognitrix.devices import chat_merge
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.messages import (
        SessionMessage,
        _is_transient_tx_error,
        backfill_messages_if_empty,
        sync_messages,
    )

    await _initialize_routes_db(tmp_path)

    class LabelOnlyError(Exception):
        def has_error_label(self, label: str) -> bool:
            return label == 'UnknownTransactionCommitResult'

    class CodeOnlyError(Exception):
        code = 112

    assert _is_transient_tx_error(LabelOnlyError('transient')) is True
    assert _is_transient_tx_error(CodeOnlyError('conflict')) is True
    assert _is_transient_tx_error(RuntimeError('sqlite3: database is locked')) is True
    assert _is_transient_tx_error(ValueError('unrelated error')) is False

    class SimulatedWriteConflict(Exception):
        code = 112

        def has_error_label(self, label: str) -> bool:
            return label == 'TransientTransactionError'

    # 1. sync_messages() retries transient conflicts and succeeds.
    session = Session(agent_id='agent-1', user_id='user-1', chat=_pairs(1))
    await session.save()
    sid = str(session.id)

    orig_insert_many = SessionMessage.insert_many
    sync_failures = 0

    async def flaky_sync_insert(cls, data):
        nonlocal sync_failures
        if sync_failures < 2:
            sync_failures += 1
            raise SimulatedWriteConflict(
                "Collection namespace 'cognitrix_test.session_messages' is already in use. WriteConflict"
            )
        return await orig_insert_many(data)

    monkeypatch.setattr(SessionMessage, 'insert_many', classmethod(flaky_sync_insert))

    updated_chat = [*_pairs(1), _msg('user', 'Retry Q'), _msg('assistant', 'Retry A')]
    await sync_messages(sid, updated_chat)
    assert sync_failures == 2
    assert await SessionMessage.count({'session_id': sid}) == 4
    loaded = await Session.get(sid)
    assert loaded is not None and loaded.chat[-1]['content'] == 'Retry A'

    # 2. backfill_messages_if_empty() also retries transient transaction errors.
    monkeypatch.setattr(SessionMessage, 'insert_many', classmethod(orig_insert_many.__func__))
    chat_merge.set_active(True)
    try:
        legacy = Session(agent_id='agent-1', user_id='user-1', chat=_pairs(1))
        await legacy.save()
        legacy_sid = str(legacy.id)
        await SessionMessage.delete_many({'session_id': legacy_sid})
        assert await SessionMessage.count({'session_id': legacy_sid}) == 0

        backfill_failures = 0

        async def flaky_backfill_insert(cls, data):
            nonlocal backfill_failures
            if backfill_failures < 2:
                backfill_failures += 1
                raise SimulatedWriteConflict('TransientTransactionError')
            return await orig_insert_many(data)

        monkeypatch.setattr(SessionMessage, 'insert_many', classmethod(flaky_backfill_insert))
        inserted = await backfill_messages_if_empty(legacy_sid, _pairs(1))
        assert inserted is True
        assert backfill_failures == 2
        assert await SessionMessage.count({'session_id': legacy_sid}) == 2
    finally:
        chat_merge.set_active(False)
