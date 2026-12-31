"""Regression tests for P0-1: chat tool-output deduplication, screenshot blob
externalization, safe synclog compaction, file_changes binary/size caps,
task_run_steps.runtime_snapshot deduplication, and SQLite PRAGMA/lock hardening.
"""
from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from odbms import DBMS

from cognitrix.config import SQLITE_BUSY_TIMEOUT_MS, settings
from cognitrix.db.sqlite_tuning import (
    apply_sqlite_pragmas,
    checkpoint_sqlite_wal,
    is_sqlite_locked_error,
    retry_sqlite_locked,
    retry_sqlite_locked_sync,
    tune_async_sqlite,
)


@pytest.fixture
async def isolated_db(tmp_path, monkeypatch):
    """Isolated SQLite database + workdir under tmp_path; never touches ~/.cognitrix."""
    workdir = tmp_path / 'workdir'
    workdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, 'workdir', workdir)

    db_path = tmp_path / 'test.db'
    await DBMS.initialize_async(
        'sqlite',
        database=str(db_path),
        busy_timeout=SQLITE_BUSY_TIMEOUT_MS,
        journal_mode='WAL',
    )
    await tune_async_sqlite(DBMS.Database)

    from cognitrix.file_changes.models import FileChange, FileReview
    from cognitrix.models.agent import Agent
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.index import ChatIndex
    from cognitrix.sessions.messages import SessionMessage
    from cognitrix.tasks.base import Task
    from cognitrix.tasks.run import TaskRun, TaskRunHead
    from cognitrix.tasks.step import TaskRunStep, TaskRuntimeBlob

    for model in (
        Agent,
        Session,
        SessionMessage,
        ChatIndex,
        FileChange,
        FileReview,
        Task,
        TaskRun,
        TaskRunHead,
        TaskRunStep,
        TaskRuntimeBlob,
    ):
        await model.create_table_async()

    try:
        yield db_path, workdir
    finally:
        await DBMS.disconnect_async()


# ---------------------------------------------------------------------------
# 1. sessions.chat / session_messages tool-output deduplication
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_tool_output_dedup_roundtrip_and_storage_savings(isolated_db):
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.messages import SessionMessage, paginate_messages

    big_text = 'line of tool output\n' * 600  # ~12 KB
    session = Session(
        user_id='u1',
        agent_id='a1',
        title='Tool Dedup Test',
        chat=[
            {'role': 'User', 'type': 'text', 'content': 'run tool'},
            {
                'role': 'tool',
                'tool_call_id': 'call-1',
                'content': big_text,
                'outcome': {
                    'status': 'success',
                    'text': big_text,
                    'artifacts': [],
                    'entities': [],
                    'warnings': [],
                    'error': None,
                },
            },
        ],
    )
    await session.save()

    # Stored row in session_messages must NOT duplicate outcome.text.
    raw_rows = await DBMS.Database.find(SessionMessage.table_name(), {'session_id': str(session.id)})
    tool_raw = next(r for r in raw_rows if r['role'] == 'tool')
    stored_payload = json.loads(tool_raw['payload']) if isinstance(tool_raw['payload'], str) else tool_raw['payload']
    assert stored_payload['content'] == big_text
    assert 'text' not in stored_payload['outcome']
    assert len(json.dumps(stored_payload)) < len(big_text) * 1.25

    # Read hydration restores outcome.text cleanly for both Session.get and paginate_messages.
    reloaded = await Session.get(session.id)
    assert reloaded is not None
    assert reloaded.chat[1]['content'] == big_text
    assert reloaded.chat[1]['outcome']['text'] == big_text
    assert reloaded.chat[1]['outcome']['status'] == 'success'

    page = await paginate_messages(str(session.id), limit=10)
    assert page['messages'][1]['outcome']['text'] == big_text


@pytest.mark.asyncio
async def test_tool_output_dedup_handles_truncated_and_distinct_and_legacy(isolated_db, monkeypatch):
    from cognitrix.agents import base as agents_base
    from cognitrix.sessions.blobs import compact_entry_for_storage, hydrate_entry

    monkeypatch.setattr(agents_base, 'tool_result_chars', lambda: 100)

    # Case 1: content was truncated from outcome.text -> drop duplicate untruncated text.
    raw_big = 'A' * 300
    truncated = agents_base._truncate_tool_result(raw_big)
    entry_trunc = {
        'role': 'tool',
        'tool_call_id': 'c1',
        'content': truncated,
        'outcome': {'status': 'success', 'text': raw_big},
    }
    compacted = compact_entry_for_storage(entry_trunc)
    assert 'text' not in compacted['outcome']
    assert entry_trunc['outcome']['text'] == raw_big  # never mutated caller dict
    hydrated = hydrate_entry(compacted)
    assert hydrated['outcome']['text'] == truncated

    # Case 2: distinct outcome.text stays distinct but still obeys tool_result_chars cap.
    entry_distinct = {
        'role': 'tool',
        'tool_call_id': 'c2',
        'content': 'short content',
        'outcome': {'status': 'success', 'text': 'B' * 250},
    }
    compacted_distinct = compact_entry_for_storage(entry_distinct)
    assert 'text' in compacted_distinct['outcome']
    assert compacted_distinct['outcome']['text'].startswith('B' * 100 + '\n[truncated ')
    assert hydrate_entry(compacted_distinct)['outcome']['text'] == compacted_distinct['outcome']['text']

    # Case 3: legacy row that still has both content & outcome.text hydrates unchanged.
    legacy = {'role': 'tool', 'tool_call_id': 'c3', 'content': 'hello', 'outcome': {'status': 'success', 'text': 'custom'}}
    assert hydrate_entry(legacy)['outcome']['text'] == 'custom'


@pytest.mark.asyncio
async def test_synced_session_inline_chat_compacts_without_chat_merge_duplication(isolated_db):
    from cognitrix.devices import chat_merge
    from cognitrix.sessions.base import Session

    chat_merge.set_active(True)
    try:
        text = 'synced tool result ' * 200
        session = Session(
            user_id='u1',
            agent_id='a1',
            title='Synced Chat',
            chat=[
                {'role': 'User', 'type': 'text', 'content': 'go'},
                {'role': 'tool', 'tool_call_id': 't1', 'content': text, 'outcome': {'status': 'success', 'text': text}},
            ],
        )
        await session.save()

        # Verify inline sessions.chat column is stored compacted.
        row = await DBMS.Database.find_one(
            Session.table_name(),
            Session.normalise({'id': str(session.id)}, 'params'),
        )
        assert row is not None
        inline = json.loads(row['chat']) if isinstance(row['chat'], str) else row['chat']
        assert 'text' not in inline[1]['outcome']

        # Reload and save a new message: chat_merge must NOT duplicate the tool entry!
        loaded = await Session.get(session.id)
        assert loaded is not None
        assert len(loaded.chat) == 2
        loaded.chat.append({'role': 'assistant', 'type': 'text', 'content': 'done'})
        await loaded.save()

        reloaded = await Session.get(session.id)
        assert reloaded is not None
        assert len(reloaded.chat) == 3
        assert reloaded.chat[1]['outcome']['text'] == text
    finally:
        chat_merge.set_active(False)


# ---------------------------------------------------------------------------
# 2. Inline base64 screenshot blob externalization & lazy multimodal resolve
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_screenshot_base64_externalization_and_lazy_provider_resolution(isolated_db):
    from cognitrix.providers.base import LLM, LLMManager
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.blobs import (
        blob_root,
        externalize_data_uri,
        is_blob_ref,
        resolve_blob_uri,
    )
    from cognitrix.sessions.messages import SessionMessage

    raw_bytes = b'\x89PNG\r\n\x1a\n' + (b'P' * 6000)
    data_uri = 'data:image/png;base64,' + base64.b64encode(raw_bytes).decode('ascii')
    assert len(data_uri) > 4096

    # Content-addressed deduplication: externalizing twice yields same ref & 1 file.
    ref1 = externalize_data_uri(data_uri)
    ref2 = externalize_data_uri(data_uri)
    assert ref1 == ref2
    assert is_blob_ref(ref1)
    files = [p for p in blob_root().rglob('*') if p.is_file()]
    assert len(files) == 1

    # Save a session with raw inline data URI -> compacted to blob ref in DB.
    session = Session(
        user_id='u1',
        agent_id='a1',
        title='Shots',
        chat=[
            {'role': 'User', 'type': 'text', 'content': 'look'},
            {'role': 'User', 'type': 'screenshot', 'content': data_uri},
        ],
    )
    await session.save()

    raw_rows = await DBMS.Database.find(SessionMessage.table_name(), {'session_id': str(session.id)})
    shot_row = next(r for r in raw_rows if r['entry_type'] == 'screenshot')
    shot_payload = json.loads(shot_row['payload']) if isinstance(shot_row['payload'], str) else shot_row['payload']
    assert shot_payload['content'] == ref1
    assert 'base64,' not in json.dumps(shot_payload)

    # Multimodal LLMManager.format_query resolves blob ref lazily to original data URI.
    llm = LLM(provider='openai', model='gpt-4o', api_key='test-key', is_multimodal=True)
    loaded = await Session.get(session.id)
    assert loaded is not None
    formatted = LLMManager.format_query(llm, loaded.chat)
    assert formatted[1]['content'][1]['image_url']['url'] == data_uri

    # Missing blob degrades cleanly instead of sending broken ref.
    files[0].unlink()
    formatted_missing = LLMManager.format_query(llm, loaded.chat)
    assert formatted_missing[1] == {'role': 'user', 'content': '[older screenshot removed]'}

    # Path traversal / malformed refs are rejected.
    assert not is_blob_ref('blob:sha256:../../outside/escape.png:image/png')
    assert resolve_blob_uri('blob:sha256:../../outside/escape.png:image/png') is None

    # Small URIs (< 4096 chars) stay inline untouched.
    tiny = 'data:image/png;base64,AAAA'
    assert externalize_data_uri(tiny) == tiny


