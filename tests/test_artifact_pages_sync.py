"""Paired-device sync, collision-free storage, and privacy guards for Artifact
Pages, Versions, Comments, Page Data, and task-deliverable ProducedFiles.
"""
from __future__ import annotations

import json
import time
import uuid

import pytest
from test_device_sync import Device, sync, template  # noqa: F401 - fixtures

from cognitrix.devices.tables import RULES

pytestmark = pytest.mark.sqlite_only


def _session(d: Device, **extra) -> str:
    sid = str(uuid.uuid4())
    cols = {'id': sid, 'user_id': d.owner, 'chat': '[]', **extra}
    d.run(f'INSERT INTO sessions ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})', *cols.values())
    return sid


def _task(d: Device, **extra) -> str:
    tid = str(uuid.uuid4())
    cols = {'id': tid, 'owner_id': d.owner, 'title': 'Daily brief', **extra}
    d.run(f'INSERT INTO tasks ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})', *cols.values())
    return tid


def _page(d: Device, **extra) -> str:
    pid = str(uuid.uuid4())
    cols = {
        'id': pid,
        'owner_id': d.owner,
        'agent_id': '',
        'session_id': '',
        'task_id': '',
        'title': 'Weekly Report',
        'format': 'markdown',
        'version': 1,
        'head_version_id': '',
        'size_bytes': 12,
        'shared_with': '{}',
        'public': 0,
        'public_token': '',
        'share_version': 0,
        'share_version_id': '',
        'pinned': 0,
        'powers': '[]',
        'created': '2026-12-26 10:00:00',
        'updated': '2026-12-26 10:00:00',
        **extra,
    }
    d.run(f'INSERT INTO artifact_pages ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})', *cols.values())
    return pid


def _version(d: Device, page_id: str, number: int = 1, **extra) -> str:
    vid = str(uuid.uuid4())
    cols = {
        'id': vid,
        'page_id': page_id,
        'number': number,
        'size_bytes': 12,
        'sha256': f'sha-{vid[:8]}',
        'note': '',
        'agent_id': '',
        'session_id': '',
        'task_id': '',
        'run_id': '',
        'parent_version_id': '',
        'made_on': '',
        'created': '2026-12-26 10:00:00',
        **extra,
    }
    d.run(f'INSERT INTO artifact_versions ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})', *cols.values())
    return vid


def _comment(d: Device, page_id: str, author_id: str, body: str = 'Looks good', **extra) -> str:
    cid = str(uuid.uuid4())
    cols = {
        'id': cid,
        'page_id': page_id,
        'thread_id': '',
        'author_id': author_id,
        'author_name': 'Someone',
        'body': body,
        'anchor': '{}',
        'version': 1,
        'version_id': '',
        'sent_to_agent': 0,
        'resolved': 0,
        'created': '2026-12-26 10:01:00.000000',
        **extra,
    }
    d.run(f'INSERT INTO artifact_comments ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})', *cols.values())
    return cid


def _data(d: Device, page_id: str, user_id: str, key: str, value: str, **extra) -> str:
    did = str(uuid.uuid4())
    cols = {
        'id': did,
        'page_id': page_id,
        'user_id': user_id,
        'key': key,
        'value': value,
        'updated': '2026-12-26 10:02:00',
        **extra,
    }
    d.run(f'INSERT INTO artifact_data ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})', *cols.values())
    return did


def _produced(d: Device, **extra) -> str:
    fid = str(uuid.uuid4())
    cols = {
        'id': fid,
        'owner_id': d.owner,
        'session_id': '',
        'task_id': '',
        'name': 'brief.pdf',
        'path': '/work/brief.pdf',
        'source': 'sandbox',
        'mtime': 1.0,
        'size_bytes': 100,
        'shared': 0,
        'shown': 0,
        **extra,
    }
    d.run(f'INSERT INTO produced_files ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})', *cols.values())
    return fid


@pytest.fixture
def pair(tmp_path, template):  # noqa: F811
    return Device(tmp_path, template, 'aaaa', 'user-a'), Device(tmp_path, template, 'bbbb', 'user-b')


# ---------------------------------------------------------------------------
# 1. Two-device HLC sync & multi-parent gating


def test_two_device_hlc_sync_covers_chat_task_and_standalone_pages(pair):
    a, b = pair
    sid = _session(a)
    tid = _task(a)

    chat_pid = _page(a, session_id=sid, title='Chat Page')
    chat_vid = _version(a, chat_pid, 1, run_id='local-run-1')
    a.run('UPDATE artifact_pages SET head_version_id=? WHERE id=?', chat_vid, chat_pid)

    task_pid = _page(a, task_id=tid, title='Task Brief')
    task_vid = _version(a, task_pid, 1, task_id=tid, run_id='local-run-2')
    a.run('UPDATE artifact_pages SET head_version_id=? WHERE id=?', task_vid, task_pid)

    standalone_pid = _page(a, title='Standalone Sheet', format='sheet')
    standalone_vid = _version(a, standalone_pid, 1)
    a.run('UPDATE artifact_pages SET head_version_id=? WHERE id=?', standalone_vid, standalone_pid)

    sync(a, b)

    for pid, vid, title in (
        (chat_pid, chat_vid, 'Chat Page'),
        (task_pid, task_vid, 'Task Brief'),
        (standalone_pid, standalone_vid, 'Standalone Sheet'),
    ):
        row = b.one('SELECT * FROM artifact_pages WHERE id=?', pid)
        assert row is not None
        assert row['owner_id'] == 'user-b'
        assert row['title'] == title
        assert row['head_version_id'] == vid
        vrow = b.one('SELECT * FROM artifact_versions WHERE id=?', vid)
        assert vrow is not None
        assert vrow['made_on'] == 'aaaa'
        assert vrow['run_id'] in (None, '')
    # No echo back after sync settles.
    assert b.engine.capture() == []
    assert a.engine.capture() == []


