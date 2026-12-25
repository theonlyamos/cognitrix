"""Backend chat-list ordering fixes:
1. Canonical UTC ISO-8601 (``...Z``) timestamps across Session, ChatIndex, and team chats.
2. Parsed UTC instant sorting across all chat listing/index/group/helper/share routes.
3. Device sync + reconcile_chats preservation of sessions.updated_at and ChatIndex.changed.
4. Metadata/background writes preserve updated_at while real message/turn activity bumps it.
"""
from __future__ import annotations

import re
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from tests.test_session_ownership_routes import _ctx, _initialize_routes_db, _owned_session

UTC_MICRO_RE = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$')


def _chat(*turns: tuple[str, str]) -> list[dict]:
    out = []
    for user, reply in turns:
        out.append({'role': 'user', 'type': 'text', 'content': user})
        out.append({'role': 'assistant', 'type': 'text', 'content': reply})
    return out


async def _make_session(user_id: str, agent_id: str, **kwargs):
    from cognitrix.session_ownership import claim_new
    from cognitrix.sessions.base import Session

    session = Session(agent_id=agent_id, user_id=user_id, **kwargs)
    await session.save()
    await claim_new(str(session.id), user_id, agent_id)
    return session


# ---------------------------------------------------------------------------
# 1. Canonical UTC ISO-8601 (...Z) normalization
# ---------------------------------------------------------------------------


def test_timestamp_helpers_normalize_and_parse_mixed_formats():
    from cognitrix.sessions.groups import format_utc_iso, parse_chat_timestamp, timestamp_sort_key
    from cognitrix.teams import group_chat

    # Always fixed 6-digit microseconds + Z, even when microsecond == 0.
    whole = datetime(2026, 12, 25, 10, 0, 0, tzinfo=UTC)
    assert format_utc_iso(whole) == '2026-12-25T10:00:00.000000Z'

    # Non-UTC offset converts to UTC instant.
    plus_three = '2026-12-25T13:00:00+03:00'
    assert format_utc_iso(plus_three) == '2026-12-25T10:00:00.000000Z'

    # Space-separated SQLite legacy timestamp and Session.datetime string parse cleanly.
    assert format_utc_iso('2026-12-25 10:00:05') == '2026-12-25T10:00:05.000000Z'
    assert format_utc_iso('Fri Dec 25 2026 08:15:30') == '2026-12-25T08:15:30.000000Z'
    assert parse_chat_timestamp('') is None
    assert parse_chat_timestamp('not-a-timestamp') is None

    # Sub-second beats whole-second; later space-separated beats earlier T-separated;
    # UTC instant beats wall-clock digits.
    assert timestamp_sort_key('2026-12-25T10:00:00.123456Z') > timestamp_sort_key('2026-12-25T10:00:00Z')
    assert timestamp_sort_key('2026-12-25 10:00:05') > timestamp_sort_key('2026-12-25T10:00:00Z')
    assert timestamp_sort_key('2026-12-25T10:00:00Z') > timestamp_sort_key('2026-12-25T12:00:00+03:00')
    assert timestamp_sort_key('Fri Dec 25 2026 08:00:00') > timestamp_sort_key('Wed Dec 23 2026 23:00:00')

    assert UTC_MICRO_RE.match(group_chat.now_iso())


async def test_session_and_chat_index_emit_canonical_utc_z_timestamps(tmp_path):
    from cognitrix.api.routes import sessions as session_routes
    from cognitrix.api.routes import team_chat as team_routes
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.index import ChatIndex

    await _initialize_routes_db(tmp_path)

    aware_offset = datetime(2026, 12, 25, 12, 30, 0, tzinfo=timezone(timedelta(hours=2)))
    session = Session(
        agent_id='agent-1',
        user_id='user-1',
        chat=_chat(('Hello', 'Hi')),
        updated_at=aware_offset,
    )
    await session.save()

    # Stored as naive UTC for SQL compatibility, serialized as canonical ...ffffffZ.
    assert session.updated_at == datetime(2026, 12, 25, 10, 30, 0)
    assert session.json()['updated_at'] == '2026-12-25T10:30:00.000000Z'
    assert session_routes._session_summary(session)['updated_at'] == '2026-12-25T10:30:00.000000Z'

    idx = await ChatIndex.find_one({'session_id': str(session.id)})
    assert idx is not None
    assert idx.changed == '2026-12-25T10:30:00.000000Z'

    # Legacy ChatIndex values normalize on load.
    legacy = ChatIndex(session_id='legacy-1', changed='2026-12-25 09:00:05')
    assert legacy.changed == '2026-12-25T09:00:05.000000Z'

    # Empty team chat also exposes canonical UTC ...Z updated_at matching Session.updated_at.
    team_session = Session(team_id='team-1', user_id='user-1', group_chat=True, chat=[])
    await team_session.save()
    summary = team_routes._chat_summary(team_session, 'user-1')
    assert summary['updated_at'] is not None
    assert UTC_MICRO_RE.match(summary['updated_at'])
    assert summary['updated_at'] == team_session.json()['updated_at']


# ---------------------------------------------------------------------------
# 2. Instant-based sorting across backend listing routes
# ---------------------------------------------------------------------------