# ---------------------------------------------------------------------------
# 3. Safe synclog compaction (write-side column strip + watermark coalescing)
# ---------------------------------------------------------------------------


def _init_sync_db(path, device_id: str, owner: str = 'u1'):
    from cognitrix.devices.engine import Engine

    conn = sqlite3.connect(str(path))
    conn.execute(
        'CREATE TABLE IF NOT EXISTS sessions '
        '(id TEXT PRIMARY KEY, user_id TEXT, agent_id TEXT, title TEXT, chat TEXT, '
        'incognito INTEGER, public_link_id TEXT, visitor_key TEXT, created_at TEXT, updated_at TEXT)'
    )
    conn.execute('CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY)')
    conn.execute('INSERT OR IGNORE INTO users (id) VALUES (?)', (owner,))
    conn.commit()
    conn.close()

    eng = Engine(str(path), device_id, owner)
    eng.setup()
    eng.put_device(device_id, name=device_id, added_at='2026-01-01 00:00:00')
    return eng


def test_synclog_column_pruning_collapses_repeated_full_chat_snapshots(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'workdir', tmp_path / 'work')
    db_a = tmp_path / 'a.db'
    eng_a = _init_sync_db(db_a, 'dev-a')

    # Create a session with metadata + initial chat, then mutate card 0 repeatedly
    # alongside periodic metadata updates (forcing full replacement snapshots with rs
    # alongside multi-column entries — the exact 139-snapshot production pattern).
    conn = sqlite3.connect(str(db_a))
    initial_payload = 'Y' * 700
    conn.execute(
        'INSERT INTO sessions (id, user_id, agent_id, title, chat) VALUES (?, ?, ?, ?, ?)',
        (
            's1',
            'u1',
            'a1',
            'Big Chat',
            json.dumps([{'role': 'tool', 'content': initial_payload, 'outcome': {'status': 'stopped', 'text': initial_payload}}]),
        ),
    )
    conn.commit()
    eng_a.capture()

    for i in range(1, 20):
        # Mutate index 0 in-place (forces rs replacement) and include duplicate outcome.text.
        payload = 'X' * 700 + f'-{i}'
        chat = [
            {'role': 'tool', 'tool_call_id': 'c1', 'content': payload, 'outcome': {'status': 'success', 'text': payload}},
            {'role': 'assistant', 'type': 'text', 'content': f'reply-{i}'},
        ]
        if i % 5 == 0:
            conn.execute('UPDATE sessions SET title=?, chat=? WHERE id=?', (f'Big Chat {i}', json.dumps(chat), 's1'))
        else:
            conn.execute('UPDATE sessions SET chat=? WHERE id=?', (json.dumps(chat), 's1'))
        conn.commit()
        eng_a.capture()
    conn.close()

    # Inspect synclog: superseded >512B chat snapshots are stripped immediately on write
    # even from multi-column entries, leaving only 1 copy of chat across the whole log,
    # and the surviving chat entry has outcome.text deduplicated.
    check = sqlite3.connect(str(db_a))
    rows = check.execute('SELECT seq, body FROM synclog WHERE tbl=? AND row_id=? ORDER BY seq', ('sessions', 's1')).fetchall()
    check.close()

    bodies = [json.loads(r[1]) for r in rows]
    chat_holders = [b for b in bodies if 'chat' in b]
    assert len(chat_holders) == 1
    assert 'chat' not in bodies[0]  # superseded chat snapshot stripped from metadata row
    assert bodies[0]['agent_id']['v'] == 'a1'
    last_chat = json.loads(chat_holders[0]['chat']['v'])
    assert 'text' not in last_chat[0]['outcome']  # tool output deduplicated in synclog too

    # A fresh peer joining with vector={} gets the full exact session (latest title + latest chat).
    db_b = tmp_path / 'b.db'
    eng_b = _init_sync_db(db_b, 'dev-b')
    eng_b.apply(eng_a.entries_after({}), upto=eng_a.vector())
    conn_b = sqlite3.connect(str(db_b))
    row_b = conn_b.execute('SELECT title, agent_id, chat FROM sessions WHERE id=?', ('s1',)).fetchone()
    conn_b.close()
    assert row_b[0] == 'Big Chat 15'
    assert row_b[1] == 'a1'
    assert json.loads(row_b[2])[1]['content'] == 'reply-19'


def test_synclog_compact_respects_offline_peer_watermark_and_coalesces_when_caught_up(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'workdir', tmp_path / 'work')
    db_a = tmp_path / 'a.db'
    eng_a = _init_sync_db(db_a, 'dev-a')
    eng_a.put_device('dev-b', name='dev-b', added_at='2026-01-01 00:00:01')
    eng_a.capture()

    conn = sqlite3.connect(str(db_a))
    msgs = [{'role': 'User', 'type': 'text', 'content': 'm0'}]
    conn.execute(
        'INSERT INTO sessions (id, user_id, agent_id, title, chat) VALUES (?, ?, ?, ?, ?)',
        ('s2', 'u1', 'a1', 'Append Chain', json.dumps(msgs)),
    )
    conn.commit()
    eng_a.capture()

    # Append 6 incremental messages -> 6 append entries in synclog.
    for i in range(1, 7):
        msgs.append({'role': 'assistant', 'type': 'text', 'content': f'm{i}'})
        conn.execute('UPDATE sessions SET chat=? WHERE id=?', (json.dumps(msgs), 's2'))
        conn.commit()
        eng_a.capture()
    conn.close()

    def _s2_count():
        c = sqlite3.connect(str(db_a))
        try:
            return c.execute('SELECT COUNT(*) FROM synclog WHERE tbl=? AND row_id=?', ('sessions', 's2')).fetchone()[0]
        finally:
            c.close()

    assert _s2_count() == 7  # 1 create + 6 appends

    # While dev-b is offline (has NOT acked), compact() must NOT delete unacked append chain!
    res_offline = eng_a.compact()
    assert res_offline['coalesced'] == 0
    assert _s2_count() == 7

    # dev-b catches up and acks dev-a's vector.
    db_b = tmp_path / 'b.db'
    eng_b = _init_sync_db(db_b, 'dev-b')
    eng_b.apply(eng_a.entries_after({}), upto=eng_a.vector())
    eng_a.record_peer_vector('dev-b', eng_b.vector())

    # Now compact() Pass 2 safely coalesces the 7 entries into 2 (metadata + 1 authoritative chat).
    res_caught_up = eng_a.compact()
    assert res_caught_up['coalesced'] == 1
    assert _s2_count() == 2

    # A brand-new third device dev-c joining with vector={} gets the complete 7-message chat with ZERO needs!
    db_c = tmp_path / 'c.db'
    eng_c = _init_sync_db(db_c, 'dev-c')
    _fresh, needs = eng_c.apply(eng_a.entries_after({}), upto=eng_a.vector())
    assert needs == []
    conn_c = sqlite3.connect(str(db_c))
    row_c = conn_c.execute('SELECT title, chat FROM sessions WHERE id=?', ('s2',)).fetchone()
    conn_c.close()
    assert row_c[0] == 'Append Chain'
    assert [m['content'] for m in json.loads(row_c[1])] == [f'm{i}' for i in range(7)]


