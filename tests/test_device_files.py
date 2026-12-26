"""A chat's own files between a person's devices (cognitrix/devices/files.py)."""
from __future__ import annotations

import base64
import uuid
from types import SimpleNamespace

import pytest
from test_device_sync import _pair, _until, pair, sync, template, two  # noqa: F401 - fixtures

from cognitrix.devices import calls, files, turns
from cognitrix.devices import service as service_module

pytestmark = pytest.mark.sqlite_only


def _session(d, **extra) -> str:
    sid = str(uuid.uuid4())
    cols = {'id': sid, 'user_id': d.owner, 'chat': '[]', **extra}
    d.run(f'INSERT INTO sessions ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})', *cols.values())
    return sid


def _picture(d, session_id: str, **extra) -> str:
    aid = str(uuid.uuid4())
    cols = {'id': aid, 'session_id': session_id, 'user_id': d.owner, 'storage_key': f'{session_id}/{aid}.png',
            'thumbnail_storage_key': f'{session_id}/{aid}-thumbnail.webp', 'mime_type': 'image/png',
            'size_bytes': 1234, **extra}
    d.run(f'INSERT INTO artifacts ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})', *cols.values())
    return aid


def test_a_chats_pictures_go_where_the_chat_goes_without_their_thumbnails(pair):  # noqa: F811
    a, b = pair
    sid = _session(a)
    aid = _picture(a, sid)
    secret = _session(a, incognito=1)
    hidden = _picture(a, secret)
    run_picture = _picture(a, sid, run_id='run-1')
    sync(a, b)
    row = b.one('SELECT * FROM artifacts WHERE id=?', aid)
    assert row['user_id'] == 'user-b' and row['storage_key'] == f'{sid}/{aid}.png'
    assert row['thumbnail_storage_key'] is None  # each device makes its own
    # An incognito chat's pictures stay, like the chat; a task run's too.
    assert b.one('SELECT COUNT(*) FROM artifacts WHERE id IN (?, ?)', hidden, run_picture)[0] == 0


def test_a_picture_made_before_its_chat_was_saved_goes_once_the_chat_does(pair):  # noqa: F811
    a, b = pair
    sid = str(uuid.uuid4())
    aid = _picture(a, sid)
    sync(a, b)
    assert b.one('SELECT COUNT(*) FROM artifacts WHERE id=?', aid)[0] == 0
    a.run('INSERT INTO sessions (id, user_id, chat) VALUES (?, ?, ?)', sid, a.owner, '[]')
    sync(a, b)
    assert b.one('SELECT COUNT(*) FROM artifacts WHERE id=?', aid)[0] == 1


def test_a_file_an_agent_made_says_which_device_it_was_made_on(pair):  # noqa: F811
    a, b = pair
    sid = _session(a)
    fid = str(uuid.uuid4())
    a.run('INSERT INTO produced_files (id, owner_id, session_id, name, path, source, stored, storage_key, thumb_key) '
          'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)', fid, a.owner, sid, 'report.pdf', '/work/report.pdf', 'sandbox', 1,
          'u/f/file/report.pdf', 'u/f/thumb.jpg')
    sync(a, b)
    row = b.one('SELECT * FROM produced_files WHERE id=?', fid)
    assert row['name'] == 'report.pdf' and row['made_on'] == 'aaaa' and row['owner_id'] == 'user-b'
    # Each device keeps its own copy.
    assert not row['stored'] and not row['storage_key'] and not row['thumb_key']
    assert a.one('SELECT made_on FROM produced_files WHERE id=?', fid)[0] == 'aaaa'


def _file(d, session_id: str, **extra) -> str:
    fid = str(uuid.uuid4())
    cols = {'id': fid, 'owner_id': d.owner, 'session_id': session_id, 'name': 'report.pdf',
            'path': '/work/report.pdf', 'source': 'sandbox', 'mtime': 1.0, 'size_bytes': 10, **extra}
    d.run(f'INSERT INTO produced_files ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})', *cols.values())
    return fid


