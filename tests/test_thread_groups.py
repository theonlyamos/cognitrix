"""Thread groups (pin, snooze/resurface, settle/reopen), owner auth, multi-DBMS
column compatibility, and paired device sync rules."""
from __future__ import annotations

import shutil
import sqlite3
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from tests.test_session_ownership_routes import _ctx, _initialize_routes_db, _owned_session


def _chat(user_text: str = 'Hello', reply_text: str = 'Hi there'):
    return [
        {'role': 'user', 'type': 'text', 'content': user_text},
        {'role': 'assistant', 'type': 'text', 'content': reply_text},
    ]


# ---------------------------------------------------------------------------
# Unit tests for cognitrix.sessions.groups
# ---------------------------------------------------------------------------


def test_resolve_snooze_presets_duration_and_explicit_timestamp():
    from cognitrix.common.clock import client_timezone
    from cognitrix.sessions import groups

    now = datetime(2026, 12, 16, 14, 30, 0, tzinfo=UTC)  # Wednesday
    assert groups.resolve_snooze_until(preset='1h', now=now) == '2026-12-16T15:30:00Z'
    assert groups.resolve_snooze_until(preset='3h', now=now) == '2026-12-16T17:30:00Z'
    assert groups.resolve_snooze_until(duration_minutes=45, now=now) == '2026-12-16T15:15:00Z'
    assert groups.resolve_snooze_until(until='2026-12-16T18:00:00+02:00', now=now) == '2026-12-16T16:00:00Z'

    token = client_timezone.set('UTC')
    try:
        assert groups.resolve_snooze_until(preset='tomorrow', now=now) == '2026-12-17T09:00:00Z'
        # Wednesday -> next Monday is Dec 21
        assert groups.resolve_snooze_until(preset='next_week', now=now) == '2026-12-21T09:00:00Z'
    finally:
        client_timezone.reset(token)

    for bad_kwargs in (
        {},
        {'preset': '1h', 'until': '2026-12-16T18:00:00Z'},
        {'preset': 'unknown'},
        {'until': '2026-12-16T18:00:00'},  # missing timezone
        {'until': '2026-12-16T14:30:00Z'},  # not strictly future
        {'until': '2026-12-16T12:00:00Z'},  # in the past
        {'until': '2040-01-01T00:00:00Z'},  # exceeds MAX_SNOOZE_DAYS
        {'until': 'not-a-timestamp'},
        {'duration_minutes': 0},
        {'duration_minutes': True},
    ):
        with pytest.raises(ValueError):
            groups.resolve_snooze_until(now=now, **bad_kwargs)


def test_active_snoozed_until_resurfaces_automatically_when_expired():
    from cognitrix.sessions import groups

    now = datetime(2026, 12, 16, 15, 0, 0, tzinfo=UTC)
    assert groups.active_snoozed_until('2026-12-16T16:00:00Z', now=now) == '2026-12-16T16:00:00Z'
    assert groups.active_snoozed_until('2026-12-16T15:00:00Z', now=now) is None
    assert groups.active_snoozed_until('2026-12-16T14:59:59Z', now=now) is None
    assert groups.active_snoozed_until('', now=now) is None
    assert groups.active_snoozed_until(None, now=now) is None

    # Precedence: archived > settled > snoozed > pinned > active.
    assert groups.thread_group_of(pinned=True, snoozed_until='2026-12-16T16:00:00Z', now=now) == 'snoozed'
    assert groups.thread_group_of(pinned=True, snoozed_until='2026-12-16T14:00:00Z', now=now) == 'pinned'
    assert groups.thread_group_of(pinned=False, snoozed_until='2026-12-16T14:00:00Z', now=now) == 'active'
    assert groups.thread_group_of(pinned=True, settled=True, now=now) == 'settled'
    assert groups.thread_group_of(archived=True, settled=True, now=now) == 'archived'


# ---------------------------------------------------------------------------
# Route tests: pin, snooze, resurface, settle, reopen & owner authorization
# ---------------------------------------------------------------------------