# ---------------------------------------------------------------------------
# 4. file_changes binary & too_big protection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_file_changes_rejects_binary_and_clears_bodies_on_insert_and_update(isolated_db, tmp_path):
    from cognitrix.file_changes import record, snapshots, turns
    from cognitrix.file_changes.models import LOCAL, FileChange

    # record._whole_local_text detects binary NUL bytes instead of storing garbled UTF-8.
    bin_path = tmp_path / 'image.bin'
    bin_path.write_bytes(b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR')
    with pytest.raises(record.Unreadable, match='binary'):
        record._whole_local_text(record.Snapshot(str(bin_path), ''))

    # turns.keep strips before/after when inserting binary or too_big rows.
    snap = turns.TurnSnapshot(session_id='s1', user_id='u1', where=LOCAL, started='2026-01-01 00:00:00')
    await turns.keep(
        snap,
        [
            snapshots.Change(path='/tmp/a.png', before='stale\x00bin', after='new\x00bin', binary=True),
            snapshots.Change(path='/tmp/huge.log', before='B' * 5000, after='A' * 5000, too_big=True),
            snapshots.Change(path='/tmp/grow.txt', before='small before', after='small after'),
        ],
    )
    rows = {r.path: r for r in await FileChange.find({'session_id': 's1'})}
    assert rows['/tmp/a.png'].binary is True
    assert rows['/tmp/a.png'].before == '' and rows['/tmp/a.png'].after == ''
    assert rows['/tmp/huge.log'].too_big is True
    assert rows['/tmp/huge.log'].before == '' and rows['/tmp/huge.log'].after == ''
    assert rows['/tmp/grow.txt'].before == 'small before'

    # Updating an existing text row when it later becomes too_big strips oversized `after`
    # while preserving the already-captured small `before` body (H2).
    await turns.keep(
        snap,
        [snapshots.Change(path='/tmp/grow.txt', before='small before', after='X' * 500_000, too_big=True)],
    )
    updated = await FileChange.find_one({'session_id': 's1', 'path': '/tmp/grow.txt'})
    assert updated is not None
    assert updated.too_big is True
    assert updated.before == 'small before'
    assert updated.after == ''


@pytest.mark.asyncio
async def test_file_changes_undo_does_not_blank_after_temporary_oversized_or_binary_turn(isolated_db, tmp_path, monkeypatch):
    from cognitrix.file_changes import service as fc_service
    from cognitrix.file_changes import snapshots, turns
    from cognitrix.file_changes.models import LOCAL, FileChange
    from cognitrix.sessions.base import Session

    monkeypatch.setattr(settings, 'tools_root', tmp_path)
    root = tmp_path / 'proj'
    root.mkdir()
    doc = root / 'notes.txt'
    original = 'original important text\nline 2\n'
    doc.write_text(original, encoding='utf-8')

    sess = Session(
        id='sess-undo-h2',
        user_id='u1',
        agent_id='a1',
        folders=[{'path': str(root), 'name': 'proj', 'access': 'write'}],
    )
    snap = turns.TurnSnapshot(session_id=sess.id, user_id='u1', where=LOCAL, roots=[str(root)], started='2026-01-01 00:00:00')

    # Turn 1: small edit -> before is captured.
    doc.write_text('turn 1 edit\n', encoding='utf-8')
    await turns.keep(snap, [snapshots.Change(path=str(doc), before=original, after='turn 1 edit\n')])

    # Turn 2: temporarily grows >400k chars -> after stripped, before preserved, too_big=True.
    await turns.keep(snap, [snapshots.Change(path=str(doc), before=original, after='X' * 500_000, too_big=True)])
    mid = await FileChange.find_one({'session_id': sess.id, 'path': str(doc)})
    assert mid is not None and mid.too_big is True and mid.before == original and mid.after == ''

    # Turn 2b: temporarily binary -> before STILL preserved.
    await turns.keep(snap, [snapshots.Change(path=str(doc), before=original, after='bin\x00data', binary=True)])
    mid_bin = await FileChange.find_one({'session_id': sess.id, 'path': str(doc)})
    assert mid_bin is not None and mid_bin.binary is True and mid_bin.before == original and mid_bin.after == ''

    # Turn 3: shrinks back to small text -> Undo must restore `original`, NEVER blank the file!
    doc.write_text('turn 3 small text\n', encoding='utf-8')
    await turns.keep(snap, [snapshots.Change(path=str(doc), before=original, after='turn 3 small text\n')])
    after_t3 = await FileChange.find_one({'session_id': sess.id, 'path': str(doc)})
    assert after_t3 is not None and after_t3.too_big is False and after_t3.binary is False
    assert after_t3.before == original and after_t3.after == 'turn 3 small text\n'

    await fc_service.reject(sess, LOCAL, str(doc), None)
    assert doc.read_text(encoding='utf-8') == original

    # Sticky guard: if a pre-existing file was ALREADY binary/too_big on Turn 1 (so `before`
    # was never captured) and later becomes small text, binary/too_big stays sticky so Undo refuses
    # rather than blanking the file.
    sticky = root / 'was_binary.dat'
    sticky.write_text('now small text\n', encoding='utf-8')
    await turns.keep(snap, [snapshots.Change(path=str(sticky), before='raw\x00orig', after='raw\x00v2', binary=True)])
    await turns.keep(snap, [snapshots.Change(path=str(sticky), before='', after='now small text\n')])
    sticky_row = await FileChange.find_one({'session_id': sess.id, 'path': str(sticky)})
    assert sticky_row is not None and sticky_row.binary is True and sticky_row.before == ''
    with pytest.raises(fc_service.ChangeError) as exc_info:
        await fc_service.reject(sess, LOCAL, str(sticky), None)
    assert exc_info.value.code == 'too_big'
    assert sticky.read_text(encoding='utf-8') == 'now small text\n'


# ---------------------------------------------------------------------------
# 5. task_run_steps.runtime_snapshot deduplication & standing_state trim
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_run_step_runtime_snapshot_dedup_and_standing_state_strip(isolated_db):
    from cognitrix.models.agent import Agent
    from cognitrix.models.tool import Tool
    from cognitrix.providers.base import LLM
    from cognitrix.tasks.runtime import agent_policy, build_runtime_snapshot
    from cognitrix.tasks.step import TaskRunStep, TaskRuntimeBlob, hydrate_step_rows

    tools = [
        Tool(
            name=f'Tool {i}',
            description='Verbose tool description ' + ('D' * 600),
            parameters={
                'query': 'str',
                'limit': 'int',
                'filter_expr': 'str',
            },
        )
        for i in range(40)
    ]
    agent = Agent(
        id='agent-snap-1',
        name='Planner',
        system_prompt='You are {name}.',
        llm=LLM(provider='openai', model='gpt-4o', api_key='test-key', supports_tool_use=True),
        tools=tools,
        automation={
            'max_runs_per_day': 5,
            'standing_state': {'fingerprint': 'abc123', 'last_run_at': '2026-12-16 10:00:00'},
        },
    )

    # Mutable standing_state is stripped from agent_policy; real settings stay.
    pol = agent_policy(agent)
    assert pol['automation'] == {'max_runs_per_day': 5}

    snapshot = build_runtime_snapshot(agent, None)
    inline_size = len(json.dumps(snapshot.model_dump(mode='json')))
    assert inline_size > 25_000

    # Save two steps with the exact same tool set.
    s0 = TaskRunStep(run_id='run-1', task_id='t-1', step_index=0, title='Step 0', runtime_snapshot=snapshot)
    s1 = TaskRunStep(run_id='run-1', task_id='t-1', step_index=1, title='Step 1', runtime_snapshot=snapshot)
    await s0.save()
    await s1.save()

    # Only ONE shared blob row exists, and raw step JSON is dramatically smaller (>80% savings).
    blobs = await TaskRuntimeBlob.all()
    assert len(blobs) == 1

    raw_steps = await DBMS.Database.find(TaskRunStep.table_name(), {'run_id': 'run-1'})
    for raw in raw_steps:
        raw_snap = raw['runtime_snapshot']
        raw_str = raw_snap if isinstance(raw_snap, str) else json.dumps(raw_snap)
        assert '_tool_bundle_ref' in raw_str
        assert len(raw_str) < inline_size * 0.2

    # Lossless round-trip across get, find_one, find_many, insert_many, update_one, and hydrate_step_rows.
    s2, s3 = await TaskRunStep.insert_many([
        TaskRunStep(run_id='run-bulk', task_id='t-1', step_index=0, title='Bulk 0', runtime_snapshot=snapshot),
        TaskRunStep(run_id='run-bulk', task_id='t-1', step_index=1, title='Bulk 1', runtime_snapshot=snapshot),
    ])
    assert len(await TaskRuntimeBlob.all()) == 1
    assert (await TaskRunStep.get(s2.id)).runtime_snapshot == snapshot
    assert (await TaskRunStep.get(s3.id)).runtime_snapshot == snapshot
    s0.title = 'Step 0 Updated'
    await s0.save()
    await TaskRunStep.update_one({'id': s1.id}, {'runtime_snapshot': snapshot})

    got0 = await TaskRunStep.get(s0.id)
    found1 = await TaskRunStep.find_one({'run_id': 'run-1', 'step_index': 1})
    found_all = await TaskRunStep.find({'run_id': 'run-1'})
    hydrated = await hydrate_step_rows(raw_steps)

    assert got0 is not None and got0.title == 'Step 0 Updated' and got0.runtime_snapshot == snapshot
    assert found1 is not None and found1.runtime_snapshot == snapshot
    assert [r.runtime_snapshot for r in found_all] == [snapshot, snapshot]
    assert [r.runtime_snapshot for r in hydrated] == [snapshot, snapshot]

    # Legacy inline row (no _tool_bundle_ref) still loads cleanly.
    await DBMS.Database.insert_one(
        TaskRunStep.table_name(),
        TaskRunStep.normalise(
            {
                'id': 'legacy-step',
                'run_id': 'run-legacy',
                'task_id': 't-1',
                'step_index': 0,
                'title': 'Legacy',
                'runtime_snapshot': snapshot.model_dump(mode='json'),
                'status': 'pending',
                'attempts': 0,
                'dependencies': [],
            },
            'params',
        ),
    )
    legacy = await TaskRunStep.get('legacy-step')
    assert legacy is not None and legacy.runtime_snapshot == snapshot


# ---------------------------------------------------------------------------
# 6. SQLite PRAGMAs, WAL checkpoint, lock retry, and scheduler fail-closed check
# ---------------------------------------------------------------------------


@pytest.mark.sqlite_only
@pytest.mark.asyncio
async def test_sqlite_pragmas_checkpoint_and_lock_retries(isolated_db, tmp_path):
    db_path, _ = isolated_db

    # Verify odbms connection PRAGMAs.
    assert (await DBMS.Database.query('PRAGMA busy_timeout'))[0]['timeout'] == 30_000
    assert (await DBMS.Database.query('PRAGMA synchronous'))[0]['synchronous'] == 1  # NORMAL
    assert (await DBMS.Database.query('PRAGMA cache_size'))[0]['cache_size'] == -16_000
    assert (await DBMS.Database.query('PRAGMA temp_store'))[0]['temp_store'] == 2  # MEMORY
    assert (await DBMS.Database.query('PRAGMA wal_autocheckpoint'))[0]['wal_autocheckpoint'] == 1000

    # Verify raw sync connection PRAGMAs (Engine._conn).
    from cognitrix.devices.engine import Engine

    eng = Engine(str(db_path), 'dev-x', 'u1')
    conn = eng._conn()
    try:
        assert conn.execute('PRAGMA busy_timeout').fetchone()[0] == 30_000
        assert conn.execute('PRAGMA synchronous').fetchone()[0] == 1
        assert conn.execute('PRAGMA cache_size').fetchone()[0] == -16_000
        assert conn.execute('PRAGMA temp_store').fetchone()[0] == 2
        assert conn.execute('PRAGMA wal_autocheckpoint').fetchone()[0] == 1000
    finally:
        conn.close()

    # Verify passive WAL checkpoint works cleanly.
    cp = await checkpoint_sqlite_wal(mode='PASSIVE')
    assert cp is not None and len(cp) == 3

    # Verify retry_sqlite_locked recovers from transient locks and does not retry ValueError.
    assert is_sqlite_locked_error(sqlite3.OperationalError('database is locked'))
    assert not is_sqlite_locked_error(ValueError('bad value'))

    calls = 0

    async def flaky_async():
        nonlocal calls
        calls += 1
        if calls < 3:
            raise sqlite3.OperationalError('database is locked')
        return 'ok'

    assert await retry_sqlite_locked(flaky_async, attempts=4, base_delay=0.001, max_delay=0.005) == 'ok'
    assert calls == 3

    sync_calls = 0

    def flaky_sync():
        nonlocal sync_calls
        sync_calls += 1
        if sync_calls < 2:
            raise sqlite3.OperationalError('database is locked')
        return 'sync-ok'

    assert retry_sqlite_locked_sync(flaky_sync, attempts=3, base_delay=0.001, max_delay=0.005) == 'sync-ok'
    assert sync_calls == 2

    # apply_sqlite_pragmas works on standalone sqlite3 connections too.
    raw = sqlite3.connect(str(tmp_path / 'standalone.db'))
    try:
        apply_sqlite_pragmas(raw, enable_wal=True)
        assert raw.execute('PRAGMA synchronous').fetchone()[0] == 1
        assert raw.execute('PRAGMA journal_mode').fetchone()[0].lower() == 'wal'
    finally:
        raw.close()


@pytest.mark.asyncio
async def test_checkins_save_state_retries_and_scheduler_does_not_fail_open_on_lock(isolated_db, monkeypatch):
    from cognitrix.assistant import checkins
    from cognitrix.models.agent import Agent
    from cognitrix.providers.base import LLM
    from cognitrix.tasks import scheduler
    from cognitrix.tasks.base import Task

    # 1. checkins._save_state recovers from a transient SQLite lock error.
    agent = Agent(
        id='agent-lock-1',
        name='Main',
        system_prompt='sys',
        llm=LLM(provider='openai', model='gpt-4o', api_key='test-key'),
        automation={},
    )
    await agent.save()

    orig_update = Agent.update_one
    attempts = 0

    async def flaky_update(cond, data):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise sqlite3.OperationalError('database is locked')
        return await orig_update(cond, data)

    monkeypatch.setattr(Agent, 'update_one', flaky_update)
    await checkins._save_state(agent, {'fingerprint': 'fp-1'})
    assert attempts == 2
    reloaded = await Agent.find_one({'id': 'agent-lock-1'})
    assert reloaded is not None
    assert reloaded.automation['standing_state'] == {'fingerprint': 'fp-1'}

    # 2. scheduler._dispatch_claimed_task must NOT fail open when gate_checkin still raises database is locked.
    now = datetime.now(UTC).replace(tzinfo=None)
    due = (now - timedelta(seconds=10)).strftime(scheduler.FMT)
    task = Task(
        id='task-checkin-lock',
        title='Standing check-in',
        description='check',
        owner_id='u1',
        standing_agent_id='agent-lock-1',
        schedule_interval=600,
        schedule_enabled=True,
        next_run_at=due,
    )
    await task.save()

    async def always_locked(_task, _now):
        raise sqlite3.OperationalError('database is locked')

    enqueued = []

    async def fake_enqueue(*args, **kwargs):
        enqueued.append((args, kwargs))

    monkeypatch.setattr(checkins, 'gate_checkin', always_locked)
    import cognitrix.api.routes.tasks as tasks_routes

    monkeypatch.setattr(tasks_routes, '_enqueue_task_start', fake_enqueue)

    fired = await scheduler._dispatch_claimed_task(
        task,
        prev={'next_run_at': due, 'schedule_enabled': True},
        claim_cond={'id': task.id},
        now=now,
        pre_check_sem=asyncio.Semaphore(1),
    )
    assert fired == 0
    assert enqueued == []


# ---------------------------------------------------------------------------
# 7. Audit regression tests: M2, M3, M4, L2, L4
# ---------------------------------------------------------------------------


def test_synclog_compact_watermark_skip_batched_commits_and_pass2_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'workdir', tmp_path / 'work')
    db_a = tmp_path / 'a.db'
    eng_a = _init_sync_db(db_a, 'dev-a')

    # Populate 5 distinct sessions, each with a 4-message append chain (all caught up locally).
    conn = sqlite3.connect(str(db_a))
    for idx in range(5):
        sid = f'sess-batch-{idx}'
        msgs = [{'role': 'User', 'type': 'text', 'content': f's{idx}-m0'}]
        conn.execute(
            'INSERT INTO sessions (id, user_id, agent_id, title, chat) VALUES (?, ?, ?, ?, ?)',
            (sid, 'u1', 'a1', f'Batch {idx}', json.dumps(msgs)),
        )
        conn.commit()
        eng_a.capture()
        for m in range(1, 4):
            msgs.append({'role': 'assistant', 'type': 'text', 'content': f's{idx}-m{m}'})
            conn.execute('UPDATE sessions SET chat=? WHERE id=?', (json.dumps(msgs), sid))
            conn.commit()
            eng_a.capture()
    conn.close()

    # Pass 2 budget = 0.0 defers Pass 2 coalescing cleanly without corrupting state.
    res_budget0 = eng_a.compact(batch_size=2, pass2_time_budget_s=0.0)
    assert res_budget0['coalesced'] == 0

    # Subsequent compact() with normal budget commits in small batches (batch_size=2 -> 3 write tx batches for 5 groups).
    batch_calls: list[int] = []
    orig_apply_batch = eng_a._apply_compact_batch

    def tracked_batch(work):
        batch_calls.append(len(work))
        return orig_apply_batch(work)

    monkeypatch.setattr(eng_a, '_apply_compact_batch', tracked_batch)
    res_coalesce = eng_a.compact(batch_size=2, time_budget_s=5.0)
    assert res_coalesce['coalesced'] == 5
    assert len(batch_calls) == 3 and max(batch_calls) <= 2

    # Second compact() with no new entries and unchanged floors skips already-compacted groups completely!
    batch_calls.clear()
    res_idle = eng_a.compact(batch_size=2, time_budget_s=5.0)
    assert res_idle == {'stripped': 0, 'deleted': 0, 'coalesced': 0, 'groups_scanned': 0}
    assert batch_calls == []

    # Appending to ONE session after the watermark scans ONLY that 1 session (not the other 4).
    conn = sqlite3.connect(str(db_a))
    row = conn.execute('SELECT chat FROM sessions WHERE id=?', ('sess-batch-0',)).fetchone()
    updated_chat = json.loads(row[0]) + [{'role': 'assistant', 'type': 'text', 'content': 'extra'}]
    conn.execute('UPDATE sessions SET chat=? WHERE id=?', (json.dumps(updated_chat), 'sess-batch-0'))
    conn.commit()
    conn.close()
    eng_a.capture()

    res_one = eng_a.compact(batch_size=2, time_budget_s=5.0)
    assert res_one['groups_scanned'] == 1
    assert res_one['coalesced'] == 1