def test_a_task_runs_files_and_an_incognito_chats_stay_on_their_device(pair):  # noqa: F811
    a, b = pair
    task_file = _file(a, '', task_id='task-1')
    secret = _file(a, _session(a, incognito=1))
    shared = _file(a, _session(a))
    sync(a, b)
    assert b.one('SELECT COUNT(*) FROM produced_files WHERE id IN (?, ?)', task_file, secret)[0] == 0
    assert b.one('SELECT COUNT(*) FROM produced_files WHERE id=?', shared)[0] == 1
    # And they are never served by id.
    assert a.engine.row_syncs('produced_files', shared)
    assert not a.engine.row_syncs('produced_files', task_file) and not a.engine.row_syncs('produced_files', secret)


def test_a_files_path_stays_on_the_device_that_made_it(pair):  # noqa: F811
    a, b = pair
    fid = _file(a, _session(a))
    sync(a, b)
    assert b.one('SELECT path FROM produced_files WHERE id=?', fid)[0] in ('', None)
    assert files.is_elsewhere(SimpleNamespace(made_on='aaaa', path=''))
    assert not files.is_elsewhere(SimpleNamespace(made_on='aaaa', path='/work/report.pdf'))


async def test_a_file_made_elsewhere_is_never_read_from_the_same_path_here(monkeypatch):
    from cognitrix.produced_files import service as produced
    from cognitrix.produced_files.models import ProducedFile
    from cognitrix.produced_files.sources import SourceError

    row = SimpleNamespace(id='f1', name='report.pdf', stored=False, storage_key='', thumb_key='', info_json='',
                          made_on='laptop', path='', source='server', owner_id='u')

    async def get(file_id):
        return None

    monkeypatch.setattr(ProducedFile, 'get', staticmethod(get))
    monkeypatch.setattr(service_module, '_service', None)  # left the group
    with pytest.raises(SourceError, match='another device'):
        await produced.local_path(row)


def test_a_file_made_again_elsewhere_drops_the_copy_kept_here(pair):  # noqa: F811
    a, b = pair
    fid = _file(a, _session(a))
    sync(a, b)
    b.engine.take_dropped()
    b.run("UPDATE produced_files SET stored=1, storage_key='k/file/report.pdf', info_json='{}' WHERE id=?", fid)
    b.engine.capture()
    a.run('UPDATE produced_files SET mtime=2.0, size_bytes=20 WHERE id=?', fid)
    sync(a, b)
    row = b.one('SELECT * FROM produced_files WHERE id=?', fid)
    assert row['mtime'] == 2.0 and not row['stored'] and not row['storage_key'] and not row['info_json']
    dropped = b.engine.take_dropped()
    assert [(t, r['id'], r['storage_key']) for t, r in dropped] == [('produced_files', fid, 'k/file/report.pdf')]


async def test_deleting_a_picture_or_file_elsewhere_removes_the_copies_kept_here(pair, tmp_path, monkeypatch):  # noqa: F811
    from cognitrix import artifacts as artifact_store
    from cognitrix.produced_files import storage

    a, b = pair
    sid = _session(a)
    aid, fid = _picture(a, sid), _file(a, sid)
    sync(a, b)
    b.engine.take_dropped()
    root = tmp_path / 'pictures'
    monkeypatch.setattr(artifact_store, '_root', lambda: root)
    original = root / sid / f'{aid}.png'
    original.parent.mkdir(parents=True)
    original.write_bytes(b'png')
    removed = []
    monkeypatch.setattr(storage, 'remove_folder', lambda owner, file_id: removed.append((owner, file_id)))
    a.run('DELETE FROM artifacts WHERE id=?', aid)
    a.run('DELETE FROM produced_files WHERE id=?', fid)
    sync(a, b)
    await files.drop_copies(b.engine.take_dropped())
    assert not original.exists() and removed == [('user-b', fid)]


def _before_files_synced(dev):
    """Make a device's database look like one from the version before chat
    files synced: no triggers on those tables, never initialized."""
    for table in ('artifacts', 'produced_files'):
        name = ''.join(c for c in table if c.isalnum())
        for kind in ('ins', 'upd', 'del'):
            dev.run(f'DROP TRIGGER IF EXISTS sync_{kind}_{name}')
        dev.run('DELETE FROM syncmeta WHERE key=?', f'initialized:{table}')


