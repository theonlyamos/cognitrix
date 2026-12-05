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

    sa.channels.pop(vps, None)
    fetch = files.produced_fetcher(SimpleNamespace(id='f1', name='report.pdf'), vps)
    with pytest.raises(SourceError, match='VPS, which is offline'):
        await fetch(__import__('pathlib').Path('/tmp/never-written'))


async def test_pictures_sent_with_a_message_go_with_it(tmp_path):
    one, two_ = tmp_path / 'a.png', tmp_path / 'notes.txt'
    one.write_bytes(b'\x89PNG...')
    two_.write_bytes(b'remember the milk')
    staged = SimpleNamespace(entries=[
        SimpleNamespace(path=one, filename='a.png', declared_mime='image/png', size_bytes=7),
        SimpleNamespace(path=two_, filename='notes.txt', declared_mime='text/plain', size_bytes=17),
    ])
    sent = await turns.attached_files(staged)
    assert [f['name'] for f in sent] == ['a.png', 'notes.txt']
    assert base64.b64decode(sent[1]['data']) == b'remember the milk' and sent[0]['mime'] == 'image/png'


async def test_the_device_that_runs_it_takes_them_in_and_settles_after(two, monkeypatch):  # noqa: F811
    from unittest.mock import AsyncMock

    from cognitrix import session_ownership
    from cognitrix.agents import access
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session

    a, b, sa, sb = two
    await _pair(sa, sb)
    monkeypatch.setattr(service_module, '_service', sb)
    chat = SimpleNamespace(id='chat-1', user_id=sb.engine.owner, agent_id='agent-1', chat=[], incognito=False,
                           public_link_id=None, visitor_key=None, runs_on=None, turn_on=None, turn_at=None,
                           granted_access=None)
    taken, settled, passed = [], [], {}

    async def take(self, owner, sid, files_, args):
        taken.append([f['name'] for f in files_])
        self.staged = object()

    async def settle(self):
        settled.append(True)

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
        passed.update(options)
        return Run()

    monkeypatch.setattr(turns._Attached, 'take', take)  # noqa: SLF001
    monkeypatch.setattr(turns._Attached, 'settle', settle)  # noqa: SLF001
    monkeypatch.setattr(turns._Attached, 'capabilities', capabilities)  # noqa: SLF001
    monkeypatch.setattr(Session, 'get', AsyncMock(return_value=chat))
    monkeypatch.setattr(session_ownership, 'require_active_owned', AsyncMock())
    monkeypatch.setattr(access, 'find_visible_agent', AsyncMock(return_value=SimpleNamespace(id='agent-1', llm=None)))
    monkeypatch.setattr(agent_chats, 'run_in_background', run_in_background)
    monkeypatch.setattr(agent_chats, 'last_reply', lambda session: 'done')

    files_ = [{'name': 'a.png', 'mime': 'image/png', 'data': 'iVBO'}]
    terminal = await calls.OPS['chat_turn'](sa.home.identity().id, {
        'session_id': 'chat-1', 'agent_id': 'agent-1', 'history_revision': turns._history_revision(chat),  # noqa: SLF001
        'text': 'look', 'attended': True, 'caller_limit': '', 'files': files_}, AsyncMock())
    assert terminal['type'] == 'turn_complete'
    assert taken == [['a.png']] and passed['force_local'] and passed['tool_context'] is not None
    await _until(lambda: settled)