@pytest.mark.asyncio
async def test_session_messages_legacy_outcome_text_prefix_preserved_without_seq0_reset(isolated_db, tmp_path):
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.messages import (
        SessionMessage,
        entry_digest,
        paginate_messages,
        sync_messages,
    )

    sid = 'sess-legacy-m3'
    sess = Session(id=sid, user_id='u1', agent_id='a1', title='Legacy Chat')
    await sess.save()

    legacy_user = {'role': 'User', 'type': 'text', 'content': 'run tool'}
    legacy_tool = {
        'role': 'tool',
        'tool_call_id': 'call-legacy',
        'content': 'output body ' * 20,
        'outcome': {'status': 'success', 'text': 'output body ' * 20},
    }
    # Insert legacy uncompacted rows directly (storing outcome.text and its legacy digest).
    row0 = SessionMessage(
        session_id=sid, seq=0, role='User', entry_type='text', is_user_turn=True,
        payload=legacy_user, digest=entry_digest(legacy_user),
    )
    row1 = SessionMessage(
        session_id=sid, seq=1, role='tool', entry_type='', is_user_turn=False,
        payload=legacy_tool, digest=entry_digest(legacy_tool),
    )
    await SessionMessage.insert_many([row0, row1])

    before_page = await paginate_messages(sid, limit=10)
    before_version = before_page['history_version']
    before_rows = await SessionMessage.find({'session_id': sid}, sort='seq')
    orig_ids = [r.id for r in before_rows]
    orig_seq0_digest = before_rows[0].digest

    # Appending a new assistant message must match the legacy prefix (no rewrite, no seq0 nonce reset!).
    new_reply = {'role': 'assistant', 'type': 'text', 'content': 'done'}
    await sync_messages(sid, [legacy_user, legacy_tool, new_reply])

    after_rows = await SessionMessage.find({'session_id': sid}, sort='seq')
    assert len(after_rows) == 3
    assert [r.id for r in after_rows[:2]] == orig_ids
    assert after_rows[0].digest == orig_seq0_digest
    assert ':' not in after_rows[0].digest
    after_page = await paginate_messages(sid, limit=10)
    assert after_page['history_version'] == before_version