def test_an_upgraded_device_sends_its_chats_older_pictures(pair, monkeypatch):  # noqa: F811
    from cognitrix.devices import tables

    a, b = pair
    _before_files_synced(a)
    for name in ('artifacts', 'produced_files'):
        monkeypatch.delitem(tables.RULES, name)  # the version before
    sid = _session(a)
    aid, fid = _picture(a, sid), _file(a, sid)
    sync(a, b)
    assert b.one('SELECT COUNT(*) FROM artifacts WHERE id=?', aid)[0] == 0
    monkeypatch.undo()
    a.engine.setup()  # the upgrade
    sync(a, b)
    assert b.one('SELECT COUNT(*) FROM artifacts WHERE id=?', aid)[0] == 1
    assert b.one('SELECT COUNT(*) FROM produced_files WHERE id=?', fid)[0] == 1


def test_an_upgraded_device_applies_what_it_acknowledged_before(pair, monkeypatch):  # noqa: F811
    from cognitrix.devices import tables

    a, b = pair
    sid = _session(a)
    aid = _picture(a, sid)
    a.engine.capture()
    entries = a.engine.entries_after(b.engine.vector(), limit=10_000)
    assert any(e['t'] == 'artifacts' for e in entries)
    saved = {name: tables.RULES.pop(name) for name in ('artifacts', 'produced_files')}  # b is the older version
    try:
        b.engine.apply(entries, upto=a.engine.vector())
    finally:
        tables.RULES.update(saved)
    assert b.one('SELECT COUNT(*) FROM artifacts WHERE id=?', aid)[0] == 0
    _before_files_synced(b)
    b.engine.setup()  # the upgrade
    assert b.one('SELECT user_id FROM artifacts WHERE id=?', aid)[0] == 'user-b'


async def test_serving_a_file_checks_its_chat_syncs(two, monkeypatch):  # noqa: F811
    from cognitrix.produced_files.models import ProducedFile

    a, b, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    secret = _file(a, _session(a, incognito=1))
    row = SimpleNamespace(id=secret, owner_id=sa.engine.owner, name='report.pdf')

    async def get(file_id):
        return row if file_id == secret else None

    monkeypatch.setattr(ProducedFile, 'get', staticmethod(get))
    monkeypatch.setattr(service_module, '_service', sb)
    with pytest.raises(calls.CallError, match='No such file'):
        await files.receive_bytes(sa.home.identity().id, 'produced_file', {'id': secret}, 1000)


async def test_an_empty_file_comes_over(two, tmp_path, monkeypatch):  # noqa: F811
    a, b, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    source = tmp_path / 'empty.txt'
    source.write_bytes(b'')

    async def serve(peer, args, send):
        return await files._send_file(source, send, 10)  # noqa: SLF001

    monkeypatch.setitem(calls.OPS, 'test_file', serve)
    monkeypatch.setattr(service_module, '_service', sa)
    dest = tmp_path / 'here' / 'empty.txt'
    assert await files._receive(sb.home.identity().id, 'test_file', {}, dest, 10) == 0  # noqa: SLF001
    assert dest.read_bytes() == b''


async def test_two_opens_of_one_file_copy_it_once(monkeypatch, tmp_path):
    import asyncio

    from cognitrix.produced_files import service as produced
    from cognitrix.produced_files.models import ProducedFile

    row = SimpleNamespace(id='f1', name='report.pdf', stored=False, storage_key='', thumb_key='', info_json='',
                          made_on='', path='/work/report.pdf', source='sandbox', owner_id='u')
    copies = []
    kept = tmp_path / 'report.pdf'

    async def copy_in(r):
        copies.append(r.id)
        await asyncio.sleep(0.05)
        kept.write_bytes(b'pdf')
        r.stored, r.storage_key = True, 'k'
        return kept

    async def get(file_id):
        return SimpleNamespace(**vars(row))

    monkeypatch.setattr(produced, '_copy_in', copy_in)
    monkeypatch.setattr(ProducedFile, 'get', staticmethod(get))
    monkeypatch.setattr(produced, '_stored_path', lambda r: kept if r.stored else None)
    first, second = await asyncio.gather(produced.local_path(row), produced.local_path(row))
    assert first == second == kept and copies == ['f1']