async def test_all_chats_and_agent_list_sort_by_parsed_utc_instant(tmp_path):
    from odbms import DBMS

    from cognitrix.api.routes import sessions as routes

    await _initialize_routes_db(tmp_path)
    s_offset_oldest = await _owned_session('user-1', 'agent-1', chat=_chat(('offset', 'ok')))
    s_whole_mid = await _owned_session('user-1', 'agent-1', chat=_chat(('whole', 'ok')))
    s_subsec_newer = await _owned_session('user-1', 'agent-1', chat=_chat(('subsec', 'ok')))
    s_space_newest = await _owned_session('user-1', 'agent-1', chat=_chat(('space', 'ok')))

    # Inject mixed legacy timestamp strings directly into chat_indexes (bypassing validators)
    # that raw string sorting would misorder.
    db = DBMS.Database
    await db.update_one('chat_indexes', {'session_id': str(s_offset_oldest.id)},
                        {'changed': '2026-12-25T12:00:00+03:00'})  # 09:00:00Z (oldest!)
    await db.update_one('chat_indexes', {'session_id': str(s_whole_mid.id)},
                        {'changed': '2026-12-25T10:00:00Z'})       # 10:00:00Z
    await db.update_one('chat_indexes', {'session_id': str(s_subsec_newer.id)},
                        {'changed': '2026-12-25T10:00:00.500000Z'})  # 10:00:00.5Z ('.' < 'Z' in ASCII!)
    await db.update_one('chat_indexes', {'session_id': str(s_space_newest.id)},
                        {'changed': '2026-12-25 10:00:05'})         # 10:00:05Z (' ' < 'T' in ASCII!)

    expected = [
        str(s_space_newest.id),
        str(s_subsec_newer.id),
        str(s_whole_mid.id),
        str(s_offset_oldest.id),
    ]
    ctx = _ctx('user-1')
    listed = await routes.all_chats(ctx)
    assert [c['id'] for c in listed] == expected
    assert all(UTC_MICRO_RE.match(c['updated_at']) for c in listed)

    by_agent = await routes.sessions_by_agent('agent-1', exclude_tasks=True, ctx=ctx)
    assert [c['id'] for c in by_agent] == expected