@pytest.mark.sqlite_only
@pytest.mark.asyncio
async def test_engine_sync_session_messages_preserves_legacy_outcome_text_prefix(isolated_db):
    from cognitrix.devices.engine import Engine
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.messages import SessionMessage, entry_digest, sync_messages

    sid = 'sess-legacy-m3-sync'
    sess = Session(id=sid, user_id='u1', agent_id='a1', title='Legacy Sync Chat')
    await sess.save()

    legacy_user = {'role': 'User', 'type': 'text', 'content': 'run tool'}
    legacy_tool = {
        'role': 'tool',
        'tool_call_id': 'call-legacy',
        'content': 'output body ' * 20,
        'outcome': {'status': 'success', 'text': 'output body ' * 20},
    }
    row0 = SessionMessage(
        session_id=sid, seq=0, role='User', entry_type='text', is_user_turn=True,
        payload=legacy_user, digest=entry_digest(legacy_user),
    )
    row1 = SessionMessage(
        session_id=sid, seq=1, role='tool', entry_type='', is_user_turn=False,
        payload=legacy_tool, digest=entry_digest(legacy_tool),
    )
    await SessionMessage.insert_many([row0, row1])
    before_rows = await SessionMessage.find({'session_id': sid}, sort='seq')
    orig_ids = [r.id for r in before_rows]
    orig_seq0_digest = before_rows[0].digest

    new_reply = {'role': 'assistant', 'type': 'text', 'content': 'done'}
    await sync_messages(sid, [legacy_user, legacy_tool, new_reply])

    # Verify Engine._sync_session_messages preserves legacy rows when an upgraded peer
    # sends an already-compacted chat list (omitting outcome.text).
    db_path, _ = isolated_db
    eng = Engine(str(db_path), 'dev-m3', 'u1')
    compacted_tool = {
        'role': 'tool',
        'tool_call_id': 'call-legacy',
        'content': 'output body ' * 20,
        'outcome': {'status': 'success'},
    }
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        eng._sync_session_messages(
            conn,
            sid,
            [legacy_user, compacted_tool, new_reply, {'role': 'User', 'type': 'text', 'content': 'next'}],
        )
        conn.commit()
        synced_rows = conn.execute(
            'SELECT id, seq, digest FROM session_messages WHERE session_id=? ORDER BY seq ASC',
            (sid,),
        ).fetchall()
    finally:
        conn.close()
    assert len(synced_rows) == 4
    assert [r['id'] for r in synced_rows[:2]] == orig_ids
    assert synced_rows[0]['digest'] == orig_seq0_digest