def test_children_redirty_when_task_or_session_parent_becomes_syncable(pair):
    a, b = pair
    tid = str(uuid.uuid4())
    pid = _page(a, task_id=tid, title='Pending Task Page')
    vid = _version(a, pid, 1, task_id=tid)
    a.run('UPDATE artifact_pages SET head_version_id=? WHERE id=?', vid, pid)

    # Task doesn't exist yet: page and version must stay local.
    sync(a, b)
    assert b.one('SELECT id FROM artifact_pages WHERE id=?', pid) is None
    assert b.one('SELECT id FROM artifact_versions WHERE id=?', vid) is None

    # Creating the task re-dirties artifact_pages, which then re-dirties artifact_versions.
    a.run('INSERT INTO tasks (id, owner_id, title) VALUES (?, ?, ?)', tid, a.owner, 'Morning Brief')
    sync(a, b, rounds=4)
    assert b.one('SELECT title FROM artifact_pages WHERE id=?', pid)['title'] == 'Pending Task Page'
    assert b.one('SELECT made_on FROM artifact_versions WHERE id=?', vid)['made_on'] == 'aaaa'


def test_version_sha256_refresh_and_delete_record_dropped_copies(pair):
    a, b = pair
    pid = _page(a, title='Refreshable')
    vid = _version(a, pid, 1, sha256='aaa111')
    a.run('UPDATE artifact_pages SET head_version_id=? WHERE id=?', vid, pid)
    sync(a, b)
    b.engine.take_dropped()

    # Changing sha256 on an ArtifactVersion marks its local copy stale.
    a.run('UPDATE artifact_versions SET sha256=? WHERE id=?', 'bbb222', vid)
    sync(a, b)
    dropped = b.engine.take_dropped()
    assert [(t, r['id']) for t, r in dropped] == [('artifact_versions', vid)]

    # Deleting the page and version drops both copies on peer.
    a.run('DELETE FROM artifact_versions WHERE id=?', vid)
    a.run('DELETE FROM artifact_pages WHERE id=?', pid)
    sync(a, b)
    dropped = b.engine.take_dropped()
    assert {(t, r['id']) for t, r in dropped} == {('artifact_versions', vid), ('artifact_pages', pid)}


# ---------------------------------------------------------------------------
# 2. Offline concurrent sibling versions + atomic head convergence + storage


def test_offline_concurrent_sibling_versions_and_atomic_head_convergence(pair):
    a, b = pair
    pid = _page(a, title='Plan v1', format='markdown', version=1, size_bytes=10, updated='2026-12-26 10:00:00')
    v1 = _version(a, pid, 1, created='2026-12-26 10:00:00')
    a.run('UPDATE artifact_pages SET head_version_id=? WHERE id=?', v1, pid)
    sync(a, b)

    # Device A publishes v2 offline (earlier HLC), while Device A also pins the page.
    v2_a = _version(a, pid, 2, parent_version_id=v1, note='From A', size_bytes=200, created='2026-12-26 10:05:00')
    a.run(
        'UPDATE artifact_pages SET head_version_id=?, version=2, title=?, format=?, size_bytes=200, '
        'updated=?, task_id=?, pinned=1 WHERE id=?',
        v2_a, 'Plan v2 (A)', 'markdown', '2026-12-26 10:05:00', '', pid,
    )
    a.engine.capture()
    time.sleep(0.02)

    # Device B publishes sibling v2 offline (later HLC) with different head fields.
    tid = _task(b, title='Live Task')
    v2_b = _version(b, pid, 2, parent_version_id=v1, note='From B', size_bytes=350, created='2026-12-26 10:06:00')
    b.run(
        'UPDATE artifact_pages SET head_version_id=?, version=2, title=?, format=?, size_bytes=350, '
        'updated=?, task_id=? WHERE id=?',
        v2_b, 'Plan v2 (B)', 'html', '2026-12-26 10:06:00', tid, pid,
    )
    b.engine.capture()

    sync(a, b)

    # Both devices keep all 3 versions (v1 + both v2 siblings with distinct UUIDs).
    for d in (a, b):
        ver_ids = {r['id'] for r in d.run('SELECT id FROM artifact_versions WHERE page_id=?', pid).fetchall()}
        assert ver_ids == {v1, v2_a, v2_b}
        # Entire PAGE_HEAD atomic tuple converged to B's later HLC without tearing.
        head = d.one(
            'SELECT head_version_id, version, title, format, size_bytes, updated, task_id, pinned '
            'FROM artifact_pages WHERE id=?',
            pid,
        )
        assert (
            head['head_version_id'],
            head['version'],
            head['title'],
            head['format'],
            head['size_bytes'],
            head['updated'],
            head['task_id'],
        ) == (v2_b, 2, 'Plan v2 (B)', 'html', 350, '2026-12-26 10:06:00', tid)
        # Non-head column (pinned) edited concurrently on A is preserved.
        assert head['pinned'] == 1