async def test_helpers_team_projects_and_shared_sort_by_parsed_utc_instant(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.api.routes import chat_sharing as sharing_routes
    from cognitrix.api.routes import projects as project_routes
    from cognitrix.api.routes import sessions as session_routes
    from cognitrix.api.routes import team_chat as team_routes
    from cognitrix.projects import store as project_store
    from cognitrix.projects.models import Project
    from cognitrix.sessions import sharing
    from cognitrix.sessions.base import Session
    from cognitrix.teams.base import Team

    await _initialize_routes_db(tmp_path)
    await Project.create_table_async()
    await sharing.ChatShare.create_table_async()

    # 1) get_chat_helpers: chronological order on Session.datetime ("Fri Dec 25" > "Wed Dec 23",
    #    even though "Wed" > "Fri" alphabetically).
    parent = await _owned_session('user-1', 'agent-1', chat=_chat(('Parent', 'ok')))
    h_wed = await _owned_session(
        'user-1', 'agent-2',
        chat=_chat(('Earlier helper', 'ok')),
        datetime='Wed Dec 23 2026 23:00:00',
        started_by={'session_id': str(parent.id), 'agent_id': 'agent-1'},
    )
    h_fri = await _owned_session(
        'user-1', 'agent-2',
        chat=_chat(('Later helper', 'ok')),
        datetime='Fri Dec 25 2026 08:00:00',
        started_by={'session_id': str(parent.id), 'agent_id': 'agent-1'},
    )
    helpers = (await session_routes.get_chat_helpers(str(parent.id), _ctx('user-1')))['helpers']
    assert [h['id'] for h in helpers] == [str(h_fri.id), str(h_wed.id)]

    # 2) Project chats + list_projects last_active pick true UTC instant.
    project = await project_store.create('user-1', {'name': 'Alpha'})
    p_old = await _make_session('user-1', 'agent-1', project_id=str(project.id), chat=_chat(('Old', 'ok')))
    p_new = await _make_session('user-1', 'agent-1', project_id=str(project.id), chat=_chat(('New', 'ok')))
    db = DBMS.Database
    await db.update_one('chat_indexes', {'session_id': str(p_old.id)}, {'changed': '2026-12-25T12:00:00+03:00'})
    await db.update_one('chat_indexes', {'session_id': str(p_new.id)}, {'changed': '2026-12-25 10:00:05'})

    project_chats = await project_routes._chats_of('user-1', str(project.id))
    assert [c['id'] for c in project_chats] == [str(p_new.id), str(p_old.id)]

    listed_projects = await project_routes.list_projects(ctx=_ctx('user-1'))
    assert listed_projects['projects'][0]['last_active'] == '2026-12-25T10:00:05.000000Z'

    # 3) Team chat list sorts by parsed UTC instant.
    t_old = Session(
        team_id='team-1', user_id='user-1', group_chat=True,
        chat=[{'speaker_id': 'user', 'content': 'first'}],
        updated_at=datetime(2026, 12, 25, 9, 0, 0),
    )
    await t_old.save()
    t_new = Session(
        team_id='team-1', user_id='user-1', group_chat=True,
        chat=[{'speaker_id': 'user', 'content': 'second'}],
        updated_at=datetime(2026, 12, 25, 10, 0, 0, 500000),
    )
    await t_new.save()
    monkeypatch.setattr(
        Team, 'get',
        staticmethod(lambda tid: _async_val(SimpleNamespace(id='team-1', name='Team', owner_id='user-1', leader_id=None, assigned_agents=[]))),
    )
    team_listing = await team_routes.list_team_chats('team-1', SimpleNamespace(id='user-1', email='u@example.com'))
    assert [c['id'] for c in team_listing['chats']] == [str(t_new.id), str(t_old.id)]
    assert all(UTC_MICRO_RE.match(c['updated_at']) for c in team_listing['chats'])

    # 4) Shared-with-me emits canonical UTC ...Z and sorts by parsed instant.
    sh_old = await _owned_session(
        'user-2', 'agent-1', chat=_chat(('Shared old', 'ok')),
        updated_at=datetime(2026, 12, 25, 9, 0, 0),
    )
    sh_new = await _owned_session(
        'user-2', 'agent-1', chat=_chat(('Shared new', 'ok')),
        updated_at=datetime(2026, 12, 25, 10, 0, 0, 123000),
    )
    await sharing.ChatShare(session_id=str(sh_old.id), owner_id='user-2', user_id='user-1', role='viewer').save()
    await sharing.ChatShare(session_id=str(sh_new.id), owner_id='user-2', user_id='user-1', role='viewer').save()
    monkeypatch.setattr(sharing_routes, '_people', lambda: _async_val({'user-2': {'name': 'Ama'}}))
    monkeypatch.setattr(sharing_routes, '_agent_view', lambda aid: _async_val({'id': aid, 'name': 'Helper'}))
    shared = await sharing_routes.shared_with_me(_ctx('user-1'))
    assert [c['id'] for c in shared] == [str(sh_new.id), str(sh_old.id)]
    assert shared[0]['updated_at'] == '2026-12-25T10:00:00.123000Z'
    assert shared[1]['updated_at'] == '2026-12-25T09:00:00.000000Z'


async def _async_val(value):
    return value


# ---------------------------------------------------------------------------
# 3. Device sync & reconcile_chats preserve sessions.updated_at & ChatIndex.changed
# ---------------------------------------------------------------------------


@pytest.mark.sqlite_only
async def test_device_sync_preserves_session_updated_at_and_reconcile_does_not_clobber(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema
    from cognitrix.devices.chats import reconcile_chats
    from cognitrix.devices.engine import Engine
    from cognitrix.devices.tables import RULES
    from cognitrix.models.user import User
    from cognitrix.session_ownership import SessionOwnership
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.index import ChatIndex

    assert RULES['sessions'].sync_updated_at is True
    assert 'updated_at' not in RULES['sessions'].skipped_columns()
    assert 'updated_at' in RULES['chat_indexes'].skipped_columns()

    # Build two paired SQLite databases.
    tpl = tmp_path / 'tpl.db'
    await DBMS.initialize_async('sqlite', database=str(tpl))
    await _ensure_schema()
    for model in (User, Session, ChatIndex, SessionOwnership):
        await model.create_table_async()

    import shutil

    a_path, b_path = tmp_path / 'a.db', tmp_path / 'b.db'
    shutil.copy(tpl, a_path)
    shutil.copy(tpl, b_path)
    for path, uid, email in ((a_path, 'user-a', 'a@example.com'), (b_path, 'user-b', 'b@example.com')):
        con = sqlite3.connect(path)
        con.execute('INSERT INTO users (id, name, email) VALUES (?, ?, ?)', (uid, 'Ama', email))
        con.commit()
        con.close()

    a_eng = Engine(str(a_path), 'aaaa', 'user-a')
    b_eng = Engine(str(b_path), 'bbbb', 'user-b')
    a_eng.setup()
    b_eng.setup()

    # Device A creates two chats with distinct historical timestamps.
    chat_older = str(uuid.uuid4())
    chat_newer = str(uuid.uuid4())
    con_a = sqlite3.connect(a_path)
    con_a.execute(
        'INSERT INTO sessions (id, user_id, agent_id, chat, datetime, created_at, updated_at) '
        'VALUES (?, ?, ?, ?, ?, ?, ?)',
        (chat_older, 'user-a', 'agent-1', '[{"role":"user","type":"text","content":"old"}]',
         'Tue Dec 22 2026 09:00:00', '2026-12-22T09:00:00', '2026-12-22T09:05:00.000000'),
    )
    con_a.execute(
        'INSERT INTO sessions (id, user_id, agent_id, chat, datetime, created_at, updated_at) '
        'VALUES (?, ?, ?, ?, ?, ?, ?)',
        (chat_newer, 'user-a', 'agent-1', '[{"role":"user","type":"text","content":"new"}]',
         'Thu Dec 24 2026 14:00:00', '2026-12-24T14:00:00', '2026-12-24T14:30:00.000000'),
    )
    con_a.commit()
    con_a.close()

    # Sync A -> B.
    for _ in range(2):
        a_eng.capture()
        b_eng.capture()
        entries = a_eng.entries_after(b_eng.vector(), limit=10_000)
        b_eng.apply(entries, upto=a_eng.vector())

    # Device B received sessions.updated_at intact (not NULL!).
    con_b = sqlite3.connect(b_path)
    con_b.row_factory = sqlite3.Row
    row_old = con_b.execute('SELECT updated_at FROM sessions WHERE id=?', (chat_older,)).fetchone()
    row_new = con_b.execute('SELECT updated_at FROM sessions WHERE id=?', (chat_newer,)).fetchone()
    assert row_old['updated_at'] == '2026-12-22T09:05:00.000000'
    assert row_new['updated_at'] == '2026-12-24T14:30:00.000000'

    # Also simulate two legacy-peer cases on Device B before reconcile_chats:
    # (a) A newly synced session with NULL sessions.updated_at and NO ChatIndex row yet
    #     must fall back to created_at/datetime, NEVER sync-arrival now().
    chat_null = str(uuid.uuid4())
    con_b.execute(
        'INSERT INTO sessions (id, user_id, agent_id, chat, datetime, created_at, updated_at) '
        'VALUES (?, ?, ?, ?, ?, ?, NULL)',
        (chat_null, 'user-b', 'agent-1', '[{"role":"user","type":"text","content":"legacy"}]',
         'Mon Dec 21 2026 08:00:00', '2026-12-21T08:00:00'),
    )
    # (b) An existing session whose local sessions.updated_at is stale while ChatIndex.changed
    #     already synced a newer timestamp from another device.
    chat_stale = str(uuid.uuid4())
    con_b.execute(
        'INSERT INTO sessions (id, user_id, agent_id, chat, datetime, created_at, updated_at) '
        'VALUES (?, ?, ?, ?, ?, ?, ?)',
        (chat_stale, 'user-b', 'agent-1', '[{"role":"user","type":"text","content":"active"}]',
         'Mon Dec 21 2026 10:00:00', '2026-12-21T10:00:00', '2026-12-21T10:00:00'),
    )
    con_b.execute(
        'INSERT INTO chat_indexes (id, session_id, user_id, kind, agent_id, title, changed) '
        'VALUES (?, ?, ?, ?, ?, ?, ?)',
        (str(uuid.uuid4()), chat_stale, 'user-b', 'agent', 'agent-1', 'active', '2026-12-25T07:00:00.000000Z'),
    )
    con_b.commit()
    con_b.close()

    await DBMS.initialize_async('sqlite', database=str(b_path))
    await reconcile_chats('user-b', [chat_older, chat_newer, chat_null, chat_stale], b_eng)

    idx_old = await ChatIndex.find_one({'session_id': chat_older})
    idx_new = await ChatIndex.find_one({'session_id': chat_newer})
    idx_null = await ChatIndex.find_one({'session_id': chat_null})
    idx_stale = await ChatIndex.find_one({'session_id': chat_stale})

    assert idx_old.changed == '2026-12-22T09:05:00.000000Z'
    assert idx_new.changed == '2026-12-24T14:30:00.000000Z'
    assert idx_null.changed == '2026-12-21T08:00:00.000000Z'
    assert idx_stale.changed == '2026-12-25T07:00:00.000000Z'


# ---------------------------------------------------------------------------
# 4. Metadata/background writes do NOT bump updated_at; message activity DOES
# ---------------------------------------------------------------------------


async def test_metadata_and_background_writes_do_not_bump_updated_at(tmp_path, monkeypatch):
    from cognitrix.api.routes import projects as project_routes
    from cognitrix.api.routes import sessions as session_routes
    from cognitrix.api.routes import team_chat as team_routes
    from cognitrix.projects import store as project_store
    from cognitrix.projects.models import Project
    from cognitrix.sessions import titles
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.index import ChatIndex
    from cognitrix.teams.base import Team

    await _initialize_routes_db(tmp_path)
    await Project.create_table_async()

    t_old = datetime(2026, 12, 20, 10, 0, 0)
    t_new = datetime(2026, 12, 24, 10, 0, 0)
    older = await _make_session(
        'user-1', 'agent-1',
        chat=_chat(('Plan weekly newsletter', 'Here is your 5-step plan.')),
        updated_at=t_old,
    )
    newer = await _make_session(
        'user-1', 'agent-1',
        chat=_chat(('Most recent chat', 'Sure.')),
        updated_at=t_new,
    )
    ctx = _ctx('user-1')
    old_id, new_id = str(older.id), str(newer.id)
    expected_old = '2026-12-20T10:00:00.000000Z'

    # Baseline order: newer first, older second.
    assert [c['id'] for c in await session_routes.all_chats(ctx)] == [new_id, old_id]

    # (a) Background auto-titling must NOT bump updated_at or jump older above newer.
    async def fake_llm(prompt, stream=False):
        return SimpleNamespace(llm_response='Newsletter launch plan', error=None)

    monkeypatch.setattr('cognitrix.sessions.side_questions._load_llm', lambda agent: fake_llm)
    monkeypatch.setattr('cognitrix.providers.side.side_llm', lambda llm: llm)
    written = await titles.write_title(older, SimpleNamespace(id='agent-1'))
    assert written == 'Newsletter launch plan'
    assert (await Session.get(old_id)).updated_at == t_old
    assert (await ChatIndex.find_one({'session_id': old_id})).changed == expected_old
    assert [c['id'] for c in await session_routes.all_chats(ctx)] == [new_id, old_id]

    # (b) Rename, pin, snooze, unsnooze, settle, reopen, archive, record-only must NOT bump updated_at.
    await session_routes.update_session(old_id, session_routes.SessionUpdate(title='Custom Name'), ctx)
    await session_routes.pin_session(old_id, session_routes.SessionPin(pinned=True), ctx)
    await session_routes.snooze_session_route(old_id, session_routes.SessionSnooze(duration_minutes=60), ctx)
    await session_routes.unsnooze_session_route(old_id, ctx)
    await session_routes.settle_session_route(old_id, ctx)
    await session_routes.reopen_session_route(old_id, ctx)
    await session_routes.update_session(old_id, session_routes.SessionUpdate(archived=True), ctx)
    await session_routes.update_session(old_id, session_routes.SessionUpdate(archived=False), ctx)
    await session_routes.update_session(old_id, session_routes.SessionUpdate(record=True), ctx)
    assert (await Session.get(old_id)).updated_at == t_old
    assert (await ChatIndex.find_one({'session_id': old_id})).changed == expected_old

    # (c) Session choices (folders, runs_on, ran_on) must NOT bump updated_at.
    loaded_old = await Session.get(old_id)
    await loaded_old.set_folders([{'path': str(tmp_path), 'access': 'rw'}])
    await loaded_old.set_runs_on('dev-1')
    await loaded_old.set_ran_on({'kind': 'server', 'id': '', 'name': '', 'at': '2026-12-25T11:00:00Z'})
    assert (await Session.get(old_id)).updated_at == t_old
    assert (await ChatIndex.find_one({'session_id': old_id})).changed == expected_old

    # (d) Project move & project delete must NOT bump updated_at on moved/orphaned chats.
    project = await project_store.create('user-1', {'name': 'Work'})
    await project_routes.move_chat(old_id, project_routes.MoveBody(project_id=str(project.id)), ctx)
    assert (await Session.get(old_id)).updated_at == t_old
    assert (await ChatIndex.find_one({'session_id': old_id})).changed == expected_old

    await project_routes.delete_project(str(project.id), delete_chats=False, ctx=ctx)
    assert (await Session.get(old_id)).updated_at == t_old
    assert (await ChatIndex.find_one({'session_id': old_id})).changed == expected_old
    assert [c['id'] for c in await session_routes.all_chats(ctx)] == [new_id, old_id]

    # (e) Team chat metadata edits must NOT bump updated_at.
    team_chat = Session(
        team_id='team-1', user_id='user-1', group_chat=True,
        chat=[{'speaker_id': 'user', 'content': 'hello team'}],
        updated_at=t_old,
    )
    await team_chat.save()
    monkeypatch.setattr(
        Team, 'get',
        staticmethod(lambda tid: _async_val(SimpleNamespace(id='team-1', name='Team', owner_id='user-1', leader_id=None, assigned_agents=[]))),
    )
    user = SimpleNamespace(id='user-1', email='u@example.com')
    await team_routes.update_team_chat('team-1', str(team_chat.id), team_routes.TeamChatUpdate(title='Team Renamed'), user)
    await team_routes.pin_team_chat('team-1', str(team_chat.id), team_routes.TeamChatPin(pinned=True), user)
    await team_routes.settle_team_chat('team-1', str(team_chat.id), user)
    await team_routes.reopen_team_chat('team-1', str(team_chat.id), user)
    assert (await Session.get(str(team_chat.id))).updated_at == t_old
    assert (await ChatIndex.find_one({'session_id': str(team_chat.id)})).changed == expected_old

    # (f) Real message activity DOES bump updated_at and moves older to the top!
    active_old = await Session.get(old_id)
    active_old.update_history({'role': 'user', 'type': 'text', 'content': 'New turn message'})
    await active_old.save()
    refreshed = await Session.get(old_id)
    assert refreshed.updated_at > t_new
    idx_after = await ChatIndex.find_one({'session_id': old_id})
    assert UTC_MICRO_RE.match(idx_after.changed)
    assert [c['id'] for c in await session_routes.all_chats(ctx)][0] == old_id


async def test_imported_chat_preserves_historical_updated_at(tmp_path):
    from cognitrix.sessions import chat_import
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.index import ChatIndex

    await _initialize_routes_db(tmp_path)
    started = datetime(2025, 6, 15, 14, 30, 0, tzinfo=UTC)
    parsed = chat_import.Parsed(
        source='chatgpt',
        chats=[
            chat_import.ImportedChat(
                key='conv-1',
                title='Historical chat',
                messages=_chat(('Old question', 'Old answer')),
                started=started,
            ),
        ],
    )
    result = await chat_import.save_chats('user-1', 'agent-1', parsed, show=True)
    assert result['chats'] == 1
    sessions = await Session.find({'user_id': 'user-1'})
    assert len(sessions) == 1
    assert sessions[0].updated_at == datetime(2025, 6, 15, 14, 30, 0)
    idx = await ChatIndex.find_one({'session_id': str(sessions[0].id)})
    assert idx is not None
    assert idx.changed == '2025-06-15T14:30:00.000000Z'


# ---------------------------------------------------------------------------
# 5. Audit regression tests (P1/P2/P3 fixes)
# ---------------------------------------------------------------------------


async def _set_raw_session_updated_at(session_id: str, value: datetime | None) -> None:
    """Update ``sessions.updated_at`` directly across SQLite, PostgreSQL, MySQL, and MongoDB."""
    from cognitrix.sessions.base import Session

    db = Session._db()
    where = Session.normalise({'id': session_id}, 'params')
    data = {'updated_at': None} if value is None else Session._prepare_data({'updated_at': value})
    matched = await db.update_one(Session.table_name(), where, data)
    assert matched == 1


async def test_metadata_only_save_with_null_updated_at_preserves_chat_index_and_reconcile_advances(tmp_path):
    from odbms import DBMS

    from cognitrix.api.routes import sessions as session_routes
    from cognitrix.devices.chats import reconcile_chats
    from cognitrix.sessions import index as chat_index
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.index import ChatIndex

    await _initialize_routes_db(tmp_path)
    ctx = _ctx('user-1')
    session = await _make_session(
        'user-1',
        'agent-1',
        chat=[{'role': 'user', 'type': 'text', 'content': 'Legacy msg', 'timestamp': '2026-12-21T08:30:00Z'}],
        created_at=datetime(2026, 12, 21, 8, 0, 0),
        datetime='Mon Dec 21 2026 08:00:00',
    )
    sid = str(session.id)
    db = DBMS.Database
    await _set_raw_session_updated_at(sid, None)
    await db.update_one('chat_indexes', {'session_id': sid}, {'changed': '2026-12-21T08:00:00.000000Z'})

    # Metadata-only save (bump_updated_at=False) on a NULL updated_at row must
    # strictly preserve ChatIndex.changed and leave DB updated_at NULL.
    await session_routes.update_session(sid, session_routes.SessionUpdate(title='Renamed Legacy'), ctx)
    idx = await ChatIndex.find_one({'session_id': sid})
    assert idx is not None
    assert idx.changed == '2026-12-21T08:00:00.000000Z'
    raw_updated, _, has_raw = await chat_index._raw_timestamps(sid)
    assert has_raw is True
    assert raw_updated is None

    # Even when ChatIndex row is missing, bump_updated_at=False must resolve via
    # _raw_timestamps (message timestamp fallback), never stamping now().
    await ChatIndex.delete_many({'session_id': sid})
    loaded = await Session.get(sid)
    loaded.pinned = True
    await loaded.save(bump_updated_at=False)
    idx_recreated = await ChatIndex.find_one({'session_id': sid})
    assert idx_recreated is not None
    assert idx_recreated.changed == '2026-12-21T08:30:00.000000Z'

    # Strict vs monotonic preservation:
    # - Metadata-only update_one keeps existing ChatIndex.changed even if DB updated_at is newer.
    # - reconcile_chats advances monotonically when incoming > row.changed, and never regresses.
    await _set_raw_session_updated_at(sid, datetime(2026, 12, 24, 12, 0, 0))
    await Session.update_one({'id': sid}, {'title': 'Still Metadata'})
    assert (await ChatIndex.find_one({'session_id': sid})).changed == '2026-12-21T08:30:00.000000Z'

    await reconcile_chats('user-1', [sid])
    assert (await ChatIndex.find_one({'session_id': sid})).changed == '2026-12-24T12:00:00.000000Z'

    await _set_raw_session_updated_at(sid, datetime(2026, 12, 20, 0, 0, 0))
    await reconcile_chats('user-1', [sid])
    assert (await ChatIndex.find_one({'session_id': sid})).changed == '2026-12-24T12:00:00.000000Z'


async def test_team_chats_and_shared_with_me_fallback_when_updated_at_is_null(tmp_path, monkeypatch):
    from cognitrix.api.routes import chat_sharing as sharing_routes
    from cognitrix.api.routes import team_chat as team_routes
    from cognitrix.sessions import sharing
    from cognitrix.sessions.base import Session
    from cognitrix.teams.base import Team

    await _initialize_routes_db(tmp_path)
    await sharing.ChatShare.create_table_async()

    # Team chats: NULL updated_at falls back to last message timestamp -> created_at -> datetime.
    t_msg = Session(
        team_id='team-1', user_id='user-1', group_chat=True,
        chat=[{'speaker_id': 'user', 'content': 'from msg', 'timestamp': '2026-12-23T12:00:00Z'}],
        created_at=datetime(2026, 12, 20, 8, 0, 0),
    )
    await t_msg.save()
    t_created = Session(
        team_id='team-1', user_id='user-1', group_chat=True,
        chat=[{'speaker_id': 'user', 'content': 'no msg timestamp'}],
        created_at=datetime(2026, 12, 22, 8, 0, 0),
    )
    await t_created.save()
    t_explicit = Session(
        team_id='team-1', user_id='user-1', group_chat=True,
        chat=[{'speaker_id': 'user', 'content': 'newest'}],
        updated_at=datetime(2026, 12, 24, 15, 0, 0),
    )
    await t_explicit.save()
    await _set_raw_session_updated_at(str(t_msg.id), None)
    await _set_raw_session_updated_at(str(t_created.id), None)

    monkeypatch.setattr(
        Team, 'get',
        staticmethod(lambda tid: _async_val(SimpleNamespace(id='team-1', name='Team', owner_id='user-1', leader_id=None, assigned_agents=[]))),
    )
    user = SimpleNamespace(id='user-1', email='u@example.com')
    team_listing = await team_routes.list_team_chats('team-1', user)
    assert [c['id'] for c in team_listing['chats']] == [str(t_explicit.id), str(t_msg.id), str(t_created.id)]
    assert [c['updated_at'] for c in team_listing['chats']] == [
        '2026-12-24T15:00:00.000000Z',
        '2026-12-23T12:00:00.000000Z',
        '2026-12-22T08:00:00.000000Z',
    ]
    detail = await team_routes.get_team_chat('team-1', str(t_msg.id), user)
    assert detail['updated_at'] == '2026-12-23T12:00:00.000000Z'

    # Shared-with-me: NULL updated_at falls back to last message timestamp -> created_at -> datetime.
    sh_msg = await _owned_session(
        'user-2', 'agent-1',
        chat=[{'role': 'user', 'type': 'text', 'content': 'shared msg', 'timestamp': '2026-12-23T11:00:00Z'}],
        created_at=datetime(2026, 12, 20, 9, 0, 0),
    )
    sh_created = await _owned_session(
        'user-2', 'agent-1',
        chat=_chat(('Shared no ts', 'ok')),
        created_at=datetime(2026, 12, 21, 9, 0, 0),
    )
    sh_explicit = await _owned_session(
        'user-2', 'agent-1',
        chat=_chat(('Shared newest', 'ok')),
        updated_at=datetime(2026, 12, 24, 10, 0, 0),
    )
    await _set_raw_session_updated_at(str(sh_msg.id), None)
    await _set_raw_session_updated_at(str(sh_created.id), None)
    for s in (sh_msg, sh_created, sh_explicit):
        await sharing.ChatShare(session_id=str(s.id), owner_id='user-2', user_id='user-1', role='viewer').save()

    monkeypatch.setattr(sharing_routes, '_people', lambda: _async_val({'user-2': {'name': 'Ama'}}))
    monkeypatch.setattr(sharing_routes, '_agent_view', lambda aid: _async_val({'id': aid, 'name': 'Helper'}))
    shared = await sharing_routes.shared_with_me(_ctx('user-1'))
    assert [c['id'] for c in shared] == [str(sh_explicit.id), str(sh_msg.id), str(sh_created.id)]
    assert [c['updated_at'] for c in shared] == [
        '2026-12-24T10:00:00.000000Z',
        '2026-12-23T11:00:00.000000Z',
        '2026-12-21T09:00:00.000000Z',
    ]


async def test_sessions_by_agent_team_and_all_sessions_sort_newest_first(tmp_path):
    from cognitrix.api.routes import sessions as routes
    from tests.test_session_ownership_routes import _json_body

    await _initialize_routes_db(tmp_path)
    ctx = _ctx('user-1')

    s_old = await _owned_session(
        'user-1', 'agent-1', team_id='team-1',
        chat=_chat(('oldest', 'ok')),
        updated_at=datetime(2026, 12, 21, 10, 0, 0),
    )
    s_new = await _owned_session(
        'user-1', 'agent-1', team_id='team-1',
        chat=_chat(('newest', 'ok')),
        updated_at=datetime(2026, 12, 25, 10, 0, 5),
    )
    s_mid = await _owned_session(
        'user-1', 'agent-1', team_id='team-1',
        chat=_chat(('middle', 'ok')),
        updated_at=datetime(2026, 12, 23, 12, 0, 0),
    )
    expected = [str(s_new.id), str(s_mid.id), str(s_old.id)]

    by_agent = await routes.sessions_by_agent('agent-1', exclude_tasks=False, ctx=ctx)
    assert [c['id'] for c in by_agent] == expected

    by_team = await routes.sessions_by_team('team-1', ctx=ctx)
    assert [c['id'] for c in by_team] == expected

    all_rows = _json_body(await routes.get_all_sessions(ctx))
    assert [c['id'] for c in all_rows] == expected


async def test_rows_for_backfills_unhydrated_null_updated_at_from_session_messages(tmp_path):
    from cognitrix.sessions import index as chat_index
    from cognitrix.sessions.index import ChatIndex

    await _initialize_routes_db(tmp_path)
    s = await _make_session(
        'user-1',
        'agent-1',
        chat=[
            {'role': 'user', 'type': 'text', 'content': 'First', 'timestamp': '2026-12-22T09:00:00Z'},
            {'role': 'assistant', 'type': 'text', 'content': 'Second', 'timestamp': '2026-12-23T16:45:00Z'},
            {'role': 'assistant', 'type': 'text', 'content': 'Untimestamped trailing entry'},
        ],
        created_at=datetime(2026, 12, 20, 8, 0, 0),
        datetime='Sun Dec 20 2026 08:00:00',
    )
    sid = str(s.id)
    await _set_raw_session_updated_at(sid, None)
    await ChatIndex.delete_many({'session_id': sid})

    rows = await chat_index.rows_for('user-1', [sid])
    matching = [r for r in rows if r.session_id == sid]
    assert len(matching) == 1
    assert matching[0].changed == '2026-12-23T16:45:00.000000Z'


async def test_session_created_at_utc_chat_import_utc_and_helpers_unparseable_started_at(tmp_path):
    from cognitrix.api.routes import sessions as session_routes
    from cognitrix.sessions import chat_import
    from cognitrix.sessions.base import Session

    await _initialize_routes_db(tmp_path)

    # Session.created_at defaults to naive UTC and normalizes aware datetimes to naive UTC.
    before = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=2)
    fresh = Session(agent_id='agent-1', user_id='user-1')
    after = datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=2)
    assert fresh.created_at.tzinfo is None
    assert before <= fresh.created_at <= after
    aware_created = Session(
        agent_id='agent-1',
        user_id='user-1',
        created_at=datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone(timedelta(hours=2))),
    )
    assert aware_created.created_at == datetime(2026, 12, 25, 10, 0, 0)

    # chat_import normalizes non-UTC started timestamp once for both datetime and updated_at.
    started_plus_two = datetime(2025, 6, 15, 16, 30, 0, tzinfo=timezone(timedelta(hours=2)))
    parsed = chat_import.Parsed(
        source='chatgpt',
        chats=[
            chat_import.ImportedChat(
                key='conv-tz',
                title='TZ chat',
                messages=_chat(('Q', 'A')),
                started=started_plus_two,
            ),
        ],
    )
    await chat_import.save_chats('user-1', 'agent-1', parsed, show=True)
    imported = [s for s in await Session.find({'user_id': 'user-1'}) if s.imported_key == 'chatgpt:conv-tz']
    assert len(imported) == 1
    assert imported[0].datetime == 'Sun Jun 15 2025 14:30:00'
    assert imported[0].updated_at == datetime(2025, 6, 15, 14, 30, 0)

    # get_chat_helpers falls back to updated_at when started_at is non-empty but unparseable.
    parent = await _owned_session('user-1', 'agent-1', chat=_chat(('Parent', 'ok')))
    h_old = await _owned_session(
        'user-1', 'agent-2',
        chat=_chat(('Old helper', 'ok')),
        datetime='Wed Dec 23 2026 23:00:00',
        updated_at=datetime(2026, 12, 23, 23, 0, 0),
        started_by={'session_id': str(parent.id), 'agent_id': 'agent-1'},
    )
    h_unparseable = await _owned_session(
        'user-1', 'agent-2',
        chat=_chat(('Newer helper with bad started_at', 'ok')),
        datetime='not-a-timestamp',
        updated_at=datetime(2026, 12, 25, 12, 0, 0),
        started_by={'session_id': str(parent.id), 'agent_id': 'agent-1'},
    )
    helpers = (await session_routes.get_chat_helpers(str(parent.id), _ctx('user-1')))['helpers']
    assert [h['id'] for h in helpers] == [str(h_unparseable.id), str(h_old.id)]