@pytest.mark.asyncio
async def test_missing_and_corrupt_blobs_warn_and_fallback_plus_bounded_cleanup(isolated_db, caplog):
    import logging
    import os

    from cognitrix.models.agent import Agent
    from cognitrix.models.tool import Tool
    from cognitrix.providers.base import LLM, LLMManager
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.blobs import (
        blob_root,
        externalize_data_uri,
        prune_chat_blobs,
        prune_unreferenced_chat_blobs,
    )
    from cognitrix.tasks.runtime import build_runtime_snapshot
    from cognitrix.tasks.step import (
        _BLOB_CACHE,
        TaskRunStep,
        TaskRuntimeBlob,
        hydrate_step_rows,
        prune_unreferenced_runtime_blobs,
    )

    caplog.set_level(logging.WARNING, logger='cognitrix.log')

    # 1. Missing chat screenshot blob ref logs a warning and falls back cleanly.
    missing_ref = 'blob:sha256:' + ('a' * 64) + ':image/png'
    llm = LLM(provider='openai', model='gpt-4o', api_key='test-key', is_multimodal=True)
    formatted = LLMManager.format_query(llm, [{'role': 'User', 'type': 'screenshot', 'content': missing_ref}])
    assert formatted == [{'role': 'user', 'content': '[older screenshot removed]'}]
    assert any('Missing chat image blob' in r.message for r in caplog.records)

    # 2. Missing & corrupt TaskRuntimeBlob rows log warnings and never crash get()/find_many()/hydrate_step_rows().
    agent = Agent(
        id='agent-m4',
        name='Runner',
        system_prompt='sys',
        llm=llm,
        tools=[Tool(name='Search', description='desc', parameters={'q': 'str'})],
    )
    snap = build_runtime_snapshot(agent, None)
    step = TaskRunStep(run_id='run-m4', task_id='t-m4', step_index=0, title='Step M4', runtime_snapshot=snap)
    await step.save()

    blobs = await TaskRuntimeBlob.all()
    assert len(blobs) == 1
    blob_id = blobs[0].id

    # 2a. Corrupt zlib payload -> logs warning, returns runtime_snapshot=None cleanly.
    await TaskRuntimeBlob.update_one({'id': blob_id}, {'payload': 'zlib:not-valid-base64!!!'})
    _BLOB_CACHE.clear()
    caplog.clear()
    got_corrupt = await TaskRunStep.get(step.id)
    assert got_corrupt is not None and got_corrupt.runtime_snapshot is None
    assert any('Corrupt task_runtime_blobs payload' in r.message for r in caplog.records)

    # 2b. Corrupt JSON payload -> logs warning, find_many + hydrate_step_rows do not crash.
    await TaskRuntimeBlob.update_one({'id': blob_id}, {'payload': '{not-json'})
    _BLOB_CACHE.clear()
    caplog.clear()
    found_corrupt = await TaskRunStep.find_many({'run_id': 'run-m4'})
    assert len(found_corrupt) == 1 and found_corrupt[0].runtime_snapshot is None
    raw_rows = await DBMS.Database.find(TaskRunStep.table_name(), {'run_id': 'run-m4'})
    hydrated_corrupt = await hydrate_step_rows(raw_rows)
    assert len(hydrated_corrupt) == 1 and hydrated_corrupt[0].runtime_snapshot is None
    assert any('Corrupt task_runtime_blobs payload' in r.message for r in caplog.records)

    # 2c. Missing TaskRuntimeBlob row -> logs warning, returns runtime_snapshot=None cleanly.
    await TaskRuntimeBlob.delete_many({'id': blob_id})
    _BLOB_CACHE.clear()
    caplog.clear()
    got_missing = await TaskRunStep.get(step.id)
    assert got_missing is not None and got_missing.runtime_snapshot is None
    assert any('Missing task_runtime_blobs row' in r.message for r in caplog.records)

    # 3. Bounded cleanup for chat-blobs: keeps referenced & young files, deletes old unreferenced up to max_delete.
    kept_uri = 'data:image/png;base64,' + base64.b64encode(b'\x89PNG\r\n\x1a\n' + b'K' * 5000).decode('ascii')
    orphan1_uri = 'data:image/png;base64,' + base64.b64encode(b'\x89PNG\r\n\x1a\n' + b'O' * 5000).decode('ascii')
    orphan2_uri = 'data:image/png;base64,' + base64.b64encode(b'\x89PNG\r\n\x1a\n' + b'P' * 5000).decode('ascii')
    young_uri = 'data:image/png;base64,' + base64.b64encode(b'\x89PNG\r\n\x1a\n' + b'Y' * 5000).decode('ascii')

    kept_ref = externalize_data_uri(kept_uri)
    orphan1_ref = externalize_data_uri(orphan1_uri)
    orphan2_ref = externalize_data_uri(orphan2_uri)
    young_ref = externalize_data_uri(young_uri)

    sess = Session(
        user_id='u1', agent_id='a1', title='Has Blob',
        chat=[{'role': 'User', 'type': 'screenshot', 'content': kept_ref}],
    )
    await sess.save()

    # Age the two orphan files and the kept file beyond min_age_seconds (keep young_ref fresh).
    old_ts = datetime.now(UTC).timestamp() - 7200
    for ref in (kept_ref, orphan1_ref, orphan2_ref):
        digest = ref.split(':')[2]
        p = blob_root() / digest[:2] / f'{digest}.png'
        os.utime(p, (old_ts, old_ts))

    kept_digest = kept_ref.split(':')[2]
    young_digest = young_ref.split(':')[2]
    if DBMS.Database.dbms == 'sqlite':
        res_cap1 = await prune_unreferenced_chat_blobs(min_age_seconds=3600.0, max_delete=1)
        assert res_cap1['deleted'] == 1
        res_cap2 = await prune_unreferenced_chat_blobs(min_age_seconds=3600.0, max_delete=10)
        assert res_cap2['deleted'] == 1
    else:
        # Non-SQLite DBs skip reference-scan blob deletion rather than pruning blindly.
        res_non_sqlite = await prune_unreferenced_chat_blobs(min_age_seconds=3600.0, max_delete=10)
        assert res_non_sqlite['deleted'] == 0
        res_cap1 = prune_chat_blobs(referenced_digests={kept_digest}, min_age_seconds=3600.0, max_delete=1)
        assert res_cap1['deleted'] == 1
        res_cap2 = prune_chat_blobs(referenced_digests={kept_digest}, min_age_seconds=3600.0, max_delete=10)
        assert res_cap2['deleted'] == 1
    # Kept (referenced) and young (unreferenced but < min_age) survive.
    assert (blob_root() / kept_digest[:2] / f'{kept_digest}.png').is_file()
    assert (blob_root() / young_digest[:2] / f'{young_digest}.png').is_file()

    # 4. Bounded cleanup for task_runtime_blobs: keeps referenced & young rows, prunes old orphans up to max_delete.
    active_step = TaskRunStep(run_id='run-keep', task_id='t-k', step_index=0, title='Keep', runtime_snapshot=snap)
    await active_step.save()
    old_created = datetime.now() - timedelta(hours=3)
    await TaskRuntimeBlob(id='1' * 64, payload='{}', created_at=old_created).save()
    await TaskRuntimeBlob(id='2' * 64, payload='{}', created_at=old_created).save()
    await TaskRuntimeBlob(id='3' * 64, payload='{}').save()  # young

    pruned1 = await prune_unreferenced_runtime_blobs(max_delete=1, min_age_seconds=3600.0)
    assert pruned1 == 1
    pruned2 = await prune_unreferenced_runtime_blobs(max_delete=10, min_age_seconds=3600.0)
    assert pruned2 == 1
    assert await TaskRuntimeBlob.get(blob_id) is not None  # referenced by active_step
    assert await TaskRuntimeBlob.get('3' * 64) is not None  # young (< min_age)
    assert await TaskRuntimeBlob.get('1' * 64) is None
    assert await TaskRuntimeBlob.get('2' * 64) is None


@pytest.mark.asyncio
async def test_new_synced_session_save_does_not_lose_concurrent_update_history(isolated_db, monkeypatch):
    from cognitrix.devices import chat_merge
    from cognitrix.sessions.base import Session

    chat_merge.set_active(True)
    try:
        sess = Session(
            user_id='u1',
            agent_id='a1',
            title='Concurrent Append',
            chat=[{'role': 'User', 'type': 'text', 'content': 'initial'}],
        )
        db = Session._db()
        orig_insert_one = db.insert_one
        injected = False

        async def racing_insert_one(table, data):
            nonlocal injected
            if table == Session.table_name() and not injected:
                injected = True
                # Simulate a concurrent coroutine appending to sess.chat while save() is awaiting DB I/O.
                sess.update_history({'role': 'User', 'type': 'steer', 'content': 'arrived-during-save'})
            return await orig_insert_one(table, data)

        monkeypatch.setattr(db, 'insert_one', racing_insert_one)
        await sess.save()

        assert injected is True
        assert len(sess.chat) == 2
        assert sess.chat[1]['content'] == 'arrived-during-save'
    finally:
        chat_merge.set_active(False)


@pytest.mark.asyncio
async def test_scheduler_lock_retry_respects_time_budget_and_emits_checkin_skip_metrics(isolated_db, monkeypatch, caplog):
    import logging

    from cognitrix.assistant import checkins
    from cognitrix.db import sqlite_tuning
    from cognitrix.tasks import scheduler
    from cognitrix.tasks.base import Task

    # 1. retry_sqlite_locked stops after 1 attempt when an attempt already exhausted max_total_seconds
    # (prevents stacking 4 x 30s SQLite busy_timeout stalls).
    clock = [100.0]
    monkeypatch.setattr(sqlite_tuning.time, 'monotonic', lambda: clock[0])
    attempts = 0

    async def slow_locked():
        nonlocal attempts
        attempts += 1
        clock[0] += 30.0  # simulated 30s SQLite busy_timeout wait
        raise sqlite3.OperationalError('database is locked')

    with pytest.raises(sqlite3.OperationalError, match='database is locked'):
        await retry_sqlite_locked(
            slow_locked,
            attempts=4,
            base_delay=0.05,
            max_total_seconds=sqlite_tuning.SCHEDULER_LOCK_RETRY_BUDGET_SECONDS,
        )
    assert attempts == 1

    # 2. Skipped recurring check-in due to DB lock emits a structured warning and increments metrics.
    caplog.set_level(logging.WARNING, logger='cognitrix.log')
    before_skips = scheduler.checkin_skip_metrics().get('sqlite_locked', 0)

    now = datetime.now(UTC).replace(tzinfo=None)
    due = (now - timedelta(seconds=10)).strftime(scheduler.FMT)
    task = Task(
        id='task-checkin-metrics',
        title='Recurring Check-in',
        description='check',
        owner_id='u1',
        standing_agent_id='agent-m',
        schedule_interval=600,
        schedule_enabled=True,
        next_run_at=due,
    )
    await task.save()

    async def always_locked(_task, _now):
        raise sqlite3.OperationalError('database is locked')

    monkeypatch.setattr(checkins, 'gate_checkin', always_locked)
    fired = await scheduler._dispatch_claimed_task(
        task,
        prev={'next_run_at': due, 'schedule_enabled': True},
        claim_cond={'id': task.id},
        now=now,
        pre_check_sem=asyncio.Semaphore(1),
    )
    assert fired == 0
    assert scheduler.checkin_skip_metrics().get('sqlite_locked', 0) == before_skips + 1
    matching = [
        r for r in caplog.records
        if getattr(r, 'event', None) == 'checkin_skipped'
        and getattr(r, 'task_id', None) == 'task-checkin-metrics'
        and getattr(r, 'reason', None) == 'sqlite_locked'
        and getattr(r, 'recurring', None) is True
    ]
    assert len(matching) == 1