async def test_a_file_comes_over_in_pieces_and_is_kept_whole_or_not_at_all(two, tmp_path, monkeypatch):  # noqa: F811
    a, b, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    monkeypatch.setattr(service_module, '_service', sa)
    monkeypatch.setattr(files, 'CHUNK', 1000)
    source = tmp_path / 'video.mp4'
    source.write_bytes(bytes(range(256)) * 20)

    async def serve(peer, args, send):
        return await files._send_file(source, send, 10_000)  # noqa: SLF001

    monkeypatch.setitem(calls.OPS, 'test_file', serve)
    dest = tmp_path / 'here' / 'video.mp4'
    got = await files._receive(sb.home.identity().id, 'test_file', {}, dest, 10_000)  # noqa: SLF001
    assert got == 5120 and dest.read_bytes() == source.read_bytes()

    # Too big for what was asked: nothing is kept.
    other = tmp_path / 'here' / 'other.mp4'
    with pytest.raises(calls.CallError):
        await files._receive(sb.home.identity().id, 'test_file', {}, other, 2000)  # noqa: SLF001
    assert not other.exists() and not list((tmp_path / 'here').glob('.*part'))

    # Cut short: nothing is kept either.
    async def short(peer, args, send):
        await send({'d': base64.b64encode(b'abc').decode()})
        return {'size': 10}

    monkeypatch.setitem(calls.OPS, 'test_file', short)
    with pytest.raises(calls.CallError):
        await files._receive(sb.home.identity().id, 'test_file', {}, other, 2000)  # noqa: SLF001
    assert not other.exists()


async def test_files_made_elsewhere_are_fetched_from_their_device(two, monkeypatch):  # noqa: F811
    a, b, sa, sb = two
    await _pair(sa, sb)
    monkeypatch.setattr(service_module, '_service', sa)
    vps = sb.home.identity().id
    assert files.made_elsewhere(SimpleNamespace(made_on=vps)) == vps
    assert files.made_elsewhere(SimpleNamespace(made_on=sa.home.identity().id)) is None
    assert files.made_elsewhere(SimpleNamespace(made_on='')) is None
    # While serving a file to another device, never ask a third one.
    token = files._serving.set(True)  # noqa: SLF001
    try:
        assert files.made_elsewhere(SimpleNamespace(made_on=vps)) is None
    finally:
        files._serving.reset(token)  # noqa: SLF001
    # An offline device: the person is told where the file is.
    from cognitrix.produced_files.sources import SourceError

    # The link comes up a moment after pairing: wait for it, or it could
    # arrive after the pop and answer the fetch.
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    sa.channels.pop(vps, None)
    fetch = files.produced_fetcher(SimpleNamespace(id='f1', name='report.pdf'), vps)
    with pytest.raises(SourceError, match='VPS, which is offline'):
        await fetch(__import__('pathlib').Path('/tmp/never-written'))


async def test_attachments_are_fetched_in_pieces_by_the_device_they_were_offered_to(two, monkeypatch):  # noqa: F811
    a, b, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    monkeypatch.setattr(files, 'CHUNK', 4)
    laptop, vps = sa.home.identity().id, sb.home.identity().id
    beats = []

    async def beat():
        beats.append(True)

    with files.offer(vps, [b'remember the milk', b'']) as token:
        # The VPS (running the turn) asks the laptop (which sent it).
        monkeypatch.setattr(service_module, '_service', sb)
        got = await files.receive_bytes(laptop, 'attachment_file', {'token': token, 'index': 0}, 100, beat)
        assert got == b'remember the milk' and len(beats) == 5
        assert await files.receive_bytes(laptop, 'attachment_file', {'token': token, 'index': 1}, 100) == b''
        with pytest.raises(calls.CallError):  # more than it said
            await files.receive_bytes(laptop, 'attachment_file', {'token': token, 'index': 0}, 5)
        # Only the device it was offered to, only while offered.
        monkeypatch.setattr(service_module, '_service', sa)
        with pytest.raises(calls.CallError, match='no longer offered'):
            await files.receive_bytes(vps, 'attachment_file', {'token': token, 'index': 0}, 100)
    monkeypatch.setattr(service_module, '_service', sb)
    with pytest.raises(calls.CallError, match='no longer offered'):
        await files.receive_bytes(laptop, 'attachment_file', {'token': token, 'index': 0}, 100)