async def test_pin_snooze_unsnooze_settle_reopen_lifecycle(tmp_path):
    from cognitrix.api.routes import sessions as routes
    from cognitrix.sessions.base import Session

    await _initialize_routes_db(tmp_path)
    session = await _owned_session('user-1', 'agent-1', chat=_chat('Review Q4 plan'))
    sid, ctx = str(session.id), _ctx('user-1')

    # Pin via dedicated endpoint
    pinned = await routes.pin_session(sid, routes.SessionPin(pinned=True), ctx)
    assert pinned['pinned'] is True
    assert pinned['thread_group'] == 'pinned'

    # Snooze via preset -> enters snoozed group while remembering pin
    snoozed = await routes.snooze_session_route(sid, routes.SessionSnooze(preset='1h'), ctx)
    assert snoozed['snoozed_until'] is not None and snoozed['snoozed_until'].endswith('Z')
    assert snoozed['thread_group'] == 'snoozed'
    assert snoozed['settled'] is False and snoozed['settled_at'] is None

    listed = await routes.all_chats(ctx)
    assert listed[0]['thread_group'] == 'snoozed'
    assert listed[0]['snoozed_until'] == snoozed['snoozed_until']

    # Unsnooze -> immediately returns to pinned
    unsnoozed = await routes.unsnooze_session_route(sid, ctx)
    assert unsnoozed['snoozed_until'] is None
    assert unsnoozed['thread_group'] == 'pinned'

    # Explicit UTC timestamp via PATCH
    future_iso = (datetime.now(UTC) + timedelta(hours=2)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
    patched = await routes.update_session(sid, routes.SessionUpdate(snoozed_until=future_iso), ctx)
    assert patched['snoozed_until'] == future_iso and patched['thread_group'] == 'snoozed'

    # Settle clears snooze and sets settled_at
    settled = await routes.settle_session_route(sid, ctx)
    assert settled['settled'] is True
    assert settled['settled_at'] is not None and settled['settled_at'].endswith('Z')
    assert settled['snoozed_until'] is None
    assert settled['thread_group'] == 'settled'

    # Settled state reflected in chat index without loading sessions
    listed = await routes.all_chats(ctx)
    assert listed[0]['settled'] is True
    assert listed[0]['settled_at'] == settled['settled_at']
    assert listed[0]['snoozed_until'] is None
    assert listed[0]['thread_group'] == 'settled'

    # Snoozing a settled thread reopens it into Snoozed
    resnoozed = await routes.snooze_session_route(sid, routes.SessionSnooze(preset='3h'), ctx)
    assert resnoozed['settled'] is False and resnoozed['settled_at'] is None
    assert resnoozed['thread_group'] == 'snoozed'

    # Settle again, then reopen -> clears settled_at and returns to pinned
    await routes.settle_session_route(sid, ctx)
    reopened = await routes.reopen_session_route(sid, ctx)
    assert reopened['settled'] is False and reopened['settled_at'] is None
    assert reopened['thread_group'] == 'pinned'

    # Unpin -> active
    unpinned = await routes.pin_session(sid, routes.SessionPin(pinned=False), ctx)
    assert unpinned['pinned'] is False and unpinned['thread_group'] == 'active'

    # Automatic resurfacing without a cron job when snoozed_until is in the past
    past_iso = (datetime.now(UTC) - timedelta(minutes=5)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
    stored = await Session.get(sid)
    stored.snoozed_until = past_iso
    await stored.save()

    listed = await routes.all_chats(ctx)
    assert listed[0]['snoozed_until'] is None
    assert listed[0]['thread_group'] == 'active'
    by_agent = await routes.sessions_by_agent('agent-1', exclude_tasks=True, ctx=ctx)
    assert by_agent[0]['snoozed_until'] is None
    assert by_agent[0]['thread_group'] == 'active'


async def test_thread_group_validation_and_owner_auth(tmp_path, monkeypatch):
    from cognitrix.api.routes import sessions as routes

    await _initialize_routes_db(tmp_path)
    session = await _owned_session('user-1', 'agent-1', chat=_chat('Private thread'))
    sid = str(session.id)
    owner = _ctx('user-1')
    stranger = _ctx('user-2')
    wrong_agent_key = _ctx('user-1', allowed_agents=['agent-2'])

    # Validation errors -> 422
    future = (datetime.now(UTC) + timedelta(hours=1)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
    past = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
    for bad_call in (
        routes.snooze_session_route(sid, routes.SessionSnooze(), owner),
        routes.snooze_session_route(sid, routes.SessionSnooze(preset='1h', until=future), owner),
        routes.snooze_session_route(sid, routes.SessionSnooze(until=past), owner),
        routes.snooze_session_route(sid, routes.SessionSnooze(until='2026-12-16T18:00:00'), owner),
        routes.update_session(sid, routes.SessionUpdate(settled=True, snoozed_until=future), owner),
    ):
        with pytest.raises(HTTPException) as exc:
            await bad_call
        assert exc.value.status_code == 422

    # Another user gets 404 on every endpoint
    for call in (
        routes.pin_session(sid, routes.SessionPin(pinned=True), stranger),
        routes.snooze_session_route(sid, routes.SessionSnooze(preset='1h'), stranger),
        routes.unsnooze_session_route(sid, stranger),
        routes.settle_session_route(sid, stranger),
        routes.reopen_session_route(sid, stranger),
        routes.update_session(sid, routes.SessionUpdate(settled=True), stranger),
    ):
        with pytest.raises(HTTPException) as exc:
            await call
        assert exc.value.status_code == 404

    # API key restricted to another agent gets 403
    with pytest.raises(HTTPException) as exc:
        await routes.settle_session_route(sid, wrong_agent_key)
    assert exc.value.status_code == 403

    # Running chat returns 409
    monkeypatch.setattr(routes, '_chat_is_running', lambda ctx, session_id: True)
    for call in (
        routes.pin_session(sid, routes.SessionPin(pinned=True), owner),
        routes.snooze_session_route(sid, routes.SessionSnooze(preset='1h'), owner),
        routes.unsnooze_session_route(sid, owner),
        routes.settle_session_route(sid, owner),
        routes.reopen_session_route(sid, owner),
    ):
        with pytest.raises(HTTPException) as exc:
            await call
        assert exc.value.status_code == 409


async def test_new_message_reopens_settled_chat_in_store_and_index(tmp_path):
    from cognitrix.api.routes import sessions as routes
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.groups import reopen_for_new_message

    await _initialize_routes_db(tmp_path)
    session = await _owned_session('user-1', 'agent-1', chat=_chat('Wrap up'))
    sid, ctx = str(session.id), _ctx('user-1')
    await routes.settle_session_route(sid, ctx)

    loaded = await Session.get(sid)
    assert loaded.settled is True
    assert await reopen_for_new_message(loaded) is True
    assert loaded.settled is False and loaded.settled_at is None

    stored = await Session.get(sid)
    assert stored.settled is False and stored.settled_at is None
    listed = {row['id']: row for row in await routes.all_chats(ctx)}
    assert listed[sid]['settled'] is False and listed[sid]['settled_at'] is None
    assert listed[sid]['thread_group'] == 'active'
    # Already open: nothing to write.
    assert await reopen_for_new_message(stored) is False


async def test_reopen_for_new_message_survives_a_failed_write():
    from cognitrix.sessions.groups import reopen_for_new_message

    class Chat:
        id = 'c1'
        settled = True
        settled_at = '2026-12-18T10:00:00Z'
        snoozed_until = None

        @classmethod
        async def update_one(cls, conditions, data):
            raise RuntimeError('database is locked')

    chat = Chat()
    # The turn goes on; its own save at the end writes the reopened copy.
    assert await reopen_for_new_message(chat) is True
    assert chat.settled is False and chat.settled_at is None


async def test_new_message_reopens_a_settled_team_chat(monkeypatch, tmp_path):
    from cognitrix.api.routes import team_chat as team_routes
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.groups import settle_session
    from cognitrix.teams.base import Team

    await _initialize_routes_db(tmp_path)
    await Team.create_table_async()
    team = Team(name='Launch Crew', description='Ship it', owner_id='user-1', assigned_agents=[])
    await team.save()
    chat = Session(team_id=str(team.id), user_id='user-1', group_chat=True, chat=_chat('Kickoff'))
    settle_session(chat)
    await chat.save()
    assert (await Session.get(str(chat.id))).settled is True

    async def no_turn(*args, **kwargs):
        return None

    # Only the start of the turn matters here, not the agents' replies.
    monkeypatch.setattr(team_routes, '_run_turn', no_turn)
    run_key = 'user-1'
    started = await team_routes._start_turn(
        chat, team, [], 'One more thing', run_key, team_routes.TeamChatMessage(message='One more thing'),
    )
    assert started['status'] == 'running'

    stored = await Session.get(str(chat.id))
    assert stored.settled is False and stored.settled_at is None
    assert stored.chat[-1]['content'] == 'One more thing'
    team_routes.chat_runs.stop_run(run_key, str(chat.id))


async def test_team_chat_thread_group_endpoints_and_owner_scope(tmp_path):
    from cognitrix.api.routes import sessions as session_routes
    from cognitrix.api.routes import team_chat as team_routes
    from cognitrix.sessions.base import Session
    from cognitrix.teams.base import Team

    await _initialize_routes_db(tmp_path)
    await Team.create_table_async()
    team = Team(name='Launch Crew', description='Ship it', owner_id='user-1', assigned_agents=[])
    await team.save()
    chat = Session(team_id=str(team.id), user_id='user-1', group_chat=True, chat=_chat('Kickoff'))
    await chat.save()

    owner = SimpleNamespace(id='user-1', email='owner@example.com')
    other = SimpleNamespace(id='user-2', email='other@example.com')

    snoozed = await team_routes.snooze_team_chat(
        str(team.id), str(chat.id), team_routes.TeamChatSnooze(preset='1h'), owner,
    )
    assert snoozed['thread_group'] == 'snoozed' and snoozed['snoozed_until'] is not None

    settled = await team_routes.settle_team_chat(str(team.id), str(chat.id), owner)
    assert settled['settled'] is True and settled['settled_at'] is not None and settled['snoozed_until'] is None

    reopened = await team_routes.reopen_team_chat(str(team.id), str(chat.id), owner)
    assert reopened['settled'] is False and reopened['settled_at'] is None

    pinned = await team_routes.pin_team_chat(str(team.id), str(chat.id), team_routes.TeamChatPin(pinned=True), owner)
    assert pinned['pinned'] is True and pinned['thread_group'] == 'pinned'

    listed = {row['id']: row for row in await session_routes.all_chats(_ctx('user-1'))}
    assert listed[str(chat.id)]['pinned'] is True
    assert listed[str(chat.id)]['thread_group'] == 'pinned'

    for call in (
        team_routes.pin_team_chat(str(team.id), str(chat.id), team_routes.TeamChatPin(pinned=False), other),
        team_routes.snooze_team_chat(str(team.id), str(chat.id), team_routes.TeamChatSnooze(preset='1h'), other),
        team_routes.unsnooze_team_chat(str(team.id), str(chat.id), other),
        team_routes.settle_team_chat(str(team.id), str(chat.id), other),
        team_routes.reopen_team_chat(str(team.id), str(chat.id), other),
    ):
        with pytest.raises(HTTPException) as exc:
            await call
        assert exc.value.status_code == 404


# ---------------------------------------------------------------------------
# Multi-DBMS schema & migration compatibility
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('dbms', ['sqlite', 'postgresql', 'mysql'])
def test_model_column_types_compatible_across_sql_backends(dbms):
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.index import ChatIndex

    for model in (Session, ChatIndex):
        for col in ('pinned', 'snoozed_until', 'settled', 'settled_at'):
            info = model.model_fields[col]
            col_type = model.get_column_type(info.annotation, dbms, model._fields.get(col))
            assert isinstance(col_type, str) and col_type.strip()


def test_chat_index_handles_null_and_missing_legacy_fields():
    from cognitrix.sessions.index import ChatIndex

    # Simulates legacy SQL NULLs or schemaless MongoDB documents missing the new fields.
    row = ChatIndex(
        session_id='s1',
        pinned=None,
        snoozed_until=None,
        settled=None,
        settled_at=None,
    )
    assert row.pinned is False
    assert row.snoozed_until == ''
    assert row.settled is False
    assert row.settled_at == ''


@pytest.mark.sqlite_only
async def test_existing_sqlite_tables_gain_thread_group_columns(monkeypatch, tmp_path):
    from cognitrix import config

    db = tmp_path / 'upgrade.db'
    con = sqlite3.connect(db)
    con.execute('CREATE TABLE sessions (chat TEXT, agent_id TEXT, id TEXT PRIMARY KEY)')
    con.execute('CREATE TABLE chat_indexes (session_id TEXT, user_id TEXT, id TEXT PRIMARY KEY)')
    con.commit()
    con.close()

    monkeypatch.setattr(config.settings, 'db_type', 'sqlite')
    monkeypatch.setattr(config.settings, 'db_name', str(db))
    await config.initialize_database()

    con = sqlite3.connect(db)
    try:
        sessions_cols = {r[1] for r in con.execute('PRAGMA table_info(sessions)')}
        index_cols = {r[1] for r in con.execute('PRAGMA table_info(chat_indexes)')}
    finally:
        con.close()
    expected = {'pinned', 'snoozed_until', 'settled', 'settled_at'}
    assert expected <= sessions_cols
    assert expected <= index_cols


# ---------------------------------------------------------------------------
# Device-sync rules and two-device replication
# ---------------------------------------------------------------------------


def test_device_sync_table_rules_include_thread_group_columns():
    from cognitrix.devices.tables import RULES, SKIP_ALWAYS, THREAD_STATE

    assert THREAD_STATE == frozenset({'snoozed_until', 'settled', 'settled_at'})
    for table in ('sessions', 'chat_indexes'):
        rule = RULES[table]
        for col in ('pinned', 'snoozed_until', 'settled', 'settled_at'):
            assert col not in rule.local
            assert col not in SKIP_ALWAYS
        assert THREAD_STATE in rule.atomic


@pytest.mark.sqlite_only
def test_thread_group_fields_sync_cleanly_and_atomically_across_devices(tmp_path):
    import asyncio

    from cognitrix.devices.engine import Engine

    tpl = tmp_path / 'tpl.db'

    async def build():
        from odbms import DBMS

        from cognitrix.config import _ensure_schema
        from cognitrix.models.user import User
        from cognitrix.sessions.base import Session
        from cognitrix.sessions.index import ChatIndex

        await DBMS.initialize_async('sqlite', database=str(tpl))
        await _ensure_schema()
        for model in (User, Session, ChatIndex):
            await model.create_table_async()

    asyncio.run(build())

    def make_device(name: str, owner: str):
        path = tmp_path / f'{name}.db'
        shutil.copy(tpl, path)
        conn = sqlite3.connect(path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute('INSERT INTO users (id, name, email) VALUES (?, ?, ?)', (owner, 'Ama', f'{name}@example.com'))
        eng = Engine(str(path), name, owner)
        eng.setup()
        return conn, eng

    def sync_pair(a_eng, b_eng):
        for _ in range(3):
            a_eng.capture()
            b_eng.capture()
            for src, dst in ((a_eng, b_eng), (b_eng, a_eng)):
                upto = src.vector()
                entries = src.entries_after(dst.vector(), limit=10_000)
                dst.apply(entries, upto=upto)

    a_db, a_eng = make_device('aaaa', 'user-a')
    b_db, b_eng = make_device('bbbb', 'user-b')
    try:
        sid = str(uuid.uuid4())
        idx_id = str(uuid.uuid4())
        a_db.execute(
            'INSERT INTO sessions (id, user_id, chat, title, pinned, snoozed_until, settled, settled_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            (sid, 'user-a', '[]', 'Release prep', 0, None, 0, None),
        )
        a_db.execute(
            'INSERT INTO chat_indexes (id, session_id, user_id, kind, title, pinned, snoozed_until, settled, settled_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (idx_id, sid, 'user-a', 'agent', 'Release prep', 0, '', 0, ''),
        )
        sync_pair(a_eng, b_eng)

        # Offline conflict: A settles first, B snoozes later; A also pins.
        # THREAD_STATE (snoozed_until, settled, settled_at) resolves atomically
        # to B's later decision, while A's orthogonal pin merges cleanly.
        a_db.execute(
            'UPDATE sessions SET pinned=?, settled=?, settled_at=?, snoozed_until=? WHERE id=?',
            (1, 1, '2026-12-16T10:00:00Z', None, sid),
        )
        a_db.execute(
            'UPDATE chat_indexes SET pinned=?, settled=?, settled_at=?, snoozed_until=? WHERE session_id=?',
            (1, 1, '2026-12-16T10:00:00Z', '', sid),
        )
        a_eng.capture()
        time.sleep(0.01)
        b_db.execute(
            'UPDATE sessions SET settled=?, settled_at=?, snoozed_until=? WHERE id=?',
            (0, None, '2026-12-17T09:00:00Z', sid),
        )
        b_db.execute(
            'UPDATE chat_indexes SET settled=?, settled_at=?, snoozed_until=? WHERE session_id=?',
            (0, '', '2026-12-17T09:00:00Z', sid),
        )
        sync_pair(a_eng, b_eng)

        for db in (a_db, b_db):
            srow = db.execute('SELECT pinned, snoozed_until, settled, settled_at FROM sessions WHERE id=?', (sid,)).fetchone()
            assert (srow['pinned'], srow['snoozed_until'], srow['settled'], srow['settled_at']) == (
                1, '2026-12-17T09:00:00Z', 0, None,
            )
            irow = db.execute(
                'SELECT pinned, snoozed_until, settled, settled_at FROM chat_indexes WHERE session_id=?', (sid,),
            ).fetchone()
            assert (irow['pinned'], irow['snoozed_until'], irow['settled'], irow['settled_at']) == (
                1, '2026-12-17T09:00:00Z', 0, '',
            )
    finally:
        a_db.close()
        b_db.close()