async def test_collision_free_storage_fallback_ordering_pruning_and_save_edit(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.artifact_pages import comments, store
    from cognitrix.artifact_pages.models import ArtifactVersion
    from cognitrix.config import _ensure_schema, settings
    from cognitrix.devices import files as device_files
    from cognitrix.devices.engine import Engine

    db_file = str(tmp_path / 'store.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()
    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(device_files, 'this_device', lambda: 'dev-laptop')

    page, created = await store.publish(user_key='u1', title='Roadmap', content='<h1>v1</h1>', fmt='html')
    assert created and page.head_version_id
    v1_id = page.head_version_id
    assert store.version_source_path(str(page.id), v1_id).is_file()
    assert not store._version_file(str(page.id), 1).exists()

    v1_row = await ArtifactVersion.get(v1_id)
    assert v1_row.parent_version_id == '' and v1_row.made_on == 'dev-laptop'

    page, created = await store.publish(
        user_key='u1', title='Roadmap', content='<h1>v2</h1>', fmt='html', page_id=str(page.id),
    )
    assert not created and page.version == 2 and page.head_version_id != v1_id
    v2_id = page.head_version_id
    v2_row = await ArtifactVersion.get(v2_id)
    assert v2_row.parent_version_id == v1_id and v2_row.made_on == 'dev-laptop'

    # New comment records version_id = page.head_version_id.
    c = await comments.add(page, author_id='u1', author_name='Amos', body='Check v2')
    assert c.version_id == v2_id

    # Sibling concurrent v2 with identical number & created timestamp: deterministic (number, created, id) desc.
    sib = ArtifactVersion(
        page_id=str(page.id), number=2, size_bytes=13, sha256='sibsha', note='Sibling',
        parent_version_id=v1_id, made_on='dev-vps', created=v2_row.created,
    )
    await sib.save()
    store._write_source(str(page.id), str(sib.id), b'<h1>v2-sib</h1>')

    ordered = await store.versions(page)
    assert len(ordered) == 3
    assert [v.id for v in ordered] == sorted(
        [v1_id, v2_id, str(sib.id)],
        key=lambda vid: next((int(x.number), str(x.created or ''), str(x.id)) for x in ordered if str(x.id) == vid),
        reverse=True,
    )

    # read_source resolves by explicit version_id, head_version_id (latest), and matching ArtifactVersion.
    assert store.read_source(page, version_id=str(sib.id)) == '<h1>v2-sib</h1>'
    assert store.read_source(page) == '<h1>v2</h1>'
    assert store.read_source(page, 1) == '<h1>v1</h1>'

    # Legacy <number>.src fallback when <version_id>.src does not exist.
    store.version_source_path(str(page.id), v1_id).unlink()
    store._version_file(str(page.id), 1).write_text('<h1>v1-legacy</h1>', encoding='utf-8')
    assert store.read_source(page, 1) == '<h1>v1-legacy</h1>'
    assert store.read_source(page, version_id=v1_id) == '<h1>v1-legacy</h1>'

    # Pruning preserves head_version_id and share_version across both naming schemes.
    monkeypatch.setattr(store, 'MAX_VERSIONS_KEPT', 2)
    await store.set_sharing(page, share_version=1)
    page, _ = await store.publish(user_key='u1', title='Roadmap', content='<h1>v3</h1>', fmt='html', page_id=str(page.id))
    assert store.read_source(page) == '<h1>v3</h1>'
    assert store.read_source(page, 1) == '<h1>v1-legacy</h1>'
    # Older non-shared, non-head sibling beyond MAX_VERSIONS_KEPT was pruned.
    remaining_src = {p.name for p in store.page_dir(str(page.id)).glob('*.src')}
    assert f'{page.head_version_id}.src' in remaining_src
    assert '1.src' in remaining_src
    assert len(remaining_src) <= 3

    # save_edit() mints a new ArtifactVersion (never overwrites .src in place) once synced/exported.
    sheet, _ = await store.publish(
        user_key='u1', title='Tracker', fmt='sheet',
        content=json.dumps({'tabs': [{'name': 'S1', 'cells': {'A1': 'one'}}]}),
    )
    sheet_v1_id = sheet.head_version_id
    sheet_v2 = await store.save_edit(
        sheet, user_key='u1', name='Amos', base_version=1,
        content=json.dumps({'tabs': [{'name': 'S1', 'cells': {'A1': 'two'}}]}),
    )
    assert sheet_v2.version == 2 and sheet_v2.head_version_id != sheet_v1_id
    sheet_v2_id = sheet_v2.head_version_id
    v2_bytes_before = store.version_source_path(str(sheet.id), sheet_v2_id).read_bytes()

    # Even with this_device() off, once Engine.capture() exports sheet_v2, save_edit still mints v3.
    monkeypatch.setattr(device_files, 'this_device', lambda: '')
    await ArtifactVersion.update_one({'id': sheet_v2_id}, {'made_on': ''})
    eng = Engine(db_file, 'dev-laptop', 'u1')
    eng.setup()
    eng.capture()

    sheet_v3 = await store.save_edit(
        sheet_v2, user_key='u1', name='Amos', base_version=2,
        content=json.dumps({'tabs': [{'name': 'S1', 'cells': {'A1': 'three'}}]}),
    )
    assert sheet_v3.version == 3 and sheet_v3.head_version_id != sheet_v2_id
    # v2's immutable file bytes were never mutated in place.
    assert store.version_source_path(str(sheet.id), sheet_v2_id).read_bytes() == v2_bytes_before
    assert 'three' in store.read_source(sheet_v3)


# ---------------------------------------------------------------------------
# 3. Incognito / public-link cross-update block & privacy isolation


async def test_incognito_and_public_link_sessions_cannot_update_synced_page(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.artifact_pages import store
    from cognitrix.config import _ensure_schema, settings
    from cognitrix.sessions.base import Session

    db_file = str(tmp_path / 'privacy.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()
    monkeypatch.setattr(settings, 'workdir', tmp_path)

    normal = Session(user_id='u1', chat=[])
    await normal.save()
    incog = Session(user_id='u1', chat=[], incognito=True)
    await incog.save()
    pub_link = Session(user_id='u1', chat=[], public_link_id='link-1')
    await pub_link.save()
    visitor = Session(user_id='u1', chat=[], visitor_key='vis-1')
    await visitor.save()

    synced_page, _ = await store.publish(
        user_key='u1', title='Shared Plan', content='v1', fmt='markdown', session_id=str(normal.id),
    )
    standalone_page, _ = await store.publish(
        user_key='u1', title='Standalone', content='v1', fmt='markdown',
    )

    for private_session in (incog, pub_link, visitor):
        for target in (synced_page, standalone_page):
            with pytest.raises(store.PageError) as exc:
                await store.publish(
                    user_key='u1', title=target.title, content='leaked', fmt='markdown',
                    page_id=str(target.id), session_id=str(private_session.id),
                )
            assert exc.value.code == 'private_session' and exc.value.status == 403

    # An incognito session MAY create and update its own unsynced private page.
    own_incog, created = await store.publish(
        user_key='u1', title='Scratch', content='secret v1', fmt='markdown', session_id=str(incog.id),
    )
    assert created
    own_incog, created = await store.publish(
        user_key='u1', title='Scratch', content='secret v2', fmt='markdown',
        page_id=str(own_incog.id), session_id=str(incog.id),
    )
    assert not created and own_incog.version == 2


def test_incognito_and_public_link_pages_and_children_never_sync(pair):
    a, b = pair
    tid = _task(a)
    incog_sid = _session(a, incognito=1)
    pub_sid = _session(a, public_link_id='link-1', visitor_key='v1')

    # Even if task_id is also set, incognito session_id takes precedence and blocks sync.
    p_incog = _page(a, session_id=incog_sid, task_id=tid, title='Secret Page')
    v_incog = _version(a, p_incog, 1)
    c_incog = _comment(a, p_incog, a.owner, 'Secret comment')
    d_incog = _data(a, p_incog, '', 'k', '"secret"')

    p_pub = _page(a, session_id=pub_sid, title='Visitor Page')
    v_pub = _version(a, p_pub, 1)

    sync(a, b)

    assert b.one('SELECT COUNT(*) FROM artifact_pages WHERE id IN (?, ?)', p_incog, p_pub)[0] == 0
    assert b.one('SELECT COUNT(*) FROM artifact_versions WHERE id IN (?, ?)', v_incog, v_pub)[0] == 0
    assert b.one('SELECT COUNT(*) FROM artifact_comments WHERE id=?', c_incog)[0] == 0
    assert b.one('SELECT COUNT(*) FROM artifact_data WHERE id=?', d_incog)[0] == 0
    assert not a.engine.row_syncs('artifact_pages', p_incog)
    assert not a.engine.row_syncs('artifact_versions', v_incog)


# ---------------------------------------------------------------------------
# 4. Local-only columns & excluded tables isolation


def test_local_sharing_public_sent_to_agent_and_excluded_tables_stay_local(pair):
    a, b = pair
    assert 'artifact_consents' not in RULES
    assert 'artifact_result_claims' not in RULES
    assert 'artifact_files' not in RULES

    pid = _page(
        a,
        title='Private Sharing Test',
        shared_with=json.dumps({'*': 'view', 'kofi': 'edit'}),
        public=1,
        public_token='tok_' + 'x' * 24,
        share_version=1,
        share_version_id='ver-frozen-local',
    )
    vid = _version(a, pid, 1, run_id='run-local-99')
    cid = _comment(a, pid, a.owner, 'Wake agent', sent_to_agent=1, version_id=vid)

    a.run(
        'INSERT INTO artifact_consents (id, page_id, user_id, allowed, created) VALUES (?, ?, ?, ?, ?)',
        str(uuid.uuid4()), pid, a.owner, '["data","apps"]', '2026-12-26 10:00:00',
    )
    a.run(
        'INSERT INTO artifact_result_claims (id, run_id, task_id) VALUES (?, ?, ?)',
        str(uuid.uuid4()), 'run-1', 'task-1',
    )
    a.run(
        'INSERT INTO artifact_files (id, owner_id, path, name) VALUES (?, ?, ?, ?)',
        str(uuid.uuid4()), a.owner, '/home/amos/report.md', 'report.md',
    )

    sync(a, b)

    prow = b.one(
        'SELECT shared_with, public, public_token, share_version, share_version_id FROM artifact_pages WHERE id=?',
        pid,
    )
    assert prow['shared_with'] in (None, '', '{}')
    assert not prow['public']
    assert prow['public_token'] in (None, '')
    assert not prow['share_version']
    assert prow['share_version_id'] in (None, '')

    vrow = b.one('SELECT run_id FROM artifact_versions WHERE id=?', vid)
    assert vrow['run_id'] in (None, '')

    crow = b.one('SELECT sent_to_agent, version_id FROM artifact_comments WHERE id=?', cid)
    assert not crow['sent_to_agent']
    assert crow['version_id'] == vid

    assert b.one('SELECT COUNT(*) FROM artifact_consents')[0] == 0
    assert b.one('SELECT COUNT(*) FROM artifact_result_claims')[0] == 0
    assert b.one('SELECT COUNT(*) FROM artifact_files')[0] == 0


# ---------------------------------------------------------------------------
# 5. Comment author_id translation & starter-agent agent:<id> rewrite


def test_comment_author_principal_translation_and_agent_prefix_rewrite(pair):
    from cognitrix.agents.starter_team import RESEARCHER

    a, b = pair
    a.run("INSERT INTO users (id, name, email) VALUES ('kofi', 'Kofi', 'kofi@example.com')")

    on_a = a.add_agent('Researcher', RESEARCHER.render('Ama'))
    on_b = b.add_agent('Researcher', RESEARCHER.render('Ama Mensah'))
    keep = min(on_a, on_b)
    other = max(on_a, on_b)
    loser, winner = (a, b) if other == on_a else (b, a)

    # First, create a page and comments BEFORE starter agents merge (loser sends first).
    pid_early = _page(loser, agent_id=other, title='Early Agent Page')
    c_agent_early = _comment(loser, pid_early, f'agent:{other}', 'Early agent reply')
    c_owner = _comment(a, pid_early if loser is a else _page(a, title='Owner Comment Page'), a.owner, 'Owner note')
    pid_owner = a.one('SELECT page_id FROM artifact_comments WHERE id=?', c_owner)['page_id']
    c_kofi = _comment(a, pid_owner, 'kofi', 'Viewer Kofi note')

    loser.engine.capture()
    early_entries = [
        e for e in loser.engine.entries_after({}, limit=1000)
        if e['t'] in ('artifact_pages', 'artifact_comments')
    ]
    winner.engine.apply(early_entries)

    # Now merge everything including starter agents.
    a.engine.snapshot()
    b.engine.snapshot()
    sync(a, b, rounds=4)

    # Both devices rewrote agent:<other> -> agent:<keep> and page.agent_id -> keep.
    for d in (a, b):
        assert d.one('SELECT agent_id FROM artifact_pages WHERE id=?', pid_early)['agent_id'] == keep
        assert d.one('SELECT author_id FROM artifact_comments WHERE id=?', c_agent_early)['author_id'] == f'agent:{keep}'

    # A new agent comment arriving AFTER starter agents already merged also rewrites via _agent_ref.
    c_agent_late = str(uuid.uuid4())
    entry = {
        'o': loser.engine.me,
        's': 9999,
        'h': '999999999999900001' + loser.engine.me,
        't': 'artifact_comments',
        'r': c_agent_late,
        'b': {
            'page_id': {'v': pid_early},
            'author_id': {'v': f'agent:{other}'},
            'body': {'v': 'Late agent reply'},
        },
    }
    winner.engine.apply([entry])
    assert winner.one('SELECT author_id FROM artifact_comments WHERE id=?', c_agent_late)['author_id'] == f'agent:{keep}'

    # Human principals: owner translates via @me; another local user travels as @device:<origin>:<id>.
    assert b.one('SELECT author_id FROM artifact_comments WHERE id=?', c_owner)['author_id'] == 'user-b'
    assert b.one('SELECT author_id FROM artifact_comments WHERE id=?', c_kofi)['author_id'] == '@device:aaaa:kofi'

    # Round-tripping the foreign comment from B back to A (e.g. resolving thread on B) restores 'kofi' on A.
    b.run('UPDATE artifact_comments SET resolved=1 WHERE id=?', c_kofi)
    sync(a, b)
    row_a = a.one('SELECT author_id, resolved FROM artifact_comments WHERE id=?', c_kofi)
    assert (row_a['author_id'], row_a['resolved']) == ('kofi', 1)


# ---------------------------------------------------------------------------
# 6. Shared vs private ArtifactData (user_id == '' vs owner vs other local user)


def test_artifact_data_shared_private_dedup_and_other_user_isolation(pair):
    a, b = pair
    a.run("INSERT INTO users (id, name, email) VALUES ('kofi', 'Kofi', 'kofi@example.com')")

    pid = _page(a, title='Interactive Tracker', powers='["data"]')
    sync(a, b)

    # Both devices concurrently create the same shared KV key (user_id='') and owner private KV key.
    shared_a = _data(a, pid, '', 'theme', '"sunset"', updated='2026-12-26 10:00:00')
    mine_a = _data(a, pid, a.owner, 'filter', '"open"', updated='2026-12-26 10:00:00')
    kofi_a = _data(a, pid, 'kofi', 'filter', '"kofi-secret"', updated='2026-12-26 10:00:00')
    a.engine.capture()
    time.sleep(0.02)

    shared_b = _data(b, pid, '', 'theme', '"ocean"', updated='2026-12-26 10:05:00')
    mine_b = _data(b, pid, b.owner, 'filter', '"closed"', updated='2026-12-26 10:05:00')
    b.engine.capture()

    sync(a, b)

    # Shared KV deduplicated to ONE row per device with user_id='' and later value '"ocean"'.
    for d in (a, b):
        shared_rows = d.run(
            "SELECT id, user_id, value FROM artifact_data WHERE page_id=? AND key='theme'", pid,
        ).fetchall()
        assert len(shared_rows) == 1
        assert shared_rows[0]['id'] == min(shared_a, shared_b)
        assert shared_rows[0]['user_id'] == ''
        assert shared_rows[0]['value'] == '"ocean"'

    # Owner private KV deduplicated to ONE row per device with local owner user_id and later value '"closed"'.
    for d, expected_owner in ((a, 'user-a'), (b, 'user-b')):
        mine_rows = d.run(
            "SELECT id, user_id, value FROM artifact_data WHERE page_id=? AND key='filter' AND user_id != 'kofi'",
            pid,
        ).fetchall()
        assert len(mine_rows) == 1
        assert mine_rows[0]['id'] == min(mine_a, mine_b)
        assert mine_rows[0]['user_id'] == expected_owner
        assert mine_rows[0]['value'] == '"closed"'

    # Kofi's private KV never left Device A.
    assert b.one('SELECT id FROM artifact_data WHERE id=?', kofi_a) is None
    assert not a.engine.row_syncs('artifact_data', kofi_a)

    # A forged incoming entry trying to insert or overwrite another user's KV on Device A is rejected.
    forged_new = {
        'o': 'bbbb',
        's': 8888,
        'h': '999999999999900001bbbb',
        't': 'artifact_data',
        'r': 'forged-kv',
        'b': {'page_id': {'v': pid}, 'user_id': {'v': 'kofi'}, 'key': {'v': 'hijack'}, 'value': {'v': '"bad"'}},
    }
    forged_upd = {
        'o': 'bbbb',
        's': 8889,
        'h': '999999999999900002bbbb',
        't': 'artifact_data',
        'r': kofi_a,
        'b': {'value': {'v': '"tampered"'}},
    }
    a.engine.apply([forged_new, forged_upd])
    assert a.one("SELECT id FROM artifact_data WHERE id='forged-kv'") is None
    assert a.one('SELECT value FROM artifact_data WHERE id=?', kofi_a)['value'] == '"kofi-secret"'


# ---------------------------------------------------------------------------
# 7. Task deliverable ProducedFile gating & multi-user child write guard


def test_task_deliverable_produced_files_sync_only_when_shared_or_shown(pair):
    a, b = pair
    tid = _task(a)
    incog_sid = _session(a, incognito=1)

    clutter = _produced(a, task_id=tid, name='tmp-scratch.log', shared=0, shown=0)
    shared_deliv = _produced(a, task_id=tid, name='report.pdf', shared=1, shown=0)
    shown_deliv = _produced(a, task_id=tid, name='chart.png', shared=0, shown=1)
    incog_with_task = _produced(a, session_id=incog_sid, task_id=tid, name='secret.pdf', shared=1, shown=1)
    orphan_shared = _produced(a, name='orphan.pdf', shared=1, shown=1)

    sync(a, b)

    assert b.one('SELECT id FROM produced_files WHERE id=?', clutter) is None
    assert b.one('SELECT id FROM produced_files WHERE id=?', incog_with_task) is None
    assert b.one('SELECT id FROM produced_files WHERE id=?', orphan_shared) is None

    for fid, expected_name in ((shared_deliv, 'report.pdf'), (shown_deliv, 'chart.png')):
        row = b.one('SELECT name, owner_id, made_on, path FROM produced_files WHERE id=?', fid)
        assert row is not None
        assert (row['name'], row['owner_id'], row['made_on']) == (expected_name, 'user-b', 'aaaa')
        assert row['path'] in (None, '')

    assert a.engine.row_syncs('produced_files', shared_deliv)
    assert a.engine.row_syncs('produced_files', shown_deliv)
    assert not a.engine.row_syncs('produced_files', clutter)
    assert not a.engine.row_syncs('produced_files', incog_with_task)

    # Promoting clutter to shared=1 later triggers sync cleanly.
    a.run('UPDATE produced_files SET shared=1 WHERE id=?', clutter)
    sync(a, b)
    assert b.one('SELECT name FROM produced_files WHERE id=?', clutter)['name'] == 'tmp-scratch.log'


def test_other_users_page_children_cannot_be_written_or_injected_from_peer(pair):
    a, b = pair
    a.run("INSERT INTO users (id, name, email) VALUES ('kofi', 'Kofi', 'kofi@example.com')")
    kofi_page = _page(a, owner_id='kofi', title='Kofi Private')
    kofi_ver = _version(a, kofi_page, 1, note='Original')
    kofi_comment = _comment(a, kofi_page, 'kofi', 'Original comment')
    sync(a, b)
    assert b.one('SELECT id FROM artifact_pages WHERE id=?', kofi_page) is None

    forged_entries = [
        {
            'o': 'bbbb', 's': 7001, 'h': '999999999999900001bbbb',
            't': 'artifact_versions', 'r': kofi_ver,
            'b': {'note': {'v': 'Hacked'}},
        },
        {
            'o': 'bbbb', 's': 7002, 'h': '999999999999900002bbbb',
            't': 'artifact_comments', 'r': kofi_comment,
            'b': {'del': True},
        },
        {
            'o': 'bbbb', 's': 7003, 'h': '999999999999900003bbbb',
            't': 'artifact_comments', 'r': 'injected-comment',
            'b': {'page_id': {'v': kofi_page}, 'author_id': {'v': '@me'}, 'body': {'v': 'Injected'}},
        },
    ]
    a.engine.apply(forged_entries)
    assert a.one('SELECT note FROM artifact_versions WHERE id=?', kofi_ver)['note'] == 'Original'
    assert a.one('SELECT body FROM artifact_comments WHERE id=?', kofi_comment)['body'] == 'Original comment'
    assert a.one("SELECT id FROM artifact_comments WHERE id='injected-comment'") is None


def test_drop_owned_removes_synced_pages_and_children_but_keeps_incognito(pair):
    a, _ = pair
    incog_sid = _session(a, incognito=1)
    kept_pid = _page(a, session_id=incog_sid, title='Incognito Page')
    kept_vid = _version(a, kept_pid, 1)

    dropped_pid = _page(a, title='Standalone Page')
    dropped_vid = _version(a, dropped_pid, 1)
    dropped_cid = _comment(a, dropped_pid, a.owner, 'Hi')
    dropped_did = _data(a, dropped_pid, '', 'k', '"v"')

    a.engine.drop_owned()
    assert a.one('SELECT id FROM artifact_pages WHERE id=?', kept_pid) is not None
    assert a.one('SELECT id FROM artifact_versions WHERE id=?', kept_vid) is not None
    assert a.one('SELECT id FROM artifact_pages WHERE id=?', dropped_pid) is None
    assert a.one('SELECT id FROM artifact_versions WHERE id=?', dropped_vid) is None
    assert a.one('SELECT id FROM artifact_comments WHERE id=?', dropped_cid) is None
    assert a.one('SELECT id FROM artifact_data WHERE id=?', dropped_did) is None


async def test_ensure_schema_adds_new_sync_columns_to_existing_tables(tmp_path):
    import sqlite3

    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    db_file = str(tmp_path / 'legacy.db')
    conn = sqlite3.connect(db_file)
    try:
        conn.execute(
            'CREATE TABLE artifact_pages (id TEXT PRIMARY KEY, owner_id TEXT, title TEXT, format TEXT, version INTEGER)'
        )
        conn.execute(
            'CREATE TABLE artifact_versions (id TEXT PRIMARY KEY, page_id TEXT, number INTEGER, sha256 TEXT)'
        )
        conn.execute(
            'CREATE TABLE artifact_comments (id TEXT PRIMARY KEY, page_id TEXT, author_id TEXT, body TEXT)'
        )
        conn.commit()
    finally:
        conn.close()

    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()

    conn = sqlite3.connect(db_file)
    try:
        page_cols = {r[1] for r in conn.execute('PRAGMA table_info(artifact_pages)')}
        ver_cols = {r[1] for r in conn.execute('PRAGMA table_info(artifact_versions)')}
        comment_cols = {r[1] for r in conn.execute('PRAGMA table_info(artifact_comments)')}
    finally:
        conn.close()

    assert {'head_version_id', 'share_version_id'} <= page_cols
    assert {'parent_version_id', 'made_on'} <= ver_cols
    assert 'version_id' in comment_cols


def test_peer_cannot_reparent_existing_synced_comment_onto_other_users_page(pair):
    a, b = pair
    other_user = 'u-other'
    a.run("INSERT INTO users (id, email, name) VALUES (?, 'other@example.com', 'Other')", other_user)

    # A owns page_a and syncs a comment on it to B; A also has another local user's private page_other.
    page_a = _page(a, title='Owner Page')
    cid = _comment(a, page_a, a.owner, 'Original comment')
    sync(a, b)
    assert b.one('SELECT page_id FROM artifact_comments WHERE id=?', cid)['page_id'] == page_a

    page_other = _page(a, owner_id=other_user, title='Other Private Page')

    # Compromised peer B sends an UPDATE trying to move its synced comment onto other_user's page.
    forged_update = {
        'o': b.engine.me,
        's': 999,
        'h': '9999999999999-0001-' + b.engine.me,
        't': 'artifact_comments',
        'r': cid,
        'b': {'page_id': {'v': page_other}, 'body': {'v': 'Injected'}},
    }
    a.engine.apply([forged_update])
    row = a.one('SELECT page_id, body FROM artifact_comments WHERE id=?', cid)
    assert row['page_id'] == page_a
    assert row['body'] == 'Original comment'


def test_c3_offline_standalone_rename_does_not_revert_newer_page_head(pair):
    from cognitrix.devices.tables import PAGE_HEAD

    assert 'title' not in PAGE_HEAD
    a, b = pair
    pid = _page(
        a, title='Original Title', format='markdown', version=1,
        size_bytes=10, updated='2026-12-26 10:00:00',
    )
    v1 = _version(a, pid, 1, created='2026-12-26 10:00:00')
    a.run('UPDATE artifact_pages SET head_version_id=? WHERE id=?', v1, pid)
    sync(a, b)

    # Device A publishes v2 offline (earlier HLC).
    v2 = _version(a, pid, 2, parent_version_id=v1, size_bytes=350, created='2026-12-26 10:05:00')
    a.run(
        'UPDATE artifact_pages SET head_version_id=?, version=2, format=?, size_bytes=350, '
        'updated=? WHERE id=?',
        v2, 'html', '2026-12-26 10:05:00', pid,
    )
    a.engine.capture()
    time.sleep(0.02)

    # Device B only renames the page offline (later HLC), mirroring PATCH /artifact-pages/{page_id}.
    b.run('UPDATE artifact_pages SET title=? WHERE id=?', 'Renamed Offline', pid)
    b.engine.capture()

    sync(a, b)

    # Both devices keep B's newer title AND A's newer head_version_id/version/format/size_bytes.
    for d in (a, b):
        row = d.one(
            'SELECT title, head_version_id, version, format, size_bytes, updated '
            'FROM artifact_pages WHERE id=?',
            pid,
        )
        assert row['title'] == 'Renamed Offline'
        assert (
            row['head_version_id'],
            row['version'],
            row['format'],
            row['size_bytes'],
            row['updated'],
        ) == (v2, 2, 'html', 350, '2026-12-26 10:05:00')


async def test_c2_read_source_never_falls_back_to_sibling_and_async_fetches_exact_target(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.artifact_pages import store
    from cognitrix.artifact_pages.models import ArtifactPage, ArtifactVersion
    from cognitrix.config import _ensure_schema, settings
    from cognitrix.devices import files as group_files

    db_file = str(tmp_path / 'c2.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()
    monkeypatch.setattr(settings, 'workdir', tmp_path)

    # Create a page with v1 + v2, plus siblings at BOTH v1 and v2.
    page, _ = await store.publish(user_key='u1', title='SyncDoc', content='v1-older', fmt='markdown')
    pid = str(page.id)
    v1_older_id = page.head_version_id

    v1_canon = ArtifactVersion(
        page_id=pid, number=1, size_bytes=8, sha256='a' * 64,
        note='v1 canon', made_on='dev-peer', created='2099-01-01 00:00:00',
    )
    await v1_canon.save()
    # Keep v1_older.src and legacy 1.src on disk, while v1_canon.src is MISSING locally.
    store._version_file(pid, 1).write_text('v1-legacy', encoding='utf-8')

    page, _ = await store.publish(user_key='u1', title='SyncDoc', content='v2-local-sibling', fmt='markdown', page_id=pid)
    v2_head = ArtifactVersion(
        page_id=pid, number=2, size_bytes=12, sha256='b' * 64,
        note='v2 winning head', made_on='dev-peer', created='2026-12-26 09:00:00',
    )
    await v2_head.save()
    # Point page.head_version_id to v2_head whose .src is missing locally, while sibling v2 .src and 2.src exist!
    await ArtifactPage.update_one({'id': pid}, {'head_version_id': str(v2_head.id)})
    page.head_version_id = str(v2_head.id)
    store._version_file(pid, 2).write_text('v2-legacy', encoding='utf-8')

    # Synchronous read_source MUST raise version_gone for both missing head and missing non-head canonical row.
    with pytest.raises(store.PageError) as exc_head:
        store.read_source(page)
    assert exc_head.value.code == 'version_gone'

    with pytest.raises(store.PageError) as exc_v1:
        store.read_source(page, 1)
    assert exc_v1.value.code == 'version_gone'

    # read_source_async resolves exact target version_id (head_version_id for head, candidates[0] for non-head).
    fetched_ids: list[str] = []

    async def fake_fetch(p, ver):
        fetched_ids.append(str(ver.id))
        body = 'v2-fetched-head' if str(ver.id) == str(v2_head.id) else 'v1-fetched-canon'
        store.version_source_path(str(p.id), str(ver.id)).write_text(body, encoding='utf-8')
        return True

    monkeypatch.setattr(group_files, 'fetch_page_version', fake_fetch)

    assert await store.read_source_async(page) == 'v2-fetched-head'
    assert fetched_ids == [str(v2_head.id)]

    assert await store.read_source_async(page, 1) == 'v1-fetched-canon'
    assert fetched_ids == [str(v2_head.id), str(v1_canon.id)]


async def test_s1_delete_page_cleans_up_syncpins_and_unreferenced_syncblobs(tmp_path, monkeypatch):
    import sqlite3

    from odbms import DBMS

    from cognitrix.artifact_pages import store
    from cognitrix.config import _ensure_schema, settings
    from cognitrix.devices import blobs

    db_file = str(tmp_path / 's1.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()
    monkeypatch.setattr(settings, 'workdir', tmp_path)

    # Page 1 has v1 (shared content with Page 2) + v2 (unique) + restored v3 (same unique sha as v2).
    shared_text = '<h1>Shared content</h1>'
    unique_text = '<h1>Unique to deleted page</h1>'
    p1, _ = await store.publish(user_key='u1', title='To Delete', content=shared_text, fmt='html')
    p1, _ = await store.publish(user_key='u1', title='To Delete', content=unique_text, fmt='html', page_id=str(p1.id))
    p1 = await store.restore(p1, 2, 'u1')
    p1_vers = await store.versions(p1)
    unique_sha = next(v.sha256 for v in p1_vers if v.number == 2)
    shared_sha = next(v.sha256 for v in p1_vers if v.number == 1)

    # Page 2 still references shared_text.
    p2, _ = await store.publish(user_key='u1', title='Surviving', content=shared_text, fmt='html')

    # Pin p1 offline so syncpins and syncblobs both hold entries for p1.
    blobs.set_pinned('artifact_pages', str(p1.id), True, owner_id='u1')
    assert blobs.is_pinned(ref_table='artifact_pages', ref_id=str(p1.id), owner_id='u1') is True

    await store.delete_page(p1)

    conn = sqlite3.connect(db_file)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM syncpins WHERE ref_table='artifact_pages' AND ref_id=?", (str(p1.id),),
        ).fetchone()[0] == 0
        assert conn.execute(
            'SELECT COUNT(*) FROM syncblobs WHERE sha256=?', (unique_sha,),
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM syncblobs WHERE ref_table='artifact_pages' AND ref_id=?", (str(p1.id),),
        ).fetchone()[0] == 0
        # Blob still referenced by surviving page p2 is preserved.
        assert conn.execute(
            'SELECT COUNT(*) FROM syncblobs WHERE sha256=?', (shared_sha,),
        ).fetchone()[0] == 1
    finally:
        conn.close()
    assert await store.get_page(str(p2.id)) is not None