async def test_an_edit_source_that_isnt_there_is_refused():
    from cognitrix.media import MediaOwnership

    attached = turns._Attached(MediaOwnership(session_id='c', user_id='u', agent_id='a'))  # noqa: SLF001
    chat = SimpleNamespace(id='c', chat=[])
    with pytest.raises(calls.CallError, match='unavailable'):
        await attached.take('peer', 'u', chat, {'edit_source_image_index': 0}, None)
    with pytest.raises(calls.CallError, match='exactly one'):
        await attached.take('peer', 'u', chat, {'edit_source_image_index': 0, 'edit_source_artifact_id': 'x'}, None)
    with pytest.raises(calls.CallError, match='over the upload limits'):
        await attached.take('peer', 'u', chat, {'files': [{'name': 'a', 'size': 1 << 40}], 'files_token': 't'}, None)


def _chat_turn_fakes(monkeypatch, sb, settle_result=None):
    from unittest.mock import AsyncMock

    from cognitrix import session_ownership
    from cognitrix.agents import access
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session

    chat = SimpleNamespace(id='chat-1', user_id=sb.engine.owner, agent_id='agent-1', chat=[], incognito=False,
                           public_link_id=None, visitor_key=None, runs_on=None, turn_on=None, turn_at=None,
                           granted_access=None)
    seen = {'taken': [], 'settled': [], 'passed': {}}

    async def take(self, peer, owner, session, args, send):
        seen['taken'].append([f['name'] for f in args.get('files') or []])
        self.staged = object()

    async def settle(self):
        seen['settled'].append(True)
        return settle_result

    async def capabilities(self):
        return None

    class Run:
        running = False
        status = 'complete'
        stop = None
        events = [{'type': 'turn_complete', 'content': ''}]

        async def follow(self):
            yield self.events[-1]

    def run_in_background(owner, agent, session, text, **options):
        seen['passed'].update(options)
        return Run()

    monkeypatch.setattr(turns._Attached, 'take', take)  # noqa: SLF001
    monkeypatch.setattr(turns._Attached, 'settle', settle)  # noqa: SLF001
    monkeypatch.setattr(turns._Attached, 'capabilities', capabilities)  # noqa: SLF001
    monkeypatch.setattr(Session, 'get', AsyncMock(return_value=chat))
    monkeypatch.setattr(session_ownership, 'require_active_owned', AsyncMock())
    monkeypatch.setattr(access, 'find_visible_agent', AsyncMock(return_value=SimpleNamespace(id='agent-1', llm=None)))
    monkeypatch.setattr(agent_chats, 'run_in_background', run_in_background)
    monkeypatch.setattr(agent_chats, 'last_reply', lambda session: 'done')
    args = {'session_id': 'chat-1', 'agent_id': 'agent-1', 'history_revision': turns._history_revision(chat),  # noqa: SLF001
            'text': 'look', 'attended': True, 'caller_limit': '',
            'files': [{'name': 'a.png', 'mime': 'image/png', 'size': 4}], 'files_token': 't'}
    return seen, args


async def test_the_device_that_runs_it_takes_them_in_and_settles_before_answering(two, monkeypatch):  # noqa: F811
    from unittest.mock import AsyncMock

    a, b, sa, sb = two
    await _pair(sa, sb)
    monkeypatch.setattr(service_module, '_service', sb)
    seen, args = _chat_turn_fakes(monkeypatch, sb)
    assert calls.OPS['chat_turn_media'] is calls.OPS['chat_turn']
    terminal = await calls.OPS['chat_turn_media'](sa.home.identity().id, args, AsyncMock())
    assert terminal['type'] == 'turn_complete'
    assert seen['taken'] == [['a.png']] and seen['passed']['force_local'] and seen['passed']['tool_context']
    assert seen['settled'] == [True]  # before the answer, not after


async def test_a_failed_adoption_makes_the_turn_an_error(two, monkeypatch):  # noqa: F811
    from unittest.mock import AsyncMock

    a, b, sa, sb = two
    await _pair(sa, sb)
    monkeypatch.setattr(service_module, '_service', sb)
    seen, args = _chat_turn_fakes(monkeypatch, sb, settle_result=RuntimeError('disk'))
    terminal = await calls.OPS['chat_turn_media'](sa.home.identity().id, args, AsyncMock())
    assert terminal['type'] == 'error'