# ---------------------------------------------------------------------------
# 8. Re-audit follow-up regression tests: M4 blobs, M2 Pass 2 cursor, L1 step
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_blob_prune_preserves_old_referenced_skips_unknown_and_refreshes_mtime(isolated_db, monkeypatch):
    import os

    from cognitrix.sessions import blobs as blobs_mod
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.blobs import (
        DEFAULT_BLOB_RETENTION_SECONDS,
        blob_root,
        externalize_data_uri,
        prune_chat_blobs,
        prune_unreferenced_chat_blobs,
    )

    ref_img_uri = 'data:image/png;base64,' + base64.b64encode(b'\x89PNG\r\n\x1a\n' + b'R' * 5000).decode('ascii')
    orphan_uri = 'data:image/png;base64,' + base64.b64encode(b'\x89PNG\r\n\x1a\n' + b'U' * 5000).decode('ascii')
    reused_uri = 'data:image/png;base64,' + base64.b64encode(b'\x89PNG\r\n\x1a\n' + b'M' * 5000).decode('ascii')

    ref_img = externalize_data_uri(ref_img_uri)
    orphan_ref = externalize_data_uri(orphan_uri)
    reused_ref = externalize_data_uri(reused_uri)

    # Save a chat referencing ref_img as a user 'image' entry.
    sess = Session(
        user_id='u1',
        agent_id='a1',
        title='Old Referenced Image',
        chat=[{'role': 'User', 'type': 'image', 'content': ref_img}],
    )
    await sess.save()

    def _path_for(ref: str):
        digest = ref.split(':')[2]
        return blob_root() / digest[:2] / f'{digest}.png'

    ref_path = _path_for(ref_img)
    orphan_path = _path_for(orphan_ref)
    reused_path = _path_for(reused_ref)

    # Age all three files past 30 days (45 days old).
    ancient_ts = datetime.now(UTC).timestamp() - (DEFAULT_BLOB_RETENTION_SECONDS + 15 * 24 * 3600)
    for p in (ref_path, orphan_path, reused_path):
        os.utime(p, (ancient_ts, ancient_ts))

    # (d) Reusing an already-existing blob refreshes its mtime so it does not age out.
    assert externalize_data_uri(reused_uri) == reused_ref
    assert reused_path.stat().st_mtime > ancient_ts + 3600

    # (c) When referenced_digests is None (e.g. non-SQLite DB), skip age-only deletion completely.
    res_none_direct = prune_chat_blobs(referenced_digests=None, min_age_seconds=3600.0)
    assert res_none_direct['deleted'] == 0
    assert ref_path.is_file() and orphan_path.is_file() and reused_path.is_file()

    async def _return_none():
        return None

    with monkeypatch.context() as mp:
        mp.setattr(blobs_mod, 'collect_referenced_chat_blob_digests', _return_none)
        res_none_async = await prune_unreferenced_chat_blobs(min_age_seconds=3600.0)
        assert res_none_async['deleted'] == 0
        assert ref_path.is_file() and orphan_path.is_file() and reused_path.is_file()

    # (a) Old (>30d) referenced blob is preserved; (b) old (>30d) unreferenced blob is pruned;
    # reused blob (recently refreshed mtime < min_age) is also preserved.
    if DBMS.Database.dbms == 'sqlite':
        res_prune = await prune_unreferenced_chat_blobs(min_age_seconds=3600.0)
        assert res_prune['deleted'] == 1
    else:
        res_non_sqlite = await prune_unreferenced_chat_blobs(min_age_seconds=3600.0)
        assert res_non_sqlite['deleted'] == 0
        assert ref_path.is_file() and orphan_path.is_file() and reused_path.is_file()
        res_prune = prune_chat_blobs(referenced_digests={ref_img.split(':')[2]}, min_age_seconds=3600.0)
        assert res_prune['deleted'] == 1
    assert ref_path.is_file()
    assert not orphan_path.is_file()
    assert reused_path.is_file()


