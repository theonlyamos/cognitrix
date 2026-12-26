"""Files agents make: Share File, the end-of-turn scan, and the signed links.

- Kinds and noise filters decide what counts as a result.
- The sandbox's find output is parsed; local folders are walked.
- Share File copies a file in and returns a card ref on the tool outcome.
- The end of a turn finds new files; with nothing shared, likely results
  become cards and the rest go on the shelf.
- Content links are signed per file and kind of link, and only image, video,
  audio and PDF open in place.
"""
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
async def db(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema, settings

    db_file = str(tmp_path / 'files.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()
    work = tmp_path / 'work'
    work.mkdir()
    monkeypatch.setattr(settings, 'workdir', tmp_path / 'app')
    yield work


def _as(user_id, work, **kw):
    from cognitrix.common import folders as F
    from cognitrix.tools.utils import ToolExecutionContext, set_execution_context

    folder = F.Folder(str(work.resolve()), F.WRITE, 'work', True)
    return set_execution_context(ToolExecutionContext(user_id=user_id, folders=(folder,), **kw))


async def share_file(paths, caption=''):
    from cognitrix.tools.base import ToolManager

    tool = ToolManager.get_by_name('Share File')
    return (await tool.run(paths=paths, caption=caption)).outcome


def _png(path: Path, size=(64, 48)) -> Path:
    from PIL import Image

    Image.new('RGB', size, (200, 40, 40)).save(path)
    # Big enough to count as a result, not an icon.
    with open(path, 'ab') as fh:
        fh.write(b'\0' * 5000)
    return path


# ------------------------------------------------------------------ kinds

def test_kinds_and_noise():
    from cognitrix.produced_files import kinds

    assert kinds.kind_of('clip.MP4')[1] == 'video'
    assert kinds.kind_of('report.pdf') == ('application/pdf', 'pdf')
    assert kinds.kind_of('data.xlsx')[1] == 'sheet'
    assert kinds.kind_of('notes.md')[1] == 'text'
    assert kinds.kind_of('main.py')[1] == 'code'
    assert kinds.kind_of('mystery.zzz')[1] == 'other'

    assert kinds.noise('.hidden.png', 100)
    assert kinds.noise('package-lock.json', 100)
    assert kinds.noise('empty.png', 0)
    assert kinds.noise('script.py', 100)
    assert not kinds.noise('chart.png', 100)

    assert kinds.looks_like_result('chart.png', 50_000)
    assert not kinds.looks_like_result('icon.png', 1_000)
    assert not kinds.looks_like_result('data.json', 50_000)


def test_parse_find_and_walk(tmp_path):
    from cognitrix.produced_files import sources

    since = time.time() - 10
    text = f'{since + 5}\t120\t/home/agent/out/a.png\n{since - 100}\t5\t/home/agent/old.txt\nnot a line\n'
    found = sources.parse_find(text, since)
    assert [f.path for f in found] == ['/home/agent/out/a.png']
    assert found[0].size == 120

    (tmp_path / 'node_modules').mkdir()
    (tmp_path / 'node_modules' / 'x.js').write_text('x')
    (tmp_path / 'out').mkdir()
    (tmp_path / 'out' / 'video.mp4').write_bytes(b'v' * 10)
    old = tmp_path / 'old.txt'
    old.write_text('old')
    os.utime(old, (since - 100, since - 100))
    names = {os.path.basename(f.path) for f in sources.walk_new([str(tmp_path)], since)}
    assert names == {'video.mp4'}


# ------------------------------------------------------------------ outcome

def test_outcome_carries_files_only_when_there_are_some():
    from cognitrix.tools.utils import ToolOutcome

    plain = ToolOutcome.success('done')
    assert 'files' not in plain.model_dump(exclude_none=True) or not plain.model_dump().get('files')
    ref = {'id': 'f1', 'name': 'chart.png', 'kind': 'image'}
    shared = ToolOutcome.success('Shared 1 file', files=[ref])
    assert shared.files == [ref]
    assert 'chart.png' in shared.model_content()


# ------------------------------------------------------------------ share

async def test_share_file_copies_in_and_returns_a_card(db):
    from cognitrix.produced_files import service, storage
    from cognitrix.produced_files.models import ProducedFile
    from cognitrix.tools.utils import reset_execution_context

    _png(db / 'chart.png')
    token = _as('u1', db, session_id='s1', agent_id='a1')
    try:
        outcome = await share_file(['chart.png', 'missing.png'], caption='The chart')
    finally:
        reset_execution_context(token)
    assert outcome.status == 'success'
    assert len(outcome.files) == 1
    card = outcome.files[0]
    assert card['name'] == 'chart.png' and card['kind'] == 'image' and card['shared'] and card['shown']
    assert card['caption'] == 'The chart'
    assert card['info']['width'] == 64
    assert any('missing.png' in w for w in outcome.warnings)

    row = await ProducedFile.get(card['id'])
    assert row.owner_id == 'u1' and row.session_id == 's1' and row.stored
    copy = storage.resolve(row.storage_key)
    assert copy.is_file() and copy.read_bytes() == (db / 'chart.png').read_bytes()
    assert row.thumb_key and storage.resolve(row.thumb_key).is_file()
    assert [r.id for r in await service.for_chat('u1', session_id='s1')] == [row.id]
    assert await service.for_chat('someone-else', session_id='s1') == []


async def test_share_refuses_paths_outside_the_folders(db, tmp_path):
    from cognitrix.tools.utils import reset_execution_context

    outside = tmp_path / 'secret.png'
    _png(outside)
    token = _as('u1', db, session_id='s1')
    try:
        outcome = await share_file([str(outside)])
    finally:
        reset_execution_context(token)
    assert outcome.status != 'success'
    assert not outcome.files


# ------------------------------------------------------------------ end of turn

async def test_files_made_promotes_likely_results_and_shelves_the_rest(db):
    from cognitrix.common import folders as F
    from cognitrix.produced_files import service

    since = time.time() - 2
    _png(db / 'poster.png')
    (db / 'notes.txt').write_text('some notes')
    (db / 'helper.py').write_text('print(1)')
    (db / '.cache').mkdir()
    (db / '.cache' / 'x.png').write_bytes(b'x' * 9000)

    refs = await service.files_made(owner_id='u1', agent_id='a1', session_id='s1', task_id='', run_id='',
                                    since=since, folders=[F.Folder(str(db), F.WRITE, 'work', True)])
    by_name = {r['name']: r for r in refs}
    assert set(by_name) == {'poster.png', 'notes.txt'}
    assert by_name['poster.png']['shown'] and not by_name['poster.png']['shared']
    assert not by_name['notes.txt']['shown']

    # The next turn doesn't list the same files again unless they changed.
    again = await service.files_made(owner_id='u1', agent_id='a1', session_id='s1', task_id='', run_id='',
                                     since=time.time() + 1, folders=[F.Folder(str(db), F.WRITE, 'work', True)])
    assert again == []


async def test_files_made_skips_what_the_agent_shared(db):
    from cognitrix.common import folders as F
    from cognitrix.produced_files import service
    from cognitrix.tools.utils import reset_execution_context

    since = time.time() - 2
    service.turn_started(service.turn_key('s2', ''), since)
    _png(db / 'a.png')
    _png(db / 'b.png')
    token = _as('u1', db, session_id='s2')
    try:
        await share_file(['a.png'])
    finally:
        reset_execution_context(token)
    refs = await service.files_made(owner_id='u1', agent_id='', session_id='s2', task_id='', run_id='',
                                    since=since, folders=[F.Folder(str(db), F.WRITE, 'work', True)])
    names = [(r['name'], r['shared'], r['shown']) for r in refs]
    # The shared one is a card; the other stays on the shelf because something was shared.
    assert names == [('a.png', True, True), ('b.png', False, False)]


# ------------------------------------------------------------------ API

async def test_signed_links_and_ownership(db):
    from fastapi import HTTPException

    from cognitrix.api.routes import produced_files as api
    from cognitrix.common.security import AuthContext
    from cognitrix.models import User
    from cognitrix.session_ownership import principal_key
    from cognitrix.tools.utils import reset_execution_context

    await User(name='Ann', email='ann@example.com', password='x' * 20).save()
    ann = await User.find_one({'email': 'ann@example.com'})
    await User(name='Bob', email='bob@example.com', password='x' * 20).save()
    bob = await User.find_one({'email': 'bob@example.com'})

    _png(db / 'pic.png')
    (db / 'page.html').write_text('<script>alert(1)</script>')
    token = _as(principal_key(ann), db, session_id='s1')
    try:
        outcome = await share_file(['pic.png', 'page.html'])
    finally:
        reset_execution_context(token)
    pic, page = outcome.files

    details = await api.get_file(pic['id'], ctx=AuthContext(user=ann))
    assert details['available'] and details['url'].startswith('/api/v1/produced-file-content/')
    with pytest.raises(HTTPException) as err:
        await api.get_file(pic['id'], ctx=AuthContext(user=bob))
    assert err.value.status_code == 404

    content_token = details['url'].rsplit('/', 1)[1]
    res = await api.content(content_token)
    assert res.media_type == 'image/png'
    assert 'inline' in res.headers['content-disposition']
    # A content link isn't a thumbnail link.
    with pytest.raises(HTTPException):
        await api.thumb(content_token)
    thumb_token = details['thumb_url'].rsplit('/', 1)[1]
    assert (await api.thumb(thumb_token)).media_type == 'image/jpeg'

    # HTML is never opened in place.
    page_details = await api.get_file(page['id'], ctx=AuthContext(user=ann))
    res = await api.content(page_details['url'].rsplit('/', 1)[1])
    assert res.media_type == 'application/octet-stream'
    assert 'attachment' in res.headers['content-disposition']
    assert 'sandbox' in res.headers['content-security-policy']

    with pytest.raises(HTTPException):
        await api.content('not-a-token')

    zipped = await api.zip_files(api.ZipBody(ids=[pic['id'], page['id']], name='both'), ctx=AuthContext(user=ann))
    assert zipped.media_type == 'application/zip' and len(zipped.body) > 100
    with pytest.raises(HTTPException):
        await api.zip_files(api.ZipBody(ids=[pic['id']]), ctx=AuthContext(user=bob))

    assert (await api.forget(pic['id'], ctx=AuthContext(user=ann))) == {'removed': True}
    with pytest.raises(HTTPException):
        await api.content(content_token)



# ------------------------------------------------------------------ review fixes

async def test_a_file_named_like_the_thumbnail_keeps_its_own_copy(db):
    from PIL import Image

    from cognitrix.produced_files import storage
    from cognitrix.produced_files.models import ProducedFile
    from cognitrix.tools.utils import reset_execution_context

    original = db / 'thumb.jpg'
    Image.new('RGB', (1600, 1200), (10, 120, 200)).save(original, quality=95)
    token = _as('u1', db, session_id='s1')
    try:
        outcome = await share_file(['thumb.jpg'])
    finally:
        reset_execution_context(token)
    row = await ProducedFile.get(outcome.files[0]['id'])
    assert row.storage_key != row.thumb_key
    assert storage.resolve(row.storage_key).read_bytes() == original.read_bytes()


def _xlsx(path: Path) -> Path:
    import zipfile

    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rel_ns = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('xl/workbook.xml', f'<workbook {ns} {rel_ns}><sheets>'
                   '<sheet name="Sales" sheetId="1" r:id="rId1"/><sheet name="Notes" sheetId="2" r:id="rId2"/>'
                   '</sheets></workbook>')
        z.writestr('xl/_rels/workbook.xml.rels',
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
                   '<Relationship Id="rId2" Target="/xl/worksheets/other.xml"/></Relationships>')
        z.writestr('xl/sharedStrings.xml', f'<sst {ns}><si><t>Region</t></si><si><t>Total</t></si>'
                   '<si><r><t>No</t></r><r><t>rth</t></r></si></sst>')
        z.writestr('xl/worksheets/sheet1.xml', f'<worksheet {ns}><dimension ref="A1:B40"/><sheetData>'
                   '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
                   '<row r="2"><c r="A2" t="s"><v>2</v></c><c r="B2"><v>12.0</v></c></row>'
                   '<row r="4"><c r="B4" t="b"><v>1</v></c></row>'
                   '</sheetData></worksheet>')
        z.writestr('xl/worksheets/other.xml', f'<worksheet {ns}><sheetData>'
                   '<row r="1"><c r="C1" t="inlineStr"><is><t>hi</t></is></c></row></sheetData></worksheet>')
    return path


def test_excel_preview_needs_no_extra_library(tmp_path):
    from cognitrix.produced_files import previews

    sheets = previews.read_sheets(_xlsx(tmp_path / 'sales.xlsx'))
    assert [s['name'] for s in sheets] == ['Sales', 'Notes']
    assert sheets[0]['rows'] == [['Region', 'Total'], ['North', '12'], ['', ''], ['', 'TRUE']]
    assert sheets[0]['total_rows'] == 40
    assert sheets[1]['rows'] == [['', '', 'hi']]
    info, _ = previews.make(tmp_path / 'sales.xlsx', 'sheet')
    assert info['sheets'] == 2 and info['preview'][0] == ['Region', 'Total']


async def test_a_later_sandbox_fetch_uses_the_chats_project(db, monkeypatch):
    from cognitrix.common import sandbox_work
    from cognitrix.produced_files import service, sources
    from cognitrix.produced_files.models import SANDBOX, ProducedFile
    from cognitrix.projects import context

    seen = {}

    class FakeWork:
        def __init__(self, user_id, agent_id):
            seen['project'] = context.get()

    def fake_fetch(ws, path, dest, max_bytes):
        dest.write_bytes(b'data')
        return 4

    async def fake_for_session(session, user_id=None):
        seen['session'] = session
        return 'the-project'

    monkeypatch.setattr(sandbox_work, 'SandboxWork', FakeWork)
    monkeypatch.setattr(sources, 'sandbox_fetch', fake_fetch)
    monkeypatch.setattr(context, 'for_session', fake_for_session)
    row = ProducedFile(owner_id='u1', agent_id='a1', task_id='t1', name='out.csv', path='/home/agent/work/out.csv',
                       source=SANDBOX, mime_type='text/csv', kind='sheet', size_bytes=4, created=service.now())
    await row.save()
    path = await service.local_path(row)
    assert path.read_bytes() == b'data'
    assert seen['project'] == 'the-project'
    assert seen['session'].task_id == 't1'


# ------------------------------------------------------------------ screenshots

async def test_show_screenshot_puts_the_window_in_the_chat(db, monkeypatch):
    from PIL import Image

    from cognitrix.computer.sandbox import client as sandbox_client
    from cognitrix.produced_files import storage
    from cognitrix.produced_files.models import ProducedFile
    from cognitrix.tools.base import ToolManager
    from cognitrix.tools.utils import reset_execution_context

    class Driver:
        backend = SimpleNamespace(window=lambda wid: SimpleNamespace(title='My app'))

        def look(self, window_id, query, limit, viewer=None):
            assert window_id == 7
            return Image.new('RGB', (320, 200), (0, 128, 0)), None, [], ''

    monkeypatch.setenv('COGNITRIX_COMPUTER_SANDBOX', 'docker')
    monkeypatch.setattr(sandbox_client, 'sandbox_driver', lambda actor=None: Driver())
    tool = ToolManager.get_by_name('Show Screenshot')
    token = _as('u1', db, session_id='s1', agent_id='a1')
    try:
        outcome = (await tool.run(window_id=7, caption='The new page')).outcome
    finally:
        reset_execution_context(token)
    assert outcome.status == 'success', outcome
    assert "'My app'" in outcome.text
    card = outcome.files[0]
    assert card['kind'] == 'image' and card['shared'] and card['shown'] and card['caption'] == 'The new page'
    assert card['info']['width'] == 320
    row = await ProducedFile.get(card['id'])
    assert row.session_id == 's1' and row.path == ''
    assert storage.resolve(row.storage_key).read_bytes()[:4] == b'\x89PNG'


async def test_show_screenshot_needs_the_computer(db, monkeypatch):
    from cognitrix.tools.base import ToolManager
    from cognitrix.tools.utils import reset_execution_context

    monkeypatch.delenv('COGNITRIX_COMPUTER_SANDBOX', raising=False)
    token = _as('u1', db, session_id='s1')
    try:
        outcome = (await ToolManager.get_by_name('Show Screenshot').run(window_id=1)).outcome
    finally:
        reset_execution_context(token)
    assert outcome.status != 'success' and not outcome.files


async def test_a_screenshot_that_was_cleared_out_says_so(db):
    from cognitrix.produced_files import service
    from cognitrix.produced_files.models import SERVER, ProducedFile
    from cognitrix.produced_files.sources import SourceError

    row = ProducedFile(owner_id='u1', name='screenshot.png', path='', source=SERVER, mime_type='image/png',
                       kind='image', created=service.now())
    await row.save()
    with pytest.raises(SourceError, match='no longer kept'):
        await service.local_path(row)


async def test_a_screenshot_doesnt_hand_the_agent_new_control_numbers(db, monkeypatch):
    """Show Screenshot looks under its own viewer: the agent's next action on
    old numbers is refused as out of date instead of hitting another control."""
    from cognitrix.computer import Driver
    from cognitrix.computer.sandbox import client as sandbox_client
    from cognitrix.tools.base import ToolManager
    from cognitrix.tools.utils import reset_execution_context
    from tests.test_background_computer_use import FakeBackend

    driver = Driver(FakeBackend())
    driver.settle_s = 0
    monkeypatch.setenv('COGNITRIX_COMPUTER_SANDBOX', 'docker')
    monkeypatch.setattr(sandbox_client, 'sandbox_driver', lambda actor=None: driver)
    agent = SimpleNamespace(id='a1', name='Maker')
    token = _as('u1', db, session_id='s1', agent_id='a1')
    try:
        await ToolManager.get_by_name('Look At Window').run(window_id=1, parent=agent)
        shown = (await ToolManager.get_by_name('Show Screenshot').run(window_id=1, parent=agent)).outcome
        click = await ToolManager.get_by_name('Click Element').run(window_id=1, element=0, parent=agent)
    finally:
        reset_execution_context(token)
    assert 'Look at the window again' in shown.text
    assert 'looked at again' in str(click.content)


async def test_show_screenshot_on_a_paired_pc_uses_the_pc(db, monkeypatch):
    import io as _io

    from PIL import Image

    from cognitrix.computer.paired import turn
    from cognitrix.tools.base import ToolManager
    from cognitrix.tools.utils import reset_execution_context

    buf = _io.BytesIO()
    Image.new('RGB', (100, 60), (1, 2, 3)).save(buf, format='PNG')
    asked = []

    async def fake_look(window_id):
        asked.append(window_id)
        return 'Window 5 Notes\nControls (1 of 1):\n[0] button "Save"', buf.getvalue()

    monkeypatch.setattr(turn, 'look_on_pc', fake_look)
    token = _as('u1', db, session_id='s1', device='pc-1')
    try:
        outcome = (await ToolManager.get_by_name('Show Screenshot').run(window_id=5, computer='person')).outcome
    finally:
        reset_execution_context(token)
    assert asked == [5]
    assert outcome.status == 'success' and outcome.files[0]['info']['width'] == 100
    assert '[0] button "Save"' in outcome.text


# ------------------------------------------------------------------ PR #379 & #380 regression tests

async def test_prune_rows_prioritizes_unshared_and_local_task_rows(db, monkeypatch):
    from cognitrix.produced_files import service, storage
    from cognitrix.produced_files.models import ProducedFile

    removed: list[tuple[str, str]] = []
    monkeypatch.setattr(storage, 'remove_folder', lambda owner, file_id: removed.append((owner, file_id)))

    old_chat = ProducedFile(
        owner_id='u1', session_id='s1', name='old-chat.txt', created='2026-01-01 00:00:00',
        shared=False, shown=False,
    )
    newer_task = ProducedFile(
        owner_id='u1', task_id='t1', name='task-shelf.txt', created='2026-01-02 00:00:00',
        shared=False, shown=False,
    )
    shared_task = ProducedFile(
        owner_id='u1', task_id='t1', name='task-shared.pdf', created='2026-01-03 00:00:00',
        shared=True, shown=True,
    )
    shared_chat = ProducedFile(
        owner_id='u1', session_id='s1', name='chat-shared.pdf', created='2026-01-04 00:00:00',
        shared=True, shown=True,
    )
    for row in (old_chat, newer_task, shared_task, shared_chat):
        await row.save()

    # Cap 3: unshared local task shelf row is pruned before an older unshared chat row.
    monkeypatch.setattr(service, 'MAX_ROWS_PER_OWNER', 3)
    await service._prune_rows('u1')  # noqa: SLF001
    remaining = {str(r.id) for r in await ProducedFile.find({'owner_id': 'u1'}) or []}
    assert remaining == {str(old_chat.id), str(shared_task.id), str(shared_chat.id)}
    assert removed == [('u1', str(newer_task.id))]

    # Cap 2: next to go is the unshared chat row; shared deliverables remain.
    monkeypatch.setattr(service, 'MAX_ROWS_PER_OWNER', 2)
    await service._prune_rows('u1')  # noqa: SLF001
    remaining = {str(r.id) for r in await ProducedFile.find({'owner_id': 'u1'}) or []}
    assert remaining == {str(shared_task.id), str(shared_chat.id)}
    assert removed == [('u1', str(newer_task.id)), ('u1', str(old_chat.id))]

    # Cap 1 among deliverables: prune oldest first (not task-first).
    shared_task_newer = ProducedFile(
        owner_id='u1', task_id='t1', name='task-newer.pdf', created='2026-01-05 00:00:00',
        shared=True, shown=True,
    )
    await shared_task_newer.save()
    monkeypatch.setattr(service, 'MAX_ROWS_PER_OWNER', 1)
    await service._prune_rows('u1')  # noqa: SLF001
    remaining = {str(r.id) for r in await ProducedFile.find({'owner_id': 'u1'}) or []}
    assert remaining == {str(shared_task_newer.id)}


async def test_share_and_share_image_in_task_survive_pruning_at_chat_cap(db, monkeypatch):
    import io as _io

    from PIL import Image

    from cognitrix.common import folders as F
    from cognitrix.produced_files import service, storage
    from cognitrix.produced_files.models import ProducedFile
    from cognitrix.tools.utils import reset_execution_context

    # Owner is already at MAX_ROWS_PER_OWNER with shared/shown chat files.
    chat1 = ProducedFile(
        owner_id='u1', session_id='s1', name='chat-1.pdf', created='2026-01-01 00:00:00',
        shared=True, shown=True,
    )
    chat2 = ProducedFile(
        owner_id='u1', session_id='s1', name='chat-2.pdf', created='2026-01-02 00:00:00',
        shared=True, shown=True,
    )
    for row in (chat1, chat2):
        await row.save()
    monkeypatch.setattr(service, 'MAX_ROWS_PER_OWNER', 2)

    buf = _io.BytesIO()
    Image.new('RGB', (40, 30), (10, 20, 30)).save(buf, format='PNG')
    _png(db / 'task-chart.png')

    token = _as('u1', db, task_id='t1', agent_id='a1', run_id='r1')
    try:
        shot = await service.share_image(buf.getvalue(), 'shot.png', caption='Screenshot')
        assert await ProducedFile.get(str(shot.id)) is not None
        assert storage.resolve(shot.storage_key).is_file()
        assert await ProducedFile.get(str(chat1.id)) is None

        # A second shared output in the task keeps both the new file and the
        # just-captured screenshot, evicting the remaining older chat file.
        rows, errors = await service.share(['task-chart.png'], caption='Chart')
        assert not errors and len(rows) == 1
        shared_row = rows[0]
        assert await ProducedFile.get(str(shared_row.id)) is not None
        assert storage.resolve(shared_row.storage_key).is_file()
        assert await ProducedFile.get(str(shot.id)) is not None
        assert storage.resolve(shot.storage_key).is_file()
        assert await ProducedFile.get(str(chat2.id)) is None
    finally:
        reset_execution_context(token)

    # files_made() also protects the files it returns even when timestamps collide.
    same_ts = '2026-01-01 00:00:00'
    monkeypatch.setattr(service, 'now', lambda: same_ts)
    since = time.time() - 2
    (db / 'fresh-note.txt').write_text('fresh output')
    refs = await service.files_made(
        owner_id='u1', agent_id='a1', session_id='', task_id='t1', run_id='r2',
        since=since, folders=[F.Folder(str(db), F.WRITE, 'work', True)],
    )
    fresh = [r for r in refs if r['name'] == 'fresh-note.txt']
    assert len(fresh) == 1
    assert await ProducedFile.get(fresh[0]['id']) is not None


async def test_store_from_preserves_part_and_thumb_on_error_and_removes_empty_folder(db):
    from cognitrix.produced_files import service, storage
    from cognitrix.produced_files.models import ProducedFile

    # Case 1: Interrupted fetch leaves a .part file and an eager thumb.jpg -> both MUST survive!
    r1 = ProducedFile(owner_id='u1', session_id='s1', name='clip.mp4', source='sandbox',
                      mime_type='video/mp4', kind='video', shared=True, shown=True, created=service.now())
    await r1.save()
    folder1 = storage.resolve(storage.folder_key('u1', str(r1.id)))
    folder1.mkdir(parents=True, exist_ok=True)
    thumb_path = folder1 / 'thumb.jpg'
    thumb_path.write_bytes(b'\xff\xd8thumb')
    part_path = None

    async def fail_leaving_part(dest: Path) -> int:
        nonlocal part_path
        part_path = dest.with_name(f'.{dest.name}.abcdef123456.part')
        part_path.write_bytes(b'partial-bytes')
        dest.write_bytes(b'half-dest')
        raise RuntimeError('connection dropped')

    with pytest.raises(RuntimeError, match='connection dropped'):
        await service._store_from(r1, fail_leaving_part)  # noqa: SLF001

    assert part_path is not None and part_path.is_file() and part_path.read_bytes() == b'partial-bytes'
    assert thumb_path.is_file() and thumb_path.read_bytes() == b'\xff\xd8thumb'
    assert not (folder1 / 'file' / 'clip.mp4').exists()

    # Case 2: Clean failure with neither .part nor thumb.jpg -> empty folder IS removed.
    r2 = ProducedFile(owner_id='u1', session_id='s1', name='empty.bin', source='sandbox',
                      mime_type='application/octet-stream', kind='other', shared=True, shown=True,
                      created=service.now())
    await r2.save()
    folder2 = storage.resolve(storage.folder_key('u1', str(r2.id)))

    async def fail_clean(dest: Path) -> int:
        dest.write_bytes(b'temp')
        raise RuntimeError('fetch failed')

    with pytest.raises(RuntimeError, match='fetch failed'):
        await service._store_from(r2, fail_clean)  # noqa: SLF001

    assert not folder2.exists()


async def test_store_from_preserves_existing_eager_thumb_when_preview_returns_none(db, monkeypatch):
    from cognitrix.produced_files import previews, service, storage
    from cognitrix.produced_files.models import ProducedFile

    row = ProducedFile(owner_id='u1', session_id='s1', name='movie.mp4', source='sandbox',
                       mime_type='video/mp4', kind='video', shared=True, shown=True, created=service.now())
    await row.save()
    thumb_key = f'{storage.folder_key("u1", str(row.id))}/thumb.jpg'
    thumb_path = storage.resolve(thumb_key)
    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    thumb_path.write_bytes(b'\xff\xd8eager-thumb')
    await ProducedFile.update_one({'id': str(row.id)}, {'thumb_key': thumb_key})
    row.thumb_key = thumb_key

    # Simulate ffmpeg unavailable: previews.make returns thumb=None.
    monkeypatch.setattr(previews, 'make', lambda path, kind: ({'duration': 5}, None))

    async def write_video(dest: Path) -> int:
        dest.write_bytes(b'fake-mp4-data')
        return 13

    await service._store_from(row, write_video)  # noqa: SLF001
    refreshed = await ProducedFile.get(str(row.id))
    assert refreshed.thumb_key == thumb_key
    assert row.thumb_key == thumb_key
    assert thumb_path.is_file()


async def test_grouped_prune_rows_protects_sole_holders_and_is_idempotent(db, monkeypatch):
    from cognitrix.devices import blobs, files as group_files
    from cognitrix.produced_files import service, storage
    from cognitrix.produced_files.models import PC, SANDBOX, ProducedFile

    monkeypatch.setattr(service, 'MAX_ROWS_PER_OWNER', 2)
    monkeypatch.setattr(group_files, 'this_device', lambda: 'dev-local')
    monkeypatch.setattr(service, '_db_has_sync_triggers', lambda: True)

    def _make_stored(row_id: str, name: str, data: bytes) -> tuple[str, Path]:
        key = f'{storage.folder_key("u1", row_id)}/file/{storage.safe_name(name)}'
        p = storage.resolve(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return key, p

    # 3 unstored synced rows (push total rows well above MAX_ROWS_PER_OWNER=2)
    unstored_ids = []
    for i in range(3):
        r = ProducedFile(owner_id='u1', session_id='s1', name=f'remote-unstored-{i}.bin',
                         source=SANDBOX, made_on='dev-peer', stored=False,
                         created=f'2026-12-26 10:00:0{i}')
        await r.save()
        unstored_ids.append(str(r.id))

    # 1 sole-holder local sandbox file (made_on == me, ephemeral -> MUST NOT be pruned)
    sole_sandbox = ProducedFile(owner_id='u1', session_id='s1', name='sole-sandbox.bin',
                                source=SANDBOX, path='/sandbox/sole.bin', made_on='dev-local',
                                stored=True, created='2026-12-26 10:01:00')
    await sole_sandbox.save()
    sk, sp = _make_stored(str(sole_sandbox.id), 'sole-sandbox.bin', b'sole-sandbox')
    await ProducedFile.update_one({'id': str(sole_sandbox.id)}, {'storage_key': sk})

    # 1 local PC file backed by a still-present file on disk (eligible for local prune)
    backed_file = db / 'backed.bin'
    backed_file.write_bytes(b'backed-pc')
    pc_backed = ProducedFile(owner_id='u1', session_id='s1', name='backed.bin',
                             source=PC, path=str(backed_file), made_on='dev-local',
                             stored=True, created='2026-12-26 10:01:01')
    await pc_backed.save()
    pk, pp = _make_stored(str(pc_backed.id), 'backed.bin', b'backed-pc')
    await ProducedFile.update_one({'id': str(pc_backed.id)}, {'storage_key': pk})

    # 2 remote stored copies (made_on == dev-peer -> eligible for local prune)
    rem_rows = []
    for i in range(2):
        r = ProducedFile(owner_id='u1', session_id='s1', name=f'rem-{i}.bin',
                         source=SANDBOX, made_on='dev-peer', stored=True,
                         created=f'2026-12-26 10:01:0{2 + i}')
        await r.save()
        rk, rp = _make_stored(str(r.id), f'rem-{i}.bin', f'rem-{i}'.encode())
        await ProducedFile.update_one({'id': str(r.id)}, {'storage_key': rk})
        rem_rows.append((r, rp))

    # Total rows = 7 (extra = 5). Local pruning removes 5 eligible oldest rows
    # (3 unstored + pc_backed + rem-0), preserving sole_sandbox and rem-1.
    await service._prune_rows('u1')  # noqa: SLF001

    remaining = await ProducedFile.find({'owner_id': 'u1'}) or []
    assert {str(r.id) for r in remaining} == {str(sole_sandbox.id), str(rem_rows[1][0].id)}
    assert sp.is_file()
    assert not pp.exists()
    assert not rem_rows[0][1].exists()
    assert rem_rows[1][1].is_file()

    # Repeated calls when row count == MAX_ROWS_PER_OWNER must prune ZERO (no runaway eviction)!
    await service._prune_rows('u1')  # noqa: SLF001
    await service._prune_rows('u1')  # noqa: SLF001
    assert (await ProducedFile.get(str(sole_sandbox.id))).stored is True and sp.is_file()
    assert (await ProducedFile.get(str(rem_rows[1][0].id))).stored is True and rem_rows[1][1].is_file()
    assert blobs.is_pinned(ref_table='produced_files', ref_id=str(sole_sandbox.id)) is False


@pytest.mark.sqlite_only
async def test_forget_and_unpaired_prune_clean_syncpins_syncblobs_and_transfers(db, monkeypatch):
    from cognitrix.devices import blobs
    from cognitrix.produced_files import service, storage
    from cognitrix.produced_files.models import ProducedFile

    # 1. service.forget(row) clears syncpins, syncblobs, and _TRANSFERS/_REF_TRANSFERS
    sha1 = 'a' * 64
    r1 = ProducedFile(owner_id='u1', session_id='s1', name='a.bin', source='server',
                      sha256=sha1, size_bytes=5, stored=True, created=service.now())
    await r1.save()
    blobs.set_pinned('produced_files', str(r1.id), True, sha256=sha1, size=5, owner_id='u1')
    blobs._set_transfer(sha1, state='interrupted', progress=2, total=5, device_id='p1', device_name='Peer',
                        ref_table='produced_files', ref_id=str(r1.id))  # noqa: SLF001
    assert blobs.is_pinned(sha256=sha1, ref_table='produced_files', ref_id=str(r1.id), owner_id='u1') is True

    await service.forget(r1)
    assert await ProducedFile.get(str(r1.id)) is None
    assert blobs.is_pinned(sha256=sha1, ref_table='produced_files', ref_id=str(r1.id), owner_id='u1') is False
    assert sha1 not in blobs._TRANSFERS  # noqa: SLF001
    assert ('produced_files', str(r1.id)) not in blobs._REF_TRANSFERS  # noqa: SLF001

    # 2. _prune_rows calls forget_blob(force_unpin=True) on locally pruned rows
    monkeypatch.setattr(service, 'MAX_ROWS_PER_OWNER', 1)
    monkeypatch.setattr(service, '_db_has_sync_triggers', lambda: False)
    sha2 = 'b' * 64
    sha3 = 'c' * 64
    r2 = ProducedFile(owner_id='u1', session_id='s1', name='old.bin', source='server',
                      sha256=sha2, size_bytes=5, stored=True, created='2026-12-26 09:00:00')
    await r2.save()
    k2 = f'{storage.folder_key("u1", str(r2.id))}/file/old.bin'
    p2 = storage.resolve(k2)
    p2.parent.mkdir(parents=True, exist_ok=True)
    p2.write_bytes(b'12345')
    await ProducedFile.update_one({'id': str(r2.id)}, {'storage_key': k2})
    blobs.record_local_blob(sha2, 5, state='ready', ref_table='produced_files', ref_id=str(r2.id))
    blobs._set_transfer(sha2, state='interrupted', progress=2, total=5, device_id='p1', device_name='Peer',
                        ref_table='produced_files', ref_id=str(r2.id))  # noqa: SLF001

    r3 = ProducedFile(owner_id='u1', session_id='s1', name='new.bin', source='server',
                      sha256=sha3, size_bytes=5, stored=True, created='2026-12-26 10:00:00')
    await r3.save()

    await service._prune_rows('u1', keep={str(r3.id)})  # noqa: SLF001
    assert await ProducedFile.get(str(r2.id)) is None
    assert sha2 not in blobs._TRANSFERS  # noqa: SLF001
    assert ('produced_files', str(r2.id)) not in blobs._REF_TRANSFERS  # noqa: SLF001
    with blobs._open_db(None) as conn:  # noqa: SLF001
        assert conn.execute('SELECT 1 FROM syncblobs WHERE sha256 = ?', (sha2,)).fetchone() is None


async def test_files_made_invalidates_sha256_and_info_when_server_file_changes(db):
    import hashlib
    import os

    from cognitrix.common import folders as F
    from cognitrix.produced_files import service
    from cognitrix.produced_files.models import ProducedFile

    folder = F.Folder(str(db), F.WRITE, 'work', True)
    target = db / 'payload.json'
    v1_bytes = b'{"version": 1}'
    v1_sha = hashlib.sha256(v1_bytes).hexdigest()
    target.write_bytes(v1_bytes)
    t1 = time.time()
    os.utime(target, (t1, t1))

    refs = await service.files_made(
        owner_id='u1', agent_id='a1', session_id='s-refresh', task_id='', run_id='r1',
        since=t1 - 5, folders=[folder],
    )
    assert [r['name'] for r in refs] == ['payload.json']
    row = await ProducedFile.get(refs[0]['id'])
    assert row is not None and not row.stored

    # First local read describes the shelved server file in place and computes v1 sha256.
    await service.local_path(row)
    row = await ProducedFile.get(str(row.id))
    assert row.sha256 == v1_sha and row.info_json

    # Later turn modifies the same server file on disk.
    v2_bytes = b'{"version": 2, "updated": true}'
    v2_sha = hashlib.sha256(v2_bytes).hexdigest()
    target.write_bytes(v2_bytes)
    t2 = t1 + 10
    os.utime(target, (t2, t2))

    await service.files_made(
        owner_id='u1', agent_id='a1', session_id='s-refresh', task_id='', run_id='r2',
        since=t2 - 5, folders=[folder],
    )
    refreshed = await ProducedFile.get(str(row.id))
    # Stale digest and preview metadata are cleared immediately, even when unstored.
    assert refreshed.sha256 == ''
    assert refreshed.info_json == ''

    # Next local read recomputes the fresh v2 digest.
    await service.local_path(refreshed)
    recomputed = await ProducedFile.get(str(row.id))
    assert recomputed.sha256 == v2_sha

    # Even a direct disk edit outside files_made() invalidates and recomputes on local_path().
    v3_bytes = b'{"version": 3, "direct": true}'
    v3_sha = hashlib.sha256(v3_bytes).hexdigest()
    target.write_bytes(v3_bytes)
    t3 = t2 + 10
    os.utime(target, (t3, t3))

    await service.local_path(recomputed)
    direct = await ProducedFile.get(str(row.id))
    assert direct.sha256 == v3_sha


@pytest.mark.sqlite_only
async def test_mirror_tick_pulls_pinned_local_sandbox_and_pc_files_without_group_peers(db, monkeypatch):
    from types import SimpleNamespace

    from cognitrix.devices import blobs
    from cognitrix.devices.engine import Engine
    from cognitrix.devices.identity import Home
    from cognitrix.produced_files import sources, storage
    from cognitrix.produced_files.models import ProducedFile

    home = Home(db.parent / 'app' / 'devices')
    home.save_group({'id': 'grp-local-pin', 'owner': 'u1', 'joined_at': int(time.time())})
    me = home.identity().id
    db_path = db.parent / 'files.db'
    engine = Engine(db_path, me, 'u1')
    svc = SimpleNamespace(
        home=home,
        engine=engine,
        channels={},
        _closing=False,
        mirror_enabled=lambda: False,
        mirror_budget_mb=lambda: 1024,
        is_peer_mirror=lambda _d: False,
    )
    with blobs._open_db(svc) as conn:  # noqa: SLF001
        blobs.ensure_table(conn)

    sb_row = ProducedFile(
        owner_id='u1', agent_id='a1', session_id='s-pin', name='sandbox-out.csv',
        path='/home/agent/sandbox-out.csv', source='sandbox', mime_type='text/csv',
        kind='sheet', size_bytes=12, made_on=me, stored=False, storage_key='',
    )
    await sb_row.save()

    pc_row = ProducedFile(
        owner_id='u1', agent_id='a1', session_id='s-pin', name='pc-deck.txt',
        path='C:/Users/me/pc-deck.txt', source='pc', device_id='pc-workstation',
        mime_type='text/plain', kind='text', size_bytes=10, made_on=me,
        stored=False, storage_key='',
    )
    await pc_row.save()

    blobs.set_pinned('produced_files', str(sb_row.id), True, owner_id='u1', svc=svc)
    blobs.set_pinned('produced_files', str(pc_row.id), True, owner_id='u1', svc=svc)

    sb_bytes = b'col1,col2\n1,2\n'
    pc_bytes = b'hello-pc!!'
    sb_calls: list[str] = []
    pc_calls: list[tuple[str, str]] = []

    def fake_sandbox_fetch(_ws, path, dest, _max_bytes):
        sb_calls.append(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(sb_bytes)
        return len(sb_bytes)

    async def fake_pc_fetch(device_id, _ctx, path, dest, _max_bytes):
        pc_calls.append((device_id, path))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(pc_bytes)
        return len(pc_bytes)

    monkeypatch.setattr(sources, 'sandbox_fetch', fake_sandbox_fetch)
    monkeypatch.setattr(sources, 'pc_fetch', fake_pc_fetch)
    # Keep SandboxWork construction lightweight without needing Docker.
    import cognitrix.common.sandbox_work as sw
    monkeypatch.setattr(sw, 'SandboxWork', lambda owner, agent: SimpleNamespace(owner=owner, agent=agent))

    stats = await blobs.mirror_tick(svc)
    assert stats['pulled'] == 2
    assert sb_calls == ['/home/agent/sandbox-out.csv']
    assert pc_calls == [('pc-workstation', 'C:/Users/me/pc-deck.txt')]

    sb_after = await ProducedFile.get(str(sb_row.id))
    pc_after = await ProducedFile.get(str(pc_row.id))
    assert sb_after is not None and sb_after.stored and sb_after.storage_key
    assert pc_after is not None and pc_after.stored and pc_after.storage_key
    assert storage.resolve(sb_after.storage_key).read_bytes() == sb_bytes
    assert storage.resolve(pc_after.storage_key).read_bytes() == pc_bytes

    sb_avail = blobs.produced_file_availability(sb_after, svc=svc)
    pc_avail = blobs.produced_file_availability(pc_after, svc=svc)
    assert sb_avail['state'] == 'available_offline' and sb_avail['pinned_offline'] is True
    assert pc_avail['state'] == 'available_offline' and pc_avail['pinned_offline'] is True