async def test_a_device_too_old_for_attachments_says_so_instead_of_running_the_text(two, monkeypatch):  # noqa: F811
    a, b, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    monkeypatch.setattr(service_module, '_service', sa)
    monkeypatch.delitem(calls.OPS, 'chat_turn_media')
    monkeypatch.setattr(calls, 'load', lambda: None)
    chat = SimpleNamespace(id='chat-1', user_id=sa.engine.owner, agent_id='agent-1', chat=[], incognito=False,
                           public_link_id=None, visitor_key=None, runs_on=None, turn_on=None, turn_at=None,
                           granted_access=None)

    async def save():
        return None

    chat.save = save
    monkeypatch.setattr(turns, 'members', lambda: {sb.home.identity().id: {'name': 'VPS'}})
    terminal = await turns.forward(sb.home.identity().id, chat, 'look', lambda e: None, {}, media=True)
    assert terminal['type'] == 'error' and 'pictures and files' in terminal['content']


async def test_a_fetched_picture_counts_toward_the_chats_image_limit(monkeypatch, tmp_path):
    from cognitrix.artifacts import Artifact
    from cognitrix.media import service as media
    from cognitrix.media.types import MediaQuotaError

    picture = SimpleNamespace(id='p1', session_id='chat-1')
    dest = tmp_path / 'chat-1' / 'p1.png'
    monkeypatch.setattr(media, 'variant_path', lambda artifact, variant: dest)

    async def fetch(artifact, variant, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'x' * 10)
        return True

    async def find(query):
        return []

    monkeypatch.setattr(files, 'fetch_artifact', fetch)
    monkeypatch.setattr(Artifact, 'find', staticmethod(find))
    monkeypatch.setattr(media, '_retained_physical_bytes', lambda artifacts: media.MAX_SESSION_BYTES - 5)
    with pytest.raises(MediaQuotaError):
        await media._fetch_from_group(picture, 'original')  # noqa: SLF001
    assert not dest.exists() and not list(dest.parent.iterdir())
    monkeypatch.setattr(media, '_retained_physical_bytes', lambda artifacts: 0)
    await media._fetch_from_group(picture, 'original')  # noqa: SLF001
    assert dest.read_bytes() == b'x' * 10


async def test_a_picture_no_device_has_isnt_asked_for_on_every_view(monkeypatch):
    asked = []

    async def candidates(session_id):
        asked.append(session_id)
        return []

    monkeypatch.setattr(files, '_candidates', candidates)
    monkeypatch.setattr(files, '_sync', lambda: object())
    monkeypatch.setattr(files, '_MISSES', {})
    picture = SimpleNamespace(id='p1', session_id='chat-1', size_bytes=1)
    assert not await files.fetch_artifact(picture, 'original', None)
    assert not await files.fetch_artifact(picture, 'original', None)
    assert asked == ['chat-1']


async def test_local_row_pruning_does_not_tombstone_synced_files_on_peers(pair, monkeypatch):  # noqa: F811
    from odbms import DBMS

    from cognitrix.produced_files import service as produced_service
    from cognitrix.produced_files import storage
    from cognitrix.produced_files.models import ProducedFile

    a, b = pair
    sid = _session(a)
    older = _file(a, sid, name='older.txt', created='2026-01-01 00:00:00')
    newer = _file(a, sid, name='newer.txt', created='2026-01-02 00:00:00')
    sync(a, b)
    b.engine.take_dropped()

    removed: list[tuple[str, str]] = []
    monkeypatch.setattr(storage, 'remove_folder', lambda owner, file_id: removed.append((owner, file_id)))
    monkeypatch.setattr(produced_service, 'MAX_ROWS_PER_OWNER', 1)
    # Simulate a process (such as a task worker) where devices.service is not running.
    monkeypatch.setattr(service_module, '_service', None)

    prev_db = DBMS.Database
    await DBMS.initialize_async('sqlite', database=a.engine.db_path)
    try:
        await produced_service._prune_rows(a.owner)  # noqa: SLF001
        sync(a, b)

        # Pruned locally on A (and its local folder removed), but preserved on B with no tombstone.
        assert a.one('SELECT COUNT(*) FROM produced_files WHERE id=?', older)[0] == 0
        assert a.one('SELECT COUNT(*) FROM produced_files WHERE id=?', newer)[0] == 1
        assert removed == [(a.owner, older)]
        assert b.one('SELECT COUNT(*) FROM produced_files WHERE id=?', older)[0] == 1
        assert b.one('SELECT COUNT(*) FROM produced_files WHERE id=?', newer)[0] == 1
        assert b.engine.take_dropped() == []
        assert a.one("SELECT COUNT(*) FROM synclog WHERE tbl='produced_files' AND row_id=? AND body LIKE '%\"del\"%'",
                     older)[0] == 0

        # Explicit user deletion (forget) still emits a tombstone and removes the file on B.
        kept_row = await ProducedFile.get(newer)
        assert kept_row is not None
        await produced_service.forget(kept_row)
        sync(a, b)
        assert b.one('SELECT COUNT(*) FROM produced_files WHERE id=?', newer)[0] == 0
    finally:
        await DBMS.disconnect_async()
        DBMS.Database = prev_db