@pytest.mark.sqlite_only
async def test_engine_apply_ignores_empty_string_session_updated_at(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema
    from cognitrix.devices.engine import Engine
    from cognitrix.models.user import User
    from cognitrix.sessions.base import Session

    db_path = tmp_path / 'sync-empty-ts.db'
    await DBMS.initialize_async('sqlite', database=str(db_path))
    await _ensure_schema()
    for model in (User, Session):
        await model.create_table_async()

    con = sqlite3.connect(db_path)
    con.execute('INSERT INTO users (id, name, email) VALUES (?, ?, ?)', ('user-a', 'Ama', 'a@example.com'))
    sid = str(uuid.uuid4())
    con.execute(
        'INSERT INTO sessions (id, user_id, agent_id, chat, datetime, created_at, updated_at) '
        'VALUES (?, ?, ?, ?, ?, ?, ?)',
        (sid, 'user-a', 'agent-1', '[]', 'Thu Dec 24 2026 14:00:00',
         '2026-12-24T14:00:00', '2026-12-24T14:30:00.000000'),
    )
    con.commit()
    con.close()

    eng = Engine(str(db_path), 'bbbb', 'user-a')
    eng.setup()
    eng.capture()
    eng.apply([
        {
            'o': 'aaaa',
            's': 1,
            'h': '999999999999900001aaaa',
            't': 'sessions',
            'r': sid,
            'b': {'updated_at': {'v': ''}},
        },
        {
            'o': 'aaaa',
            's': 2,
            'h': '999999999999900002aaaa',
            't': 'sessions',
            'r': sid,
            'b': {'updated_at': {'v': '   '}},
        },
    ])

    con = sqlite3.connect(db_path)
    row = con.execute('SELECT updated_at FROM sessions WHERE id=?', (sid,)).fetchone()
    con.close()
    assert row is not None
    assert row[0] == '2026-12-24T14:30:00.000000'