def test_synclog_compact_pass2_cursor_advances_across_limit_and_budget(tmp_path, monkeypatch):
    from cognitrix.devices import engine as engine_mod

    monkeypatch.setattr(settings, 'workdir', tmp_path / 'work')
    db_a = tmp_path / 'a.db'
    eng_a = _init_sync_db(db_a, 'dev-a')
    eng_a.put_device('dev-b', name='dev-b', added_at='2026-01-01 00:00:01')
    eng_a.capture()

    # Create 7 distinct sessions, each with a 4-message append chain (28 synclog rows).
    conn = sqlite3.connect(str(db_a))
    session_ids = [f'sess-p2-{idx:02d}' for idx in range(7)]
    for sid in session_ids:
        msgs = [{'role': 'User', 'type': 'text', 'content': f'{sid}-m0'}]
        conn.execute(
            'INSERT INTO sessions (id, user_id, agent_id, title, chat) VALUES (?, ?, ?, ?, ?)',
            (sid, 'u1', 'a1', f'Title {sid}', json.dumps(msgs)),
        )
        conn.commit()
        eng_a.capture()
        for m in range(1, 4):
            msgs.append({'role': 'assistant', 'type': 'text', 'content': f'{sid}-m{m}'})
            conn.execute('UPDATE sessions SET chat=? WHERE id=?', (json.dumps(msgs), sid))
            conn.commit()
            eng_a.capture()
    conn.close()

    def _entry_counts() -> dict[str, int]:
        c = sqlite3.connect(str(db_a))
        try:
            return {
                sid: c.execute(
                    'SELECT COUNT(*) FROM synclog WHERE tbl=? AND row_id=?',
                    ('sessions', sid),
                ).fetchone()[0]
                for sid in session_ids
            }
        finally:
            c.close()

    def _pass2_floor() -> int:
        c = sqlite3.connect(str(db_a))
        try:
            row = c.execute("SELECT value FROM syncmeta WHERE key='compact_pass2_floors'").fetchone()
            return int(json.loads(row[0]).get('dev-a', 0)) if row and row[0] else 0
        finally:
            c.close()

    # Finish init while dev-b is still offline (so init_done=1, pass2_floors={'dev-a': 0}).
    assert eng_a.compact(max_groups=100)['coalesced'] == 0
    assert _pass2_floor() == 0
    assert all(cnt == 4 for cnt in _entry_counts().values())

    # dev-b catches up: now ALL 7 sessions fall into the new peer floor range (> max_groups=2).
    eng_a.record_peer_vector('dev-b', eng_a.vector())

    floors_seen: list[int] = []
    total_coalesced = 0
    runs = 0
    while runs < 10:
        res = eng_a.compact(max_groups=2, batch_size=2, time_budget_s=5.0)
        runs += 1
        total_coalesced += res['coalesced']
        floors_seen.append(_pass2_floor())
        if res['groups_scanned'] == 0:
            break

    # Monotonic cursor progress across batches: 4 working runs (2+2+2+1) + 1 idle check = 5 runs.
    assert total_coalesced == 7
    assert runs <= 6
    assert all(b >= a for a, b in zip(floors_seen, floors_seen[1:], strict=False))
    assert floors_seen[0] > 0 and floors_seen[1] > floors_seen[0]
    assert floors_seen[-1] == eng_a.vector()['dev-a']
    assert all(cnt == 2 for cnt in _entry_counts().values())

    # Second scenario: fresh DB where first-run init hits pass2_time_budget_s=0.0 AND subsequent
    # incremental Pass 2 runs hit a tight pass2_time_budget_s mid-batch -> still advances monotonically.
    db_c = tmp_path / 'c.db'
    eng_c = _init_sync_db(db_c, 'dev-c')
    conn_c = sqlite3.connect(str(db_c))
    c_ids = [f'sess-t-{idx:02d}' for idx in range(5)]
    for sid in c_ids:
        msgs = [{'role': 'User', 'type': 'text', 'content': f'{sid}-m0'}]
        conn_c.execute(
            'INSERT INTO sessions (id, user_id, agent_id, title, chat) VALUES (?, ?, ?, ?, ?)',
            (sid, 'u1', 'a1', f'Budget {sid}', json.dumps(msgs)),
        )
        conn_c.commit()
        eng_c.capture()
        for m in range(1, 4):
            msgs.append({'role': 'assistant', 'type': 'text', 'content': f'{sid}-m{m}'})
            conn_c.execute('UPDATE sessions SET chat=? WHERE id=?', (json.dumps(msgs), sid))
            conn_c.commit()
            eng_c.capture()
    conn_c.close()

    # First-run init across multiple runs (max_groups=2) with pass2_time_budget_s=0.0 defers Pass 2.
    assert eng_c.compact(max_groups=2, pass2_time_budget_s=0.0)['coalesced'] == 0
    assert eng_c.compact(max_groups=2, pass2_time_budget_s=0.0)['coalesced'] == 0
    assert eng_c.compact(max_groups=2, pass2_time_budget_s=0.0)['coalesced'] == 0

    # Now simulate Pass 2 hitting pass2_deadline after 2 outgoing materializations per run.
    clock = [100.0]
    orig_outgoing = eng_c._outgoing

    def slow_outgoing(conn, rule, col, row, *, materialize_chat=True):
        clock[0] += 0.6  # 2 calls = 1.2s > pass2_time_budget_s=1.0s
        return orig_outgoing(conn, rule, col, row, materialize_chat=materialize_chat)

    monkeypatch.setattr(engine_mod.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(eng_c, '_outgoing', slow_outgoing)

    r1 = eng_c.compact(max_groups=100, batch_size=10, time_budget_s=10.0, pass2_time_budget_s=1.0)
    r2 = eng_c.compact(max_groups=100, batch_size=10, time_budget_s=10.0, pass2_time_budget_s=1.0)
    r3 = eng_c.compact(max_groups=100, batch_size=10, time_budget_s=10.0, pass2_time_budget_s=1.0)
    r4 = eng_c.compact(max_groups=100, batch_size=10, time_budget_s=10.0, pass2_time_budget_s=1.0)

    assert [r1['coalesced'], r2['coalesced'], r3['coalesced'], r4['coalesced']] == [2, 2, 1, 0]
    assert r4['groups_scanned'] == 0
    # Verify earlier groups were NOT rescanned on r2/r3.
    assert r2['groups_scanned'] == 3
    assert r3['groups_scanned'] == 1


@pytest.mark.asyncio
async def test_task_run_step_insert_many_distinct_snapshots_and_out_of_order_prepare_data(isolated_db, monkeypatch):
    from cognitrix.db import Model as BaseModelCls
    from cognitrix.models.agent import Agent
    from cognitrix.models.tool import Tool
    from cognitrix.providers.base import LLM
    from cognitrix.tasks.runtime import build_runtime_snapshot
    from cognitrix.tasks.step import TaskRunStep, TaskRuntimeBlob

    llm = LLM(provider='openai', model='gpt-4o', api_key='test-key', supports_tool_use=True)
    agent_a = Agent(
        id='agent-l1-a',
        name='Alpha',
        system_prompt='You are Alpha.',
        llm=llm,
        tools=[Tool(name='AlphaSearch', description='Alpha tool ' + ('A' * 300), parameters={'q': 'str'})],
    )
    agent_b = Agent(
        id='agent-l1-b',
        name='Beta',
        system_prompt='You are Beta.',
        llm=llm,
        tools=[
            Tool(name='BetaRead', description='Beta tool 1 ' + ('B' * 300), parameters={'path': 'str'}),
            Tool(name='BetaWrite', description='Beta tool 2 ' + ('C' * 300), parameters={'body': 'str'}),
        ],
    )
    agent_c = Agent(
        id='agent-l1-c',
        name='Gamma',
        system_prompt='You are Gamma with same tools as Alpha.',
        llm=llm,
        tools=[Tool(name='AlphaSearch', description='Alpha tool ' + ('A' * 300), parameters={'q': 'str'})],
    )

    snap_a = build_runtime_snapshot(agent_a, None)
    snap_b = build_runtime_snapshot(agent_b, None)
    snap_c = build_runtime_snapshot(agent_c, None)

    # 1. Normal multi-row insert_many with distinct snapshots, shared tool bundle, and None snapshot.
    steps = [
        TaskRunStep(run_id='run-l1', task_id='t-l1', step_index=0, title='S0', runtime_snapshot=snap_a),
        TaskRunStep(run_id='run-l1', task_id='t-l1', step_index=1, title='S1', runtime_snapshot=None),
        TaskRunStep(run_id='run-l1', task_id='t-l1', step_index=2, title='S2', runtime_snapshot=snap_b),
        TaskRunStep(run_id='run-l1', task_id='t-l1', step_index=3, title='S3', runtime_snapshot=snap_c),
    ]
    inserted = await TaskRunStep.insert_many(steps)
    assert len(inserted) == 4
    # Two distinct tool bundles (Alpha/Gamma share one; Beta has its own).
    assert len(await TaskRuntimeBlob.all()) == 2

    loaded = await TaskRunStep.find_many({'run_id': 'run-l1'}, sort='step_index')
    assert [s.runtime_snapshot for s in loaded] == [snap_a, None, snap_b, snap_c]

    # 2. Simulate odbms calling _prepare_data in reversed AND repeated order during insert_many.
    orig_super_insert_many = BaseModelCls.insert_many.__func__

    async def reordered_super_insert_many(cls, items):
        instances = [item if isinstance(item, cls) else cls(**item) for item in items]
        for inst in instances:
            inst.compute_fields()
            inst.validate_fields()
            if inst.id is None and cls._text_ids():
                inst.id = cls._new_id()
        # Invoke _prepare_data repeatedly and in reverse order before preparing final rows.
        for inst in reversed(instances):
            cls._prepare_data(inst.model_dump())
            cls._prepare_data(inst.model_dump())
        rows_reversed = [cls._prepare_data(inst.model_dump()) for inst in reversed(instances)]
        rows = list(reversed(rows_reversed))
        ids = await cls._db().insert_many(cls.table_name(), rows)
        for inst, new_id in zip(instances, ids, strict=True):
            inst.id = new_id
        return instances

    monkeypatch.setattr(BaseModelCls, 'insert_many', classmethod(reordered_super_insert_many))

    reordered_steps = [
        TaskRunStep(run_id='run-l1-reord', task_id='t-l1', step_index=0, title='R0', runtime_snapshot=snap_a),
        TaskRunStep(run_id='run-l1-reord', task_id='t-l1', step_index=1, title='R1', runtime_snapshot=snap_b),
        TaskRunStep(run_id='run-l1-reord', task_id='t-l1', step_index=2, title='R2', runtime_snapshot=None),
        TaskRunStep(run_id='run-l1-reord', task_id='t-l1', step_index=3, title='R3', runtime_snapshot=snap_c),
    ]
    await TaskRunStep.insert_many(reordered_steps)

    # Raw stored rows must all be compacted with _tool_bundle_ref (except R2 which is None).
    raw_reord = await DBMS.Database.find(
        TaskRunStep.table_name(),
        {'run_id': 'run-l1-reord'},
        sort=TaskRunStep._sort('step_index'),
    )
    for idx, raw in enumerate(raw_reord):
        raw_snap = raw['runtime_snapshot']
        if idx == 2:
            assert raw_snap is None
        else:
            raw_str = raw_snap if isinstance(raw_snap, str) else json.dumps(raw_snap)
            assert '_tool_bundle_ref' in raw_str

    # Hydrated rows must match their exact respective snapshots (no cross-row attachment).
    loaded_reord = await TaskRunStep.find_many({'run_id': 'run-l1-reord'}, sort='step_index')
    assert [s.runtime_snapshot for s in loaded_reord] == [snap_a, snap_b, None, snap_c]
    # Restore original method cleanly via monkeypatch fixture teardown.
    assert orig_super_insert_many is not None