def test_delete_local_rows_preserves_concurrent_explicit_delete_tombstone(pair):  # noqa: F811
    from cognitrix.devices.engine import delete_local_rows

    a, b = pair
    sid = _session(a)
    fid = _file(a, sid)
    sync(a, b)
    assert b.one('SELECT COUNT(*) FROM produced_files WHERE id=?', fid)[0] == 1

    # Simulate explicit deletion occurring before local pruning acquires the SQLite write lock.
    a.run('DELETE FROM produced_files WHERE id=?', fid)
    assert delete_local_rows(a.engine.db_path, 'produced_files', [fid]) == []

    # The explicit deletion's pending tombstone must still sync to B.
    sync(a, b)
    assert b.one('SELECT COUNT(*) FROM produced_files WHERE id=?', fid)[0] == 0


async def test_refresh_drop_preserves_offline_pin_while_delete_unpins(pair, monkeypatch):  # noqa: F811
    from odbms import DBMS

    from cognitrix.devices import blobs
    from cognitrix.produced_files import storage

    a, b = pair
    sid = _session(a)
    old_sha = 'a' * 64
    new_sha = 'b' * 64
    fid = _file(a, sid, name='deck.pdf')
    a.run('UPDATE produced_files SET sha256=?, size_bytes=10, mtime=1.0 WHERE id=?', old_sha, fid)
    sync(a, b)
    b.engine.take_dropped()

    removed: list[tuple[str, str]] = []
    monkeypatch.setattr(storage, 'remove_folder', lambda owner, file_id: removed.append((owner, file_id)))

    prev_db = DBMS.Database
    await DBMS.initialize_async('sqlite', database=b.engine.db_path)
    try:
        # Mark file stored and pinned offline on B.
        b.run("UPDATE produced_files SET stored=1, storage_key='k/file/deck.pdf' WHERE id=?", fid)
        blobs.set_pinned('produced_files', fid, True, sha256=old_sha, size=10, owner_id=b.owner)
        assert blobs.is_pinned(ref_table='produced_files', ref_id=fid, owner_id=b.owner) is True

        # Device A overwrites the file (refresh path, not delete).
        a.run('UPDATE produced_files SET sha256=?, size_bytes=20, mtime=2.0 WHERE id=?', new_sha, fid)
        sync(a, b)
        dropped = b.engine.take_dropped()
        assert len(dropped) == 1 and dropped[0][0] == 'produced_files' and dropped[0][1].get('_sync_refresh') is True

        await files.drop_copies(dropped)
        assert removed == [(b.owner, fid)]
        # Offline pin on the produced_files row MUST survive refresh invalidation,
        # while the obsolete old_sha row is cleaned from syncblobs.
        assert blobs.is_pinned(ref_table='produced_files', ref_id=fid, owner_id=b.owner) is True
        with blobs._open_db(None) as conn:  # noqa: SLF001
            assert conn.execute('SELECT 1 FROM syncblobs WHERE sha256 = ?', (old_sha,)).fetchone() is None

        # Actual deletion on A MUST unpin and remove the syncpins entry on B.
        a.run('DELETE FROM produced_files WHERE id=?', fid)
        sync(a, b)
        dropped_del = b.engine.take_dropped()
        assert len(dropped_del) == 1 and not dropped_del[0][1].get('_sync_refresh')
        await files.drop_copies(dropped_del)
        assert blobs.is_pinned(ref_table='produced_files', ref_id=fid, owner_id=b.owner) is False
    finally:
        await DBMS.disconnect_async()
        DBMS.Database = prev_db
