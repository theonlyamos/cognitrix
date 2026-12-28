"""Artifacts: pages agents publish.

- Publish makes a page; publishing again adds a version at the same id.
- Private until shared; view/edit roles; a public link; "share this version".
- Comments, sent to the agent by people who can edit; rate limited.
- The frame is sandboxed and its token is not a sign-in token.
- Page powers need the page to declare them and the viewer to allow them.
- Documents an agent writes are listed with the pages.
"""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException


@pytest.fixture
async def db(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema, settings

    db_file = str(tmp_path / 'artifacts.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()
    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.delenv('COGNITRIX_ARTIFACT_PUBLIC_LINKS', raising=False)
    yield tmp_path


async def _user(name, email):
    from cognitrix.models import User

    await User(name=name, email=email, password='x' * 20).save()
    return await User.find_one({'email': email})


def _ctx(user):
    from cognitrix.common.security import AuthContext

    return AuthContext(user=user)


def _as(user, **kw):
    from cognitrix.tools.utils import ToolExecutionContext, set_execution_context

    return set_execution_context(ToolExecutionContext(user_id=str(user.id), **kw))


AGENT = SimpleNamespace(id='a1', name='Researcher')


async def _tool(name, **params):
    from cognitrix.tools.base import ToolManager

    return (await ToolManager.get_by_name(name).run(**params, parent=AGENT)).outcome


def _page_id(outcome):
    return outcome.entities[0].id


# --- publishing and versions ---------------------------------------------------

async def test_publish_then_update_adds_a_version(db):
    from cognitrix.artifact_pages import store

    amos = await _user('Amos', 'amos@example.com')
    _as(amos, session_id='s1', agent_id='a1')
    first = await _tool('publish_artifact', title='Shortlist', content='<h1>One</h1>')
    assert first.status == 'success' and first.entities[0].type == 'artifact_page'
    pid = _page_id(first)
    second = await _tool('publish_artifact', title='Shortlist', content='<h1>Two</h1>', artifact_id=pid, note='RAM column')
    assert 'version 2' in second.text

    page = await store.get_page(pid)
    assert page.version == 2 and page.session_id == 's1' and page.agent_id == 'a1'
    assert store.read_source(page, 1) == '<h1>One</h1>'
    assert store.read_source(page) == '<h1>Two</h1>'
    assert [v.number for v in await store.versions(page)] == [2, 1]


async def test_same_title_in_the_same_chat_updates_instead_of_duplicating(db):
    from cognitrix.artifact_pages import store

    amos = await _user('Amos', 'amos@example.com')
    _as(amos, session_id='s1')
    one = await _tool('publish_artifact', title='Board', content='a')
    two = await _tool('publish_artifact', title='board', content='b')
    assert _page_id(one) == _page_id(two)
    _as(amos, session_id='s2')
    three = await _tool('publish_artifact', title='Board', content='c')
    assert _page_id(three) != _page_id(one)
    assert len(await store.visible_pages(str(amos.id))) == 2


async def test_task_publish_marks_the_page_live(db):
    from cognitrix.artifact_pages import store

    amos = await _user('Amos', 'amos@example.com')
    _as(amos, task_id='t1', run_id='r1')
    out = await _tool('publish_artifact', title='Deploy health', content='ok')
    _as(amos, task_id='t1', run_id='r2')
    again = await _tool('publish_artifact', title='Deploy health', content='still ok')
    assert _page_id(out) == _page_id(again)
    page = await store.get_page(_page_id(out))
    people, agents = await store.names()
    assert store.project(page, 'owner', people=people, agents=agents)['live'] is True


async def test_bad_input_is_refused(db):
    amos = await _user('Amos', 'amos@example.com')
    _as(amos)
    assert (await _tool('publish_artifact', title='', content='x')).error.code == 'missing_title'
    assert (await _tool('publish_artifact', title='T', content='  ')).error.code == 'empty'
    assert (await _tool('publish_artifact', title='T', content='x', format='pdf')).error.code == 'bad_format'
    big = 'x' * (5 * 1024 * 1024 + 1)
    assert (await _tool('publish_artifact', title='T', content=big)).error.code == 'too_big'
    assert (await _tool('publish_artifact', title='T', content='x', artifact_id='nope')).error.code == 'not_found'


async def test_api_key_and_ownerless_turns_cannot_publish(db):
    from cognitrix.tools.utils import ToolExecutionContext, set_execution_context

    amos = await _user('Amos', 'amos@example.com')
    set_execution_context(ToolExecutionContext())
    assert (await _tool('publish_artifact', title='T', content='x')).error.code == 'no_owner'
    _as(amos, api_key_id='k1')
    assert (await _tool('publish_artifact', title='T', content='x')).error.code == 'no_owner'


async def test_restore_republishes_an_old_version(db):
    from cognitrix.api.routes import artifact_pages as routes

    amos = await _user('Amos', 'amos@example.com')
    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='T', content='one'))
    await _tool('publish_artifact', title='T', content='two', artifact_id=pid)
    out = await routes.restore_version(pid, routes.RestoreBody(version=1), _ctx(amos))
    assert out['version'] == 3
    assert (await routes.page_source(pid, None, _ctx(amos)))['source'] == 'one'


# --- sharing --------------------------------------------------------------------

async def test_private_until_shared_then_roles_apply(db):
    from cognitrix.api.routes import artifact_pages as routes

    amos = await _user('Amos', 'amos@example.com')
    kofi = await _user('Kofi', 'kofi@example.com')
    esi = await _user('Esi', 'esi@example.com')
    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='T', content='one'))

    with pytest.raises(HTTPException) as err:
        await routes.get_page(pid, _ctx(kofi))
    assert err.value.status_code == 404
    assert (await routes.list_artifacts(_ctx(kofi)))['pages'] == []

    await routes.set_sharing(pid, routes.SharingUpdate(people=[
        routes.ShareEntry(user_id=str(kofi.id), role='view'),
        routes.ShareEntry(user_id=str(esi.id), role='edit'),
    ]), _ctx(amos))
    assert (await routes.get_page(pid, _ctx(kofi)))['role'] == 'view'
    assert (await routes.get_page(pid, _ctx(esi)))['role'] == 'edit'
    # Only the owner shares, pins or deletes.
    for call in (
        lambda: routes.get_sharing(pid, _ctx(esi)),
        lambda: routes.delete_page(pid, _ctx(esi)),
        lambda: routes.update_page(pid, routes.PageUpdate(pinned=True), _ctx(esi)),
        lambda: routes.restore_version(pid, routes.RestoreBody(version=1), _ctx(kofi)),
    ):
        with pytest.raises(HTTPException) as err:
            await call()
        assert err.value.status_code == 403

    # An editor's agent may update it; a viewer's may not.
    _as(esi)
    assert (await _tool('publish_artifact', title='T', content='two', artifact_id=pid)).status == 'success'
    _as(kofi)
    assert (await _tool('publish_artifact', title='T', content='three', artifact_id=pid)).error.code == 'not_found'
    assert (await _tool('read_artifact', artifact_id=pid)).status == 'success'


async def test_viewers_stay_on_the_shared_version(db):
    from cognitrix.api.routes import artifact_pages as routes

    amos = await _user('Amos', 'amos@example.com')
    kofi = await _user('Kofi', 'kofi@example.com')
    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='T', content='one'))
    await routes.set_sharing(pid, routes.SharingUpdate(everyone='view', share_version=1), _ctx(amos))
    await _tool('publish_artifact', title='T', content='two', artifact_id=pid)

    assert (await routes.page_source(pid, None, _ctx(kofi)))['source'] == 'one'
    with pytest.raises(HTTPException):
        await routes.page_source(pid, 2, _ctx(kofi))
    assert (await routes.page_source(pid, None, _ctx(amos)))['source'] == 'two'
    seen = await routes.get_page(pid, _ctx(kofi))
    assert seen['viewer_version'] == 1 and [v['number'] for v in seen['versions']] == [1]

    # The viewer's own agent gets the shared version too, never a newer one.
    _as(kofi)
    read = await _tool('read_artifact', artifact_id=pid)
    assert read.status == 'success' and 'one' in read.text and 'two' not in read.text
    assert (await _tool('read_artifact', artifact_id=pid, version=2)).status != 'success'
    _as(amos)
    assert 'two' in (await _tool('read_artifact', artifact_id=pid)).text

    await routes.set_sharing(pid, routes.SharingUpdate(share_version=0), _ctx(amos))
    assert (await routes.page_source(pid, None, _ctx(kofi)))['source'] == 'two'


async def test_public_link_and_server_switch(db, monkeypatch):
    from cognitrix.api.routes import artifact_pages as routes

    amos = await _user('Amos', 'amos@example.com')
    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='Notes', content='# Hi', format='markdown'))
    view = await routes.set_sharing(pid, routes.SharingUpdate(public=True), _ctx(amos))
    token = view['public_url'].rsplit('/', 1)[1]
    assert view['public'] and len(token) >= 24

    info = await routes.public_page(token)
    assert info['title'] == 'Notes' and info['owner'] == 'Amos'
    html = (await routes.public_frame(token, info['version'])).body.decode()
    assert 'marked' in html and '# Hi' in html
    with pytest.raises(HTTPException):
        await routes.public_frame(token, 99)

    # Turned off for the whole server: existing links stop, and come back with it.
    monkeypatch.setenv('COGNITRIX_ARTIFACT_PUBLIC_LINKS', 'off')
    with pytest.raises(HTTPException):
        await routes.public_page(token)
    with pytest.raises(HTTPException):
        await routes.set_sharing(pid, routes.SharingUpdate(public=True), _ctx(amos))
    monkeypatch.delenv('COGNITRIX_ARTIFACT_PUBLIC_LINKS')
    assert (await routes.public_page(token))['title'] == 'Notes'

    await routes.set_sharing(pid, routes.SharingUpdate(public=False), _ctx(amos))
    with pytest.raises(HTTPException):
        await routes.public_page(token)


# --- the frame ------------------------------------------------------------------

async def test_frame_is_sandboxed_and_its_token_is_not_a_login(db):
    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import frame
    from cognitrix.common.security import create_access_token, verify_token

    amos = await _user('Amos', 'amos@example.com')
    kofi = await _user('Kofi', 'kofi@example.com')
    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='T',
                               content='<!doctype html><html><head><title>x</title></head><body>hi</body></html>'))
    url = (await routes.frame_url(pid, None, _ctx(amos)))['url']
    token = url.rsplit('/', 1)[1]
    response = await routes.page_frame(token)
    csp = response.headers['content-security-policy']
    assert 'sandbox allow-scripts' in csp and 'allow-same-origin' not in csp
    assert "connect-src 'none'" in csp and "frame-ancestors 'self'" in csp
    body = response.body.decode()
    assert body.index('window.cognitrix') < body.index('<title>x</title>')

    assert await verify_token(token) is None
    assert frame.read_token(create_access_token({'sub': 'amos@example.com'})) is None
    assert frame.read_token('junk') is None
    # A token minted for someone who lost access stops working.
    stale = frame.frame_token(pid, 1, str(kofi.id))
    with pytest.raises(HTTPException):
        await routes.page_frame(stale)


def test_fragments_and_markdown_get_a_document():
    from cognitrix.artifact_pages import frame

    doc = frame.render('<p>hello</p>', 'html', 'A <b>title</b>')
    assert doc.startswith('<!doctype html>') and '<p>hello</p>' in doc and 'A &lt;b&gt;title' in doc
    md = frame.render('</script><script>alert(1)</script>', 'markdown', 'T')
    assert '</script><script>alert(1)' not in md


# --- comments -------------------------------------------------------------------

async def test_comments_threads_resolve_and_alerts(db, monkeypatch):
    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import comments
    from cognitrix.tasks.automation import AgentNotification

    sent = []

    async def fake_send(page, comment):
        sent.append(comment.body)
        return 'sent'

    asked = []

    async def fake_answer(page, comment):
        asked.append(comment.body)
        return 'asked'

    monkeypatch.setattr(comments, 'send_to_agent', fake_send)
    monkeypatch.setattr(comments, 'answer_viewer', fake_answer)
    amos = await _user('Amos', 'amos@example.com')
    kofi = await _user('Kofi', 'kofi@example.com')
    _as(amos, session_id='s1', agent_id='a1')
    pid = _page_id(await _tool('publish_artifact', title='T', content='one'))
    await routes.set_sharing(pid, routes.SharingUpdate(everyone='view'), _ctx(amos))

    # A viewer comments; asking for the agent gets an answer in the thread (no tools, no
    # change to the page), never a wake of the owner's agent in its chat.
    out = await routes.add_comment(pid, routes.CommentBody(
        body='Looks high', anchor={'x': 0.5, 'y': 2, 'text': '780 MB', 'junk': 1}, send_to_agent=True), _ctx(kofi))
    thread = out['threads'][0]
    assert thread['anchor'] == {'x': 0.5, 'y': 1.0, 'text': '780 MB'} and not thread['sent_to_agent']
    assert sent == [] and asked == ['Looks high'] and out['agent'] == 'asked'
    alerts = await AgentNotification.find({'user_id': str(amos.id)})
    assert len(alerts) == 1 and 'Kofi commented on T' in alerts[0].title and f'/artifacts/{pid}' in alerts[0].link

    # The owner replies with @agent: that goes to the agent.
    out = await routes.add_comment(pid, routes.CommentBody(body='@agent rerun it', thread_id=thread['id']), _ctx(amos))
    assert sent == ['@agent rerun it'] and out['threads'][0]['replies'][0]['sent_to_agent']

    # The agent answers and resolves with its tool.
    reply = await _tool('artifact_comments', artifact_id=pid, action='reply', thread_id=thread['id'], text='Fixed in v2')
    assert reply.status == 'success'
    await _tool('artifact_comments', artifact_id=pid, action='resolve', thread_id=thread['id'])
    listing = (await routes.list_comments(pid, _ctx(kofi)))['threads'][0]
    assert listing['resolved'] and listing['replies'][-1]['is_agent'] and listing['replies'][-1]['author_name'] == 'Researcher'
    assert any('Researcher commented' in a.title for a in await AgentNotification.find({'user_id': str(kofi.id)}))
    assert 'thread' in (await _tool('artifact_comments', artifact_id=pid)).text

    # A new reply reopens it.
    await routes.add_comment(pid, routes.CommentBody(body='One more thing', thread_id=thread['id']), _ctx(kofi))
    assert not (await routes.list_comments(pid, _ctx(kofi)))['threads'][0]['resolved']


async def test_sending_to_the_agent_is_rate_limited(db, monkeypatch):
    from cognitrix.artifact_pages import comments, store

    amos = await _user('Amos', 'amos@example.com')
    _as(amos, agent_id='a1')
    pid = _page_id(await _tool('publish_artifact', title='T', content='one'))
    page = await store.get_page(pid)
    delivered = []

    async def fake_deliver(page):
        # What the agent gets: every comment that was waiting, as one message.
        delivered.extend(comments._waiting.pop(str(page.id), []))

    monkeypatch.setattr(comments, '_deliver', fake_deliver)
    monkeypatch.setattr(comments, 'MAX_SENT_PER_HOUR', 2)
    comments._sent.clear()
    comments._waiting.clear()
    row = await comments.add(page, author_id=str(amos.id), author_name='Amos', body='please fix')
    assert await comments.send_to_agent(page, row) == 'sent'
    assert await comments.send_to_agent(page, row) == 'sent'
    assert 'Not sent' in await comments.send_to_agent(page, row)
    import asyncio

    await asyncio.sleep(0)
    assert len(delivered) == 2 and f'artifact_id {pid}' in delivered[0] and 'please fix' in delivered[0]


def test_mentions():
    from cognitrix.artifact_pages.comments import mentions_agent

    assert mentions_agent('@agent fix this')
    assert mentions_agent('hey @Researcher can you', 'Researcher')
    assert not mentions_agent('mail me at a@agent.com')
    assert not mentions_agent('no mention', 'Researcher')


# --- page powers ----------------------------------------------------------------

async def test_powers_need_declaring_and_allowing(db):
    from cognitrix.api.routes import artifact_pages as routes

    amos = await _user('Amos', 'amos@example.com')
    kofi = await _user('Kofi', 'kofi@example.com')
    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='T', content='one', powers=['data', 'storage', 'bogus']))
    await routes.set_sharing(pid, routes.SharingUpdate(everyone='view'), _ctx(amos))
    assert (await routes.get_page(pid, _ctx(amos)))['powers'] == ['data']

    call = routes.BridgeCall(kind='data.set', payload={'key': 'k', 'value': '"v"', 'shared': True})
    with pytest.raises(HTTPException) as err:
        await routes.bridge(pid, call, _ctx(amos))
    assert err.value.status_code == 403 and 'not allowed' in err.value.detail
    with pytest.raises(HTTPException) as err:
        await routes.bridge(pid, routes.BridgeCall(kind='ask', payload={'prompt': 'hi'}), _ctx(amos))
    assert 'did not ask' in err.value.detail

    assert (await routes.set_consent(pid, routes.ConsentBody(allowed=['data', 'ask']), _ctx(amos)))['allowed'] == ['data']
    await routes.set_consent(pid, routes.ConsentBody(allowed=['data']), _ctx(kofi))
    await routes.bridge(pid, call, _ctx(amos))
    await routes.bridge(pid, routes.BridgeCall(kind='data.set', payload={'key': 'mine', 'value': '1'}), _ctx(amos))

    get = lambda key, shared, who: routes.bridge(  # noqa: E731
        pid, routes.BridgeCall(kind='data.get', payload={'key': key, 'shared': shared}), _ctx(who))
    assert (await get('k', True, kofi))['value'] == '"v"'
    assert (await get('mine', False, kofi))['value'] is None
    assert (await get('mine', False, amos))['value'] == '1'
    await routes.bridge(pid, routes.BridgeCall(kind='data.remove', payload={'key': 'k', 'shared': True}), _ctx(kofi))
    assert (await routes.bridge(pid, routes.BridgeCall(kind='data.list', payload={'shared': True}), _ctx(amos)))['value'] == {}

    # A new version that drops the power takes it away.
    await _tool('publish_artifact', title='T', content='two', artifact_id=pid, powers=[])
    with pytest.raises(HTTPException):
        await get('mine', False, amos)


async def test_data_limits(db, monkeypatch):
    from cognitrix.artifact_pages import store

    amos = await _user('Amos', 'amos@example.com')
    page, _ = await store.publish(user_key=str(amos.id), title='T', content='x', powers=['data'])
    monkeypatch.setattr(store, 'MAX_DATA_KEYS', 2)
    await store.data_set(page, str(amos.id), 'shared', 'a', '1')
    await store.data_set(page, str(amos.id), 'shared', 'b', '1')
    with pytest.raises(store.PageError):
        await store.data_set(page, str(amos.id), 'shared', 'c', '1')
    with pytest.raises(store.PageError):
        await store.data_set(page, str(amos.id), 'shared', 'a', 'x' * (store.MAX_DATA_VALUE + 1))


# --- files and images in the list ----------------------------------------------

async def test_written_documents_are_listed_but_code_is_not(db):
    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import store

    amos = await _user('Amos', 'amos@example.com')
    kofi = await _user('Kofi', 'kofi@example.com')
    report = db / 'report.md'
    report.write_text('# Report')
    script = db / 'run.py'
    script.write_text('print(1)')
    assert store.written_path('Write', f'Written to file: {report}\nSize: 8 bytes') == str(report)
    assert store.written_path('Write', 'Error: nope') is None
    assert store.written_path('Read', f'Written to file: {report}') is None
    for path in (report, script, report):
        await store.record_written_file(owner_id=str(amos.id), path=str(path), agent_id='a1', session_id='s1')

    files = (await routes.list_artifacts(_ctx(amos)))['files']
    assert [f['title'] for f in files] == ['report.md'] and files[0]['mime_type'] == 'text/markdown'
    # A chat's side panel asks for just what that chat made.
    assert [f['title'] for f in (await routes.list_artifacts(_ctx(amos), session_id='s1'))['files']] == ['report.md']
    assert (await routes.list_artifacts(_ctx(amos), session_id='s2'))['files'] == []
    assert (await routes.list_artifacts(_ctx(kofi)))['files'] == []
    with pytest.raises(HTTPException):
        await routes.get_file(files[0]['id'], False, _ctx(kofi))
    assert str((await routes.get_file(files[0]['id'], False, _ctx(amos))).path) == str(report)

    made = await routes.publish_file(files[0]['id'], None, _ctx(amos))
    assert (await routes.page_source(made['id'], None, _ctx(amos)))['source'] == '# Report'
    await routes.forget_file(files[0]['id'], _ctx(amos))
    assert report.exists() and (await routes.list_artifacts(_ctx(amos)))['files'] == []


async def test_list_artifacts_returns_delivered_media_and_deduplicates_written_docs(db):
    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import store
    from cognitrix.produced_files.models import ProducedFile

    amos = await _user('Amos', 'amos@example.com')
    kofi = await _user('Kofi', 'kofi@example.com')
    report = db / 'report.md'
    report.write_text('# Report')
    draft = db / 'draft.md'
    draft.write_text('# Draft')
    clip_video = db / 'demo.mp4'
    clip_video.write_bytes(b'video')
    clip_audio = db / 'voice.mp3'
    clip_audio.write_bytes(b'audio')
    photo = db / 'photo.png'
    photo.write_bytes(b'png')
    kofi_video = db / 'kofi.mp4'
    kofi_video.write_bytes(b'kofi')

    await store.record_written_file(owner_id=str(amos.id), path=str(report), agent_id='a1', session_id='s1')
    await store.record_written_file(owner_id=str(amos.id), path=str(draft), agent_id='a1', session_id='s1')

    rows = [
        ProducedFile(owner_id=str(amos.id), agent_id='a1', session_id='s1', name='report.md', path=str(report),
                     mime_type='text/markdown', kind='text', size_bytes=8, shared=True, shown=True,
                     created='2026-11-12 09:00:00'),
        ProducedFile(owner_id=str(amos.id), agent_id='a1', session_id='s1', name='demo.mp4', path=str(clip_video),
                     mime_type='video/mp4', kind='video', size_bytes=5, shared=True, shown=True,
                     created='2026-11-12 10:00:00'),
        ProducedFile(owner_id=str(amos.id), agent_id='a1', task_id='t1', name='voice.mp3', path=str(clip_audio),
                     mime_type='audio/mpeg', kind='audio', size_bytes=5, shared=True, shown=True,
                     created='2026-11-12 11:00:00'),
        ProducedFile(owner_id=str(amos.id), agent_id='a1', session_id='s2', name='photo.png', path=str(photo),
                     mime_type='image/png', kind='image', size_bytes=3, shared=True, shown=True,
                     created='2026-11-12 10:30:00'),
        ProducedFile(owner_id=str(amos.id), agent_id='a1', session_id='s1', name='hidden.mp4', path=str(clip_video),
                     mime_type='video/mp4', kind='video', size_bytes=5, shared=False, shown=False,
                     created='2026-11-12 12:00:00'),
        ProducedFile(owner_id=str(kofi.id), agent_id='a1', session_id='s9', name='kofi.mp4', path=str(kofi_video),
                     mime_type='video/mp4', kind='video', size_bytes=4, shared=True, shown=True,
                     created='2026-11-12 13:00:00'),
    ]
    for row in rows:
        await row.save()

    listed = await routes.list_artifacts(_ctx(amos))
    assert [d['name'] for d in listed['delivered']] == ['voice.mp3', 'photo.png', 'demo.mp4', 'report.md']
    assert [d['kind'] for d in listed['delivered']] == ['audio', 'image', 'video', 'text']
    assert [f['title'] for f in listed['files']] == ['draft.md']

    by_session = await routes.list_artifacts(_ctx(amos), session_id='s1')
    assert [d['name'] for d in by_session['delivered']] == ['demo.mp4', 'report.md']
    assert [f['title'] for f in by_session['files']] == ['draft.md']

    by_task = await routes.list_artifacts(_ctx(amos), task_id='t1')
    assert [d['name'] for d in by_task['delivered']] == ['voice.mp3']
    assert by_task['files'] == []

    other = await routes.list_artifacts(_ctx(kofi))
    assert [d['name'] for d in other['delivered']] == ['kofi.mp4']


async def test_delete_removes_everything(db):
    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import store
    from cognitrix.artifact_pages.models import ArtifactComment, ArtifactVersion

    amos = await _user('Amos', 'amos@example.com')
    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='T', content='one'))
    await routes.add_comment(pid, routes.CommentBody(body='hello'), _ctx(amos))
    folder = store.page_dir(pid)
    assert folder.is_dir()
    await routes.delete_page(pid, _ctx(amos))
    assert not folder.exists()
    assert not await ArtifactVersion.find({'page_id': pid}) and not await ArtifactComment.find({'page_id': pid})


async def test_pin_shows_on_the_dashboard_list(db):
    from cognitrix.api.routes import artifact_pages as routes

    amos = await _user('Amos', 'amos@example.com')
    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='T', content='one'))
    assert (await routes.pinned(_ctx(amos)))['pages'] == []
    await routes.update_page(pid, routes.PageUpdate(pinned=True, title='  New   name '), _ctx(amos))
    pinned = (await routes.pinned(_ctx(amos)))['pages']
    assert pinned[0]['title'] == 'New name' and pinned[0]['frame_url'].startswith('/api/v1/artifact-frame/')


def test_artifact_tools_do_not_ask_for_approval():
    """Publishing makes a page only its owner can see, so it never needs a yes."""
    from cognitrix.safety.destructive_ops import DestructiveOpDetector, RiskLevel

    for name in ('Publish Artifact', 'Read Artifact', 'Artifact Comments'):
        assert DestructiveOpDetector().analyze(name, {}).risk_level == RiskLevel.LOW


async def test_pruning_keeps_the_version_viewers_are_held_on(db, monkeypatch):
    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import store

    monkeypatch.setattr(store, 'MAX_VERSIONS_KEPT', 2)
    amos = await _user('Amos', 'amos@example.com')
    kofi = await _user('Kofi', 'kofi@example.com')
    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='T', content='v1'))
    await routes.set_sharing(pid, routes.SharingUpdate(everyone='view', share_version=1), _ctx(amos))
    for n in range(2, 7):
        await _tool('publish_artifact', title='T', content=f'v{n}', artifact_id=pid)

    assert (await routes.page_source(pid, None, _ctx(kofi)))['source'] == 'v1'
    page = await store.get_page(pid)
    with pytest.raises(store.PageError):
        store.read_source(page, 2)  # an old version nobody is held on is gone


def test_pages_may_only_call_app_tools_that_change_nothing():
    """The rule the apps power uses: an undoable change is still a change."""
    from cognitrix.safety.destructive_ops import mcp_only_reads

    assert mcp_only_reads('list_issues', None) and mcp_only_reads('anything', {'readOnlyHint': True})
    for name in ('create_issue', 'update_record', 'add_label', 'send_message'):
        assert not mcp_only_reads(name, None)


async def test_app_errors_reach_the_page_as_a_plain_failure(db, monkeypatch):
    """What an app said when it failed stays in the log, not in the page."""
    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import store
    from cognitrix.mcp import apps, client, registry

    config = SimpleNamespace(name='Tracker', key='tracker')
    results = iter(['Error: token abc123 rejected by upstream', '{"items": [1, 2]}', 'plain text'])

    async def my_apps(me):
        return [config]

    async def call_tool(*_a, **_k):
        return next(results)

    monkeypatch.setattr(routes, '_my_apps', my_apps)
    monkeypatch.setattr(client, 'get_dynamic_client', lambda: _none())
    monkeypatch.setattr(registry, 'prepare', lambda *_a: _none())
    monkeypatch.setattr(registry, 'matches', lambda c, app: True)
    monkeypatch.setattr(apps, 'list_tools', lambda *_a: _value([{'name': 'list_issues'}]))
    monkeypatch.setattr(apps, 'call_tool', call_tool)

    with pytest.raises(store.PageError) as failed:
        await routes._apps_call('u1', 'Tracker', 'list_issues', {})
    assert 'abc123' not in failed.value.message and failed.value.status == 502
    assert await routes._apps_call('u1', 'Tracker', 'list_issues', {}) == {'items': [1, 2]}
    assert await routes._apps_call('u1', 'Tracker', 'list_issues', {}) == 'plain text'


async def _none():
    return None


async def _value(value):
    return value


async def test_a_viewer_question_is_answered_from_the_version_they_see(db, monkeypatch):
    from cognitrix.agents import access
    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import comments, store
    from cognitrix.sessions import side_questions

    amos = await _user('Amos', 'amos@example.com')
    kofi = await _user('Kofi', 'kofi@example.com')
    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='T', content='the shared plan'))
    await routes.set_sharing(pid, routes.SharingUpdate(everyone='view', share_version=1), _ctx(amos))
    await _tool('publish_artifact', title='T', content='the unannounced price change', artifact_id=pid)
    page = await store.get_page(pid)
    await store.ArtifactPage.update_one({'id': pid}, {'agent_id': 'a1'})
    seen = []

    async def llm(messages, stream=False):
        seen.append(messages[1]['content'])
        return SimpleNamespace(llm_response='It says the shared plan.', error=None)

    async def agent(owner, agent_id=None):
        return AGENT

    monkeypatch.setattr(access, 'find_visible_agent', agent)
    monkeypatch.setattr(side_questions, '_load_llm', lambda a: llm)
    question = await comments.add(page, author_id=str(kofi.id), author_name='Kofi', body='What does it say?')
    await comments._answer(page, question)
    assert 'the shared plan' in seen[0] and 'price change' not in seen[0]
    assert [r.body for r in await comments.thread_rows(pid)][-1] == 'It says the shared plan.'

    # Access taken away while the model was answering: nothing is posted.
    async def slow(messages, stream=False):
        await routes.set_sharing(pid, routes.SharingUpdate(everyone='none'), _ctx(amos))
        return SimpleNamespace(llm_response='Too late.', error=None)

    monkeypatch.setattr(side_questions, '_load_llm', lambda a: slow)
    await comments._answer(await store.get_page(pid), question)
    assert 'Too late.' not in [r.body for r in await comments.thread_rows(pid)]


async def test_viewer_cannot_bypass_share_version_or_pin_offline_and_concurrent_frame_restore_work(db):
    from fastapi import HTTPException

    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import store
    from cognitrix.artifact_pages.models import ArtifactVersion

    amos = await _user('Amos', 'amos2@example.com')
    kofi = await _user('Kofi', 'kofi2@example.com')
    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='Spec', content='<h1>Shared v1</h1>'))
    await routes.set_sharing(pid, routes.SharingUpdate(everyone='view', share_version=1), _ctx(amos))
    await _tool('publish_artifact', title='Spec', content='<h1>Secret v2</h1>', artifact_id=pid)

    page = await store.get_page(pid)
    v2_id = page.head_version_id
    assert v2_id

    # View-only user does not receive draft head_version_id and cannot pivot via ?version_id=...
    viewer_page = await routes.get_page(pid, _ctx(kofi))
    assert viewer_page['head_version_id'] == ''
    assert viewer_page['viewer_version'] == 1
    with pytest.raises(HTTPException) as exc_src:
        await routes.page_source(pid, v=1, version_id=v2_id, ctx=_ctx(kofi))
    assert exc_src.value.status_code == 404
    with pytest.raises(HTTPException) as exc_num:
        await routes.page_source(pid, v=1, version_id='2', ctx=_ctx(kofi))
    assert exc_num.value.status_code == 404
    with pytest.raises(HTTPException) as exc_frm:
        await routes.frame_url(pid, v=1, version_id=v2_id, ctx=_ctx(kofi))
    assert exc_frm.value.status_code == 404

    # Non-owner cannot pin/unpin the owner's offline cache.
    with pytest.raises(HTTPException) as exc_pin:
        await routes.pin_offline(pid, routes.PinOfflineBody(pinned=True), ctx=_ctx(kofi))
    assert exc_pin.value.status_code == 403

    # Concurrent sibling version sharing number 2 can be previewed in /frame and restored distinctly.
    sibling_html = '<h1>Sibling v2 from Studio PC</h1>'
    sibling = ArtifactVersion(
        page_id=pid, number=2, size_bytes=len(sibling_html),
        sha256='0' * 64, note='Studio edit', made_on='dev-studio', created='2026-12-26 09:00:00',
    )
    await sibling.save()
    store.version_source_path(pid, str(sibling.id)).write_text(sibling_html, encoding='utf-8')

    framed = await routes.frame_url(pid, v=2, version_id=str(sibling.id), ctx=_ctx(amos))
    assert framed['version_id'] == str(sibling.id)
    token = framed['url'].rsplit('/', 1)[-1]
    rendered = await routes.page_frame(token)
    assert 'Sibling v2 from Studio PC' in rendered.body.decode('utf-8')
    assert 'Secret v2' not in rendered.body.decode('utf-8')

    restored = await routes.restore_version(
        pid, routes.RestoreBody(version=2, version_id=str(sibling.id)), ctx=_ctx(amos),
    )
    assert restored['version'] == 3
    latest_src = await routes.page_source(pid, ctx=_ctx(amos))
    assert latest_src['source'] == sibling_html


async def test_c1_viewer_cannot_pivot_to_concurrent_sibling_at_shared_version(db):
    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import store
    from cognitrix.artifact_pages.models import ArtifactVersion

    amos = await _user('Amos', 'amos_c1@example.com')
    kofi = await _user('Kofi', 'kofi_c1@example.com')
    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='Doc', content='<h1>v1-canon</h1>'))
    page = await store.get_page(pid)
    v1_canon_id = page.head_version_id

    # Create an older concurrent sibling at number=1 alongside v1_canon.
    v1_sib_html = '<h1>v1-older-sibling</h1>'
    v1_sib = ArtifactVersion(
        page_id=pid, number=1, size_bytes=len(v1_sib_html), sha256='1' * 64,
        note='Older sibling', created='2020-01-01 00:00:00',
    )
    await v1_sib.save()
    store.version_source_path(pid, str(v1_sib.id)).write_text(v1_sib_html, encoding='utf-8')

    # Publish v2 (head) + add a concurrent sibling at number=2.
    await _tool('publish_artifact', title='Doc', content='<h1>v2-head</h1>', artifact_id=pid)
    page = await store.get_page(pid)
    v2_head_id = page.head_version_id
    v2_sib_html = '<h1>v2-sibling</h1>'
    v2_sib = ArtifactVersion(
        page_id=pid, number=2, size_bytes=len(v2_sib_html), sha256='2' * 64,
        note='Concurrent v2', created='2099-01-01 00:00:00',
    )
    await v2_sib.save()
    store.version_source_path(pid, str(v2_sib.id)).write_text(v2_sib_html, encoding='utf-8')

    # Case A: share_version=0 -> shown == page.version == 2 -> canonical is head_version_id (v2_head_id),
    # even though v2_sib has a newer created timestamp.
    await routes.set_sharing(pid, routes.SharingUpdate(everyone='view', share_version=0), _ctx(amos))
    page = await store.get_page(pid)
    assert str((await store.viewer_version_row(page, 'view')).id) == v2_head_id
    seen = await routes.get_page(pid, _ctx(kofi))
    assert [v['id'] for v in seen['versions']] == [v2_head_id]
    src_default = await routes.page_source(pid, None, _ctx(kofi))
    assert src_default['version_id'] == v2_head_id and src_default['source'] == '<h1>v2-head</h1>'
    src_explicit = await routes.page_source(pid, v=2, version_id=v2_head_id, ctx=_ctx(kofi))
    assert src_explicit['source'] == '<h1>v2-head</h1>'

    for call in (
        lambda: routes.page_source(pid, v=2, version_id=str(v2_sib.id), ctx=_ctx(kofi)),
        lambda: routes.page_source(pid, v=None, version_id=str(v2_sib.id), ctx=_ctx(kofi)),
        lambda: routes.frame_url(pid, v=2, version_id=str(v2_sib.id), ctx=_ctx(kofi)),
        lambda: routes.add_comment(pid, routes.CommentBody(body='hi', version=2, version_id=str(v2_sib.id)), _ctx(kofi)),
    ):
        with pytest.raises(HTTPException) as exc:
            await call()
        assert exc.value.status_code == 404

    # Case B: share_version=1 -> shown == 1 < page.version -> canonical is newest (created, id) row at 1 (v1_canon_id).
    await routes.set_sharing(pid, routes.SharingUpdate(share_version=1), _ctx(amos))
    page = await store.get_page(pid)
    assert str((await store.viewer_version_row(page, 'view')).id) == v1_canon_id
    seen_v1 = await routes.get_page(pid, _ctx(kofi))
    assert [v['id'] for v in seen_v1['versions']] == [v1_canon_id]
    src_v1 = await routes.page_source(pid, None, _ctx(kofi))
    assert src_v1['version_id'] == v1_canon_id and src_v1['source'] == '<h1>v1-canon</h1>'

    for call in (
        lambda: routes.page_source(pid, v=1, version_id=str(v1_sib.id), ctx=_ctx(kofi)),
        lambda: routes.frame_url(pid, v=1, version_id=str(v1_sib.id), ctx=_ctx(kofi)),
        lambda: routes.add_comment(pid, routes.CommentBody(body='hi', version=1, version_id=str(v1_sib.id)), _ctx(kofi)),
    ):
        with pytest.raises(HTTPException) as exc:
            await call()
        assert exc.value.status_code == 404


async def test_w1_retained_concurrent_version_above_page_version_works_for_editors(db):
    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import store
    from cognitrix.artifact_pages.models import ArtifactVersion

    amos = await _user('Amos', 'amos_w1@example.com')
    esi = await _user('Esi', 'esi_w1@example.com')
    kofi = await _user('Kofi', 'kofi_w1@example.com')
    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='Plan', content='<h1>v1</h1>'))
    await _tool('publish_artifact', title='Plan', content='<h1>v2-head</h1>', artifact_id=pid)
    await routes.set_sharing(pid, routes.SharingUpdate(people=[
        routes.ShareEntry(user_id=str(esi.id), role='edit'),
        routes.ShareEntry(user_id=str(kofi.id), role='view'),
    ]), _ctx(amos))

    # Simulate a retained concurrent version from another device whose number (3) > page.version (2).
    retained_html = '<h1>Retained concurrent v3</h1>'
    retained = ArtifactVersion(
        page_id=pid, number=3, size_bytes=len(retained_html), sha256='3' * 64,
        note='Offline branch v3', made_on='dev-other', created='2026-12-26 10:00:00',
    )
    await retained.save()
    store.version_source_path(pid, str(retained.id)).write_text(retained_html, encoding='utf-8')

    # Preview (/frame + page_frame), /source, POST /comments, and restore_version all work for editor & owner.
    for actor in (amos, esi):
        framed = await routes.frame_url(pid, v=3, version_id=str(retained.id), ctx=_ctx(actor))
        assert framed['version'] == 3 and framed['version_id'] == str(retained.id)
        rendered = await routes.page_frame(framed['url'].rsplit('/', 1)[-1])
        assert 'Retained concurrent v3' in rendered.body.decode('utf-8')

        src = await routes.page_source(pid, v=None, version_id=str(retained.id), ctx=_ctx(actor))
        assert src['version'] == 3 and src['version_id'] == str(retained.id) and src['source'] == retained_html

    commented = await routes.add_comment(
        pid, routes.CommentBody(body='Reviewing retained v3', version=3, version_id=str(retained.id)), _ctx(esi),
    )
    assert commented['threads'][0]['version'] == 3
    assert commented['threads'][0]['version_id'] == str(retained.id)

    # Mismatched v and version_id still rejected with 404, and viewer cannot access retained v3.
    with pytest.raises(HTTPException) as exc_mismatch:
        await routes.page_source(pid, v=2, version_id=str(retained.id), ctx=_ctx(amos))
    assert exc_mismatch.value.status_code == 404
    with pytest.raises(HTTPException) as exc_viewer:
        await routes.page_source(pid, v=3, version_id=str(retained.id), ctx=_ctx(kofi))
    assert exc_viewer.value.status_code == 404

    restored = await routes.restore_version(
        pid, routes.RestoreBody(version=3, version_id=str(retained.id)), ctx=_ctx(esi),
    )
    assert restored['version'] == 3
    assert (await routes.page_source(pid, ctx=_ctx(amos)))['source'] == retained_html


async def test_w2_page_frame_revalidates_version_after_downgrade_or_share_version_change(db):
    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import frame, store
    from cognitrix.artifact_pages.models import ArtifactVersion

    amos = await _user('Amos', 'amos_w2@example.com')
    kofi = await _user('Kofi', 'kofi_w2@example.com')
    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='Draft', content='<h1>Shared v1</h1>'))
    await _tool('publish_artifact', title='Draft', content='<h1>Secret v2</h1>', artifact_id=pid)
    await routes.set_sharing(pid, routes.SharingUpdate(people=[
        routes.ShareEntry(user_id=str(kofi.id), role='edit'),
    ]), _ctx(amos))

    # Kofi mints a valid frame token for v2 while having edit access.
    v2_url = (await routes.frame_url(pid, None, _ctx(kofi)))['url']
    v2_token = v2_url.rsplit('/', 1)[-1]
    assert 'Secret v2' in (await routes.page_frame(v2_token)).body.decode('utf-8')

    # Owner downgrades Kofi to view and locks share_version=1: old v2 token must now 404.
    await routes.set_sharing(pid, routes.SharingUpdate(
        people=[routes.ShareEntry(user_id=str(kofi.id), role='view')], share_version=1,
    ), _ctx(amos))
    with pytest.raises(HTTPException) as exc_downgraded:
        await routes.page_frame(v2_token)
    assert exc_downgraded.value.status_code == 404

    # A forged/stale token pointing to a non-canonical sibling at v1 also fails with 404.
    sib = ArtifactVersion(
        page_id=pid, number=1, size_bytes=12, sha256='4' * 64, created='2020-01-01 00:00:00',
    )
    await sib.save()
    store.version_source_path(pid, str(sib.id)).write_text('<h1>v1-sib</h1>', encoding='utf-8')
    sib_token = frame.frame_token(pid, 1, str(kofi.id), version_id=str(sib.id))
    with pytest.raises(HTTPException) as exc_sib:
        await routes.page_frame(sib_token)
    assert exc_sib.value.status_code == 404

    # Valid v1 token for Kofi still renders Shared v1.
    v1_url = (await routes.frame_url(pid, None, _ctx(kofi)))['url']
    assert 'Shared v1' in (await routes.page_frame(v1_url.rsplit('/', 1)[-1])).body.decode('utf-8')


async def test_w3_viewer_and_editor_do_not_see_owner_device_topology_or_availability(db, monkeypatch):
    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import store
    from cognitrix.artifact_pages.models import ArtifactVersion
    from cognitrix.devices import blobs, turns

    amos = await _user('Amos', 'amos_w3@example.com')
    esi = await _user('Esi', 'esi_w3@example.com')
    kofi = await _user('Kofi', 'kofi_w3@example.com')
    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='Topology', content='<h1>v1</h1>'))
    await _tool('publish_artifact', title='Topology', content='<h1>v2</h1>', artifact_id=pid)
    page = await store.get_page(pid)
    await ArtifactVersion.update_one({'id': page.head_version_id}, {'made_on': 'dev-secret-mac'})
    await routes.set_sharing(pid, routes.SharingUpdate(people=[
        routes.ShareEntry(user_id=str(esi.id), role='edit'),
        routes.ShareEntry(user_id=str(kofi.id), role='view'),
    ]), _ctx(amos))
    await routes.pin_offline(pid, routes.PinOfflineBody(pinned=True), ctx=_ctx(amos))

    fake_avail = {
        'state': 'local', 'device_id': 'dev-secret-mac', 'device_name': 'Amos MacBook',
        'pinned_offline': True, 'progress': 0, 'total': 0,
    }
    monkeypatch.setattr(turns, 'members', lambda: {'dev-secret-mac': {'name': 'Amos MacBook'}})
    monkeypatch.setattr(blobs, 'page_availability', lambda _p: dict(fake_avail))
    monkeypatch.setattr(blobs, 'pages_availability_batch', lambda ps: {str(p.id): dict(fake_avail) for p in ps})

    # Owner gets availability, pinned_offline=True, and device/parent version metadata.
    owner_view = await routes.get_page(pid, _ctx(amos))
    assert owner_view['availability'] == fake_avail
    assert owner_view['pinned_offline'] is True
    assert owner_view['versions'][0]['made_on'] == 'dev-secret-mac'
    assert owner_view['versions'][0]['made_on_name'] == 'Amos MacBook'
    assert owner_view['versions'][0]['parent_version_id'] != ''

    # Editor does NOT receive owner availability or pinned_offline.
    editor_view = await routes.get_page(pid, _ctx(esi))
    assert 'availability' not in editor_view
    assert editor_view['pinned_offline'] is False
    editor_list = (await routes.list_artifacts(_ctx(esi)))['pages']
    assert len(editor_list) == 1 and 'availability' not in editor_list[0] and editor_list[0]['pinned_offline'] is False

    # View-only user does NOT receive availability, pinned_offline, parent_version_id, made_on, or made_on_name.
    viewer_view = await routes.get_page(pid, _ctx(kofi))
    assert 'availability' not in viewer_view
    assert viewer_view['pinned_offline'] is False
    assert viewer_view['versions'][0]['parent_version_id'] == ''
    assert viewer_view['versions'][0]['made_on'] == ''
    assert viewer_view['versions'][0]['made_on_name'] == ''
    viewer_list = (await routes.list_artifacts(_ctx(kofi)))['pages']
    assert len(viewer_list) == 1 and 'availability' not in viewer_list[0] and viewer_list[0]['pinned_offline'] is False


async def test_s2_save_edit_and_route_reject_stale_base_version_id_at_same_version_number(db):
    import json

    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import store
    from cognitrix.artifact_pages.models import ArtifactPage, ArtifactVersion

    amos = await _user('Amos', 'amos_s2@example.com')
    _as(amos)
    made = await routes.new_document(routes.NewDocument(title='Budget', format='sheet'), _ctx(amos))
    pid = made['id']
    page = await store.get_page(pid)
    v1_id = page.head_version_id
    assert page.version == 1 and v1_id

    # Simulate a synced peer replacing head_version_id with a different sibling at the SAME version number (1).
    other_body = json.dumps({'tabs': [{'name': 'Sheet1', 'cells': {'A1': 'Peer edit'}}]})
    peer_ver = ArtifactVersion(
        page_id=pid, number=1, size_bytes=len(other_body), sha256='5' * 64,
        note='Peer v1', made_on='dev-peer', created='2026-12-26 10:05:00',
    )
    await peer_ver.save()
    store.version_source_path(pid, str(peer_ver.id)).write_text(other_body, encoding='utf-8')
    await ArtifactPage.update_one({'id': pid}, {'head_version_id': str(peer_ver.id)})

    new_body = json.dumps({'tabs': [{'name': 'Sheet1', 'cells': {'A1': 'My stale edit'}}]})
    # Even though base_version == page.version == 1, mismatched base_version_id must raise 409 stale.
    with pytest.raises(HTTPException) as exc:
        await routes.save_content(
            pid,
            routes.ContentBody(content=new_body, base_version=1, base_version_id=v1_id),
            _ctx(amos),
        )
    assert exc.value.status_code == 409

    # Matching base_version_id succeeds and advances version + head_version_id.
    src_peer = await routes.page_source(pid, ctx=_ctx(amos))
    assert src_peer['version'] == 1 and src_peer['version_id'] == str(peer_ver.id)

    saved = await routes.save_content(
        pid,
        routes.ContentBody(content=new_body, base_version=1, base_version_id=src_peer['version_id']),
        _ctx(amos),
    )
    assert saved['version'] == 2 and saved['head_version_id'] and saved['head_version_id'] != str(peer_ver.id)


async def test_read_and_check_artifact_tools_lazy_fetch_missing_source_from_peer(db, monkeypatch):
    from cognitrix.artifact_pages import check, store
    from cognitrix.devices import files as device_files

    amos = await _user('Amos', 'amos_lazy@example.com')
    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='Large Report', content='<h1>Fetched from peer</h1>'))
    page = await store.get_page(pid)
    head_vid = str(page.head_version_id)
    src_path = store.version_source_path(pid, head_vid)
    assert src_path.is_file()

    # Remove the local copy to simulate an uncached (>2 MiB or historical) version on a non-mirror device.
    src_path.unlink()
    assert not src_path.exists()

    fetched: list[tuple[str, str]] = []

    async def fake_fetch(page_obj, ver_obj):
        fetched.append((str(page_obj.id), str(ver_obj.id)))
        store.version_source_path(str(page_obj.id), str(ver_obj.id)).write_text(
            '<h1>Fetched from peer</h1>', encoding='utf-8',
        )
        return True

    monkeypatch.setattr(device_files, 'fetch_page_version', fake_fetch)

    out_read = await _tool('read_artifact', artifact_id=pid)
    assert out_read.status == 'success'
    assert 'Fetched from peer' in out_read.text
    assert fetched == [(pid, head_vid)]

    # Remove local copy again and verify check_artifact also uses the lazy-fetch path.
    src_path.unlink()
    seen_sources: list[str] = []

    async def fake_look(page_obj, source, owner, *, views, full_page, scroll_y):
        seen_sources.append(source)
        return [{'view': 'desktop-light', 'ok': True, 'width': 1280, 'height': 800,
                 'page_height': 400, 'page_width': 1280, 'shot_top': 0, 'shot_height': 400,
                 'text_length': 17, 'screenshot': '', 'errors': [], 'console': [], 'failed': []}]

    monkeypatch.setattr(check, 'look', fake_look)
    out_check = await _tool('check_artifact', artifact_id=pid, views=['desktop-light'])
    assert out_check.status == 'success'
    assert seen_sources == ['<h1>Fetched from peer</h1>']
    assert fetched == [(pid, head_vid), (pid, head_vid)]


async def test_frozen_share_version_id_survives_newer_synced_sibling_and_head_advancement(db):
    from fastapi import HTTPException

    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import store
    from cognitrix.artifact_pages.models import ArtifactVersion

    amos = await _user('Amos', 'amos_freeze@example.com')
    kofi = await _user('Kofi', 'kofi_freeze@example.com')
    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='Brief', content='<h1>v1</h1>'))
    await _tool('publish_artifact', title='Brief', content='<h1>Shared v2</h1>', artifact_id=pid)
    page = await store.get_page(pid)
    v2_shared_id = str(page.head_version_id)
    assert v2_shared_id

    # Owner freezes sharing on version 2 (including public link), then advances to v3.
    sharing = await routes.set_sharing(
        pid, routes.SharingUpdate(everyone='view', public=True, share_version=2), _ctx(amos),
    )
    assert sharing['share_version'] == 2
    assert sharing['share_version_id'] == v2_shared_id

    await _tool('publish_artifact', title='Brief', content='<h1>Draft v3</h1>', artifact_id=pid)
    page = await store.get_page(pid)
    assert page.version == 3
    assert page.share_version == 2
    assert page.share_version_id == v2_shared_id

    # A concurrent version-2 sibling with a later created timestamp syncs in from another device.
    v2_sib_html = '<h1>Unshared concurrent v2 sibling</h1>'
    v2_sib = ArtifactVersion(
        page_id=pid, number=2, size_bytes=len(v2_sib_html), sha256='f' * 64,
        note='Synced sibling v2', made_on='dev-other', created='2099-01-01 00:00:00',
    )
    await v2_sib.save()
    store.version_source_path(pid, str(v2_sib.id)).write_text(v2_sib_html, encoding='utf-8')

    # Every view-only and public endpoint must remain pinned to v2_shared_id, not the newer sibling.
    page = await store.get_page(pid)
    assert str((await store.viewer_version_row(page, 'view')).id) == v2_shared_id
    seen = await routes.get_page(pid, _ctx(kofi))
    assert seen['head_version_id'] == ''
    assert [v['id'] for v in seen['versions']] == [v2_shared_id]

    src_default = await routes.page_source(pid, None, _ctx(kofi))
    assert src_default['version_id'] == v2_shared_id
    assert src_default['source'] == '<h1>Shared v2</h1>'

    frame_info = await routes.frame_url(pid, None, _ctx(kofi))
    assert frame_info['version_id'] == v2_shared_id
    rendered = await routes.page_frame(frame_info['url'].rsplit('/', 1)[-1])
    assert 'Shared v2' in rendered.body.decode('utf-8')
    assert 'Unshared concurrent v2 sibling' not in rendered.body.decode('utf-8')

    public_rendered = await routes.public_frame(page.public_token, 2)
    assert 'Shared v2' in public_rendered.body.decode('utf-8')
    assert 'Unshared concurrent v2 sibling' not in public_rendered.body.decode('utf-8')

    for call in (
        lambda: routes.page_source(pid, v=2, version_id=str(v2_sib.id), ctx=_ctx(kofi)),
        lambda: routes.frame_url(pid, v=2, version_id=str(v2_sib.id), ctx=_ctx(kofi)),
        lambda: routes.add_comment(pid, routes.CommentBody(body='hi', version=2, version_id=str(v2_sib.id)), _ctx(kofi)),
    ):
        with pytest.raises(HTTPException) as exc:
            await call()
        assert exc.value.status_code == 404

    # Re-saving sharing while keeping share_version=2 preserves the frozen ID instead of switching to v2_sib.
    resaved = await routes.set_sharing(
        pid, routes.SharingUpdate(everyone='view', share_version=2), _ctx(amos),
    )
    assert resaved['share_version_id'] == v2_shared_id

    # Unfreezing (share_version=0) clears share_version_id and lets viewers see v3.
    unfrozen = await routes.set_sharing(pid, routes.SharingUpdate(share_version=0), _ctx(amos))
    assert unfrozen['share_version'] == 0
    assert unfrozen['share_version_id'] == ''
    src_live = await routes.page_source(pid, None, _ctx(kofi))
    assert src_live['version'] == 3 and src_live['source'] == '<h1>Draft v3</h1>'


async def test_frozen_share_version_id_survives_sync_lowering_head_version(db):
    from fastapi import HTTPException

    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import store
    from cognitrix.artifact_pages.models import ArtifactPage, ArtifactVersion

    amos = await _user('Amos', 'amos_lower_head@example.com')
    kofi = await _user('Kofi', 'kofi_lower_head@example.com')
    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='Spec', content='<h1>v1</h1>'))
    await _tool('publish_artifact', title='Spec', content='<h1>v2</h1>', artifact_id=pid)
    await _tool('publish_artifact', title='Spec', content='<h1>Frozen v3</h1>', artifact_id=pid)
    page = await store.get_page(pid)
    v3_shared_id = str(page.head_version_id)
    assert page.version == 3 and v3_shared_id

    # Owner freezes sharing on version 3 (viewers + public link).
    sharing = await routes.set_sharing(
        pid, routes.SharingUpdate(everyone='view', public=True, share_version=3), _ctx(amos),
    )
    assert sharing['share_version'] == 3
    assert sharing['share_version_id'] == v3_shared_id

    # Multi-device sync converges PAGE_HEAD to a concurrent version-2 head with a later HLC.
    v2_sync_html = '<h1>Synced lower head v2</h1>'
    v2_sync = ArtifactVersion(
        page_id=pid, number=2, size_bytes=len(v2_sync_html), sha256='e' * 64,
        note='Synced concurrent v2 head', made_on='dev-other', created='2099-01-01 00:00:00',
    )
    await v2_sync.save()
    store.version_source_path(pid, str(v2_sync.id)).write_text(v2_sync_html, encoding='utf-8')
    await ArtifactPage.update_one({'id': pid}, {
        'version': 2,
        'head_version_id': str(v2_sync.id),
        'size_bytes': len(v2_sync_html),
    })

    # Every view-only, tool, and public endpoint must still serve the frozen v3 row,
    # never falling back to the synced lower-numbered v2 head.
    page = await store.get_page(pid)
    assert page.version == 2
    assert page.head_version_id == str(v2_sync.id)
    shown_num, shown_row = await store.viewer_version_resolved(page, 'view')
    assert shown_num == 3 and shown_row is not None and str(shown_row.id) == v3_shared_id

    listed = await routes.list_artifacts(_ctx(kofi))
    listed_page = next(p for p in listed['pages'] if p['id'] == pid)
    assert listed_page['viewer_version'] == 3
    assert listed_page['head_version_id'] == ''

    seen = await routes.get_page(pid, _ctx(kofi))
    assert seen['viewer_version'] == 3
    assert seen['head_version_id'] == ''
    assert [(v['number'], v['id']) for v in seen['versions']] == [(3, v3_shared_id)]

    src_default = await routes.page_source(pid, None, _ctx(kofi))
    assert src_default['version'] == 3
    assert src_default['version_id'] == v3_shared_id
    assert src_default['source'] == '<h1>Frozen v3</h1>'

    frame_info = await routes.frame_url(pid, None, _ctx(kofi))
    assert frame_info['version'] == 3 and frame_info['version_id'] == v3_shared_id
    rendered = await routes.page_frame(frame_info['url'].rsplit('/', 1)[-1])
    assert 'Frozen v3' in rendered.body.decode('utf-8')
    assert 'Synced lower head v2' not in rendered.body.decode('utf-8')

    pub_info = await routes.public_page(page.public_token)
    assert pub_info['version'] == 3
    assert pub_info['frame_url'].endswith('/3')
    pub_rendered = await routes.public_frame(page.public_token, 3)
    assert 'Frozen v3' in pub_rendered.body.decode('utf-8')
    assert 'Synced lower head v2' not in pub_rendered.body.decode('utf-8')

    # Requests for the synced lower-numbered head (v2) must be rejected for view-only/public callers.
    for call in (
        lambda: routes.public_frame(page.public_token, 2),
        lambda: routes.page_source(pid, v=2, ctx=_ctx(kofi)),
        lambda: routes.page_source(pid, v=2, version_id=str(v2_sync.id), ctx=_ctx(kofi)),
        lambda: routes.frame_url(pid, v=2, ctx=_ctx(kofi)),
        lambda: routes.frame_url(pid, v=2, version_id=str(v2_sync.id), ctx=_ctx(kofi)),
        lambda: routes.add_comment(pid, routes.CommentBody(body='hi', version=2, version_id=str(v2_sync.id)), _ctx(kofi)),
    ):
        with pytest.raises(HTTPException) as exc:
            await call()
        assert exc.value.status_code == 404

    _as(kofi)
    read_default = await _tool('read_artifact', artifact_id=pid)
    assert read_default.status == 'success'
    assert 'Frozen v3' in read_default.text and 'Synced lower head v2' not in read_default.text
    read_v2 = await _tool('read_artifact', artifact_id=pid, version=2)
    assert read_v2.status != 'success' and 'Only version 3' in (read_v2.text or str(read_v2.error))

    # Owner re-saving sharing on v3 still succeeds and preserves v3_shared_id;
    # unfreezing switches viewers to the converged v2 head.
    _as(amos)
    resaved = await routes.set_sharing(
        pid, routes.SharingUpdate(everyone='view', share_version=3), _ctx(amos),
    )
    assert resaved['share_version'] == 3 and resaved['share_version_id'] == v3_shared_id

    unfrozen = await routes.set_sharing(pid, routes.SharingUpdate(share_version=0), _ctx(amos))
    assert unfrozen['share_version'] == 0 and unfrozen['share_version_id'] == ''
    src_live = await routes.page_source(pid, None, _ctx(kofi))
    assert src_live['version'] == 2 and src_live['version_id'] == str(v2_sync.id)
    assert src_live['source'] == v2_sync_html


async def test_orphaned_or_cross_page_share_version_id_fails_closed_and_set_sharing_does_not_rebind(db, monkeypatch):
    """Finding 3: When page.share_version > 0 and page.share_version_id is
    missing or belongs to another page, viewer_version_row/resolved and every
    view-only/public/tool/comment caller must fail closed instead of falling
    back to an unshared head/sibling, and set_sharing must not silently re-bind."""
    from cognitrix.agents import access
    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import check, comments, store
    from cognitrix.artifact_pages.models import ArtifactPage, ArtifactVersion
    from cognitrix.sessions import side_questions

    amos = await _user('Amos', 'amos_orphan@example.com')
    kofi = await _user('Kofi', 'kofi_orphan@example.com')
    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='Frozen Doc', content='<h1>v1</h1>'))
    await _tool('publish_artifact', title='Frozen Doc', content='<h1>Secret v2</h1>', artifact_id=pid)
    await _tool('publish_artifact', title='Frozen Doc', content='<h1>Shared v3</h1>', artifact_id=pid)
    page = await store.get_page(pid)
    v3_shared_id = str(page.head_version_id)
    await ArtifactPage.update_one({'id': pid}, {'agent_id': 'a1'})
    await routes.set_sharing(
        pid, routes.SharingUpdate(everyone='view', public=True, share_version=3), _ctx(amos),
    )

    # Lower page.version to 2 (synced unshared head) and also create a second page with its own version.
    v2_rows = await ArtifactVersion.find({'page_id': pid, 'number': 2}) or []
    v2_id = str(v2_rows[0].id)
    await ArtifactPage.update_one({'id': pid}, {'version': 2, 'head_version_id': v2_id})

    other_pid = _page_id(await _tool('publish_artifact', title='Other Doc', content='<h1>Other Secret</h1>'))
    other_page = await store.get_page(other_pid)
    other_vid = str(other_page.head_version_id)

    llm_calls = []

    async def fake_llm(messages, stream=False):
        llm_calls.append(messages)
        return SimpleNamespace(llm_response='Should never run', error=None)

    async def fake_agent(owner, agent_id=None):
        return AGENT

    look_calls = []

    async def fake_look(page_obj, source, owner, *, views, full_page, scroll_y):
        look_calls.append(source)
        return []

    monkeypatch.setattr(access, 'find_visible_agent', fake_agent)
    monkeypatch.setattr(side_questions, '_load_llm', lambda a: fake_llm)
    monkeypatch.setattr(check, 'look', fake_look)

    # Delete v3 row (orphaned) and then also point share_version_id to other_vid (cross-page).
    await ArtifactVersion.delete_many({'id': v3_shared_id})
    for bad_vid in (v3_shared_id, other_vid):
        await ArtifactPage.update_one({'id': pid}, {'share_version': 3, 'share_version_id': bad_vid})
        page = await store.get_page(pid)
        all_rows = await store.versions(page)

        assert await store.viewer_version_row(page, 'view') is None
        assert await store.viewer_version_row(page, 'view', rows=all_rows) is None
        assert await store.viewer_version_resolved(page, 'view') == (3, None)
        assert await store.viewer_version_resolved(page, None) == (3, None)

        for call in (
            lambda: routes.page_source(pid, None, _ctx(kofi)),
            lambda: routes.page_source(pid, v=3, ctx=_ctx(kofi)),
            lambda: routes.frame_url(pid, None, _ctx(kofi)),
            lambda: routes.public_frame(page.public_token, 3),
            lambda: routes.public_frame(page.public_token, 2),
            lambda: routes.add_comment(pid, routes.CommentBody(body='hi'), _ctx(kofi)),
        ):
            with pytest.raises(HTTPException) as exc:
                await call()
            assert exc.value.status_code == 404

        with pytest.raises(HTTPException) as pub_exc:
            await routes.public_page(page.public_token)
        assert pub_exc.value.status_code == 404
        assert pub_exc.value.detail == 'This link was turned off or never existed'

        _as(kofi)
        out_read = await _tool('read_artifact', artifact_id=pid)
        assert out_read.status != 'success'
        assert 'Secret v2' not in (out_read.text or '')
        assert 'Other Secret' not in (out_read.text or '')

        out_check = await _tool('check_artifact', artifact_id=pid, views=['desktop-light'])
        assert out_check.status != 'success'
        assert look_calls == []

        question = await comments.add(page, author_id=str(kofi.id), author_name='Kofi', body='What does it say?')
        await comments._answer(page, question)
        assert llm_calls == []

        # Re-saving sharing while keeping share_version=3 must NOT silently re-bind to v2 or another sibling.
        _as(amos)
        resaved = await routes.set_sharing(
            pid, routes.SharingUpdate(everyone='view', share_version=3), _ctx(amos),
        )
        assert resaved['share_version'] == 3
        assert resaved['share_version_id'] == bad_vid


async def test_frozen_share_lower_head_comments_check_library_legacy_source_and_owner_publish(db, monkeypatch):
    """Covers Finding 6 + untested paths:
    - list_artifacts tool & projects/library.py display viewer_version for non-editors
    - routes._project_library resolves viewer_version for non-editors
    - check_artifact tool & comments._answer use frozen share_version_id above page.version
    - view-only add_comment rejects mismatched body.version without body.version_id (404)
    - read_source legacy <number>.src fallback works when row_num > page.version
    - set_sharing(share_version_id=...) accepts ver.number > page.version
    - owner publishing after sync lowered page.version preserves frozen share_version_id
    """
    from cognitrix.agents import access
    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import check, comments, store
    from cognitrix.artifact_pages.models import ArtifactPage, ArtifactVersion
    from cognitrix.projects import library
    from cognitrix.projects import store as project_store
    from cognitrix.sessions import side_questions
    from cognitrix.sessions.index import ChatIndex

    amos = await _user('Amos', 'amos_full@example.com')
    kofi = await _user('Kofi', 'kofi_full@example.com')

    # Put the page in a session indexed under Kofi's project so library & _project_library include it.
    proj = await project_store.create(str(kofi.id), {'name': 'Review Project'})
    await ChatIndex(session_id='sess-proj-1', user_id=str(kofi.id), project_id=str(proj.id)).save()

    _as(amos, session_id='sess-proj-1', agent_id='a1')
    pid = _page_id(await _tool('publish_artifact', title='Quarterly Plan', content='<h1>v1</h1>'))
    await _tool('publish_artifact', title='Quarterly Plan', content='<h1>v2</h1>', artifact_id=pid)
    await _tool('publish_artifact', title='Quarterly Plan', content='<h1>Frozen v3</h1>', artifact_id=pid)
    page = await store.get_page(pid)
    v3_shared_id = str(page.head_version_id)

    await routes.set_sharing(
        pid, routes.SharingUpdate(everyone='view', public=True, share_version=3), _ctx(amos),
    )

    # Sync lowers page.version to 2 with a concurrent synced v2 head.
    v2_sync_html = '<h1>Synced lower head v2</h1>'
    v2_sync = ArtifactVersion(
        page_id=pid, number=2, size_bytes=len(v2_sync_html), sha256='d' * 64,
        note='Synced v2', made_on='dev-other', created='2099-01-01 00:00:00',
    )
    await v2_sync.save()
    store.version_source_path(pid, str(v2_sync.id)).write_text(v2_sync_html, encoding='utf-8')
    await ArtifactPage.update_one({'id': pid}, {
        'version': 2, 'head_version_id': str(v2_sync.id), 'size_bytes': len(v2_sync_html),
    })
    page = await store.get_page(pid)

    # 1. Finding 6: list_artifacts tool & library.items & routes._project_library show version 3 to view-only Kofi.
    _as(kofi)
    listed_tool = await _tool('list_artifacts')
    assert listed_tool.status == 'success'
    assert 'Quarterly Plan' in listed_tool.text
    assert 'version 3' in listed_tool.text and 'version 2' not in listed_tool.text

    where = await library.scope(str(kofi.id), str(proj.id))
    lib_items = await library.items(str(kofi.id), where)
    lib_page = next(i for i in lib_items if i['id'] == pid)
    assert lib_page['version'] == 3

    proj_lib = await routes.list_artifacts(_ctx(kofi), project_id=str(proj.id))
    proj_page = next(p for p in proj_lib['pages'] if p['id'] == pid)
    assert proj_page['viewer_version'] == 3

    # 2. check_artifact tool as view-only Kofi renders frozen v3, not lowered head v2.
    checked_sources: list[str] = []

    async def fake_look(page_obj, source, owner, *, views, full_page, scroll_y):
        checked_sources.append(source)
        return [{'view': 'desktop-light', 'ok': True, 'width': 1280, 'height': 800,
                 'page_height': 400, 'page_width': 1280, 'shot_top': 0, 'shot_height': 400,
                 'text_length': 9, 'screenshot': '', 'errors': [], 'console': [], 'failed': []}]

    monkeypatch.setattr(check, 'look', fake_look)
    out_check = await _tool('check_artifact', artifact_id=pid, views=['desktop-light'])
    assert out_check.status == 'success'
    assert 'version 3' in out_check.text
    assert checked_sources == ['<h1>Frozen v3</h1>']

    # 3. comments._answer as view-only Kofi answers from frozen v3, never lowered head v2.
    seen_prompts: list[str] = []

    async def fake_llm(messages, stream=False):
        seen_prompts.append(messages[1]['content'])
        return SimpleNamespace(llm_response='Answered from v3.', error=None)

    async def fake_agent(owner, agent_id=None):
        return AGENT

    monkeypatch.setattr(access, 'find_visible_agent', fake_agent)
    monkeypatch.setattr(side_questions, '_load_llm', lambda a: fake_llm)
    q = await comments.add(page, author_id=str(kofi.id), author_name='Kofi', body='Summary?')
    await comments._answer(page, q)
    assert len(seen_prompts) == 1
    assert 'Frozen v3' in seen_prompts[0] and 'Synced lower head v2' not in seen_prompts[0]
    assert [r.body for r in await comments.thread_rows(pid)][-1] == 'Answered from v3.'

    # 4. Finding 6: view-only add_comment with mismatched body.version (no version_id) returns 404,
    #    while matching body.version=3 succeeds with canonical v3_shared_id.
    with pytest.raises(HTTPException) as exc:
        await routes.add_comment(pid, routes.CommentBody(body='Wrong ver', version=2), _ctx(kofi))
    assert exc.value.status_code == 404

    ok_comment = await routes.add_comment(pid, routes.CommentBody(body='Right ver', version=3), _ctx(kofi))
    saved_c = next(t for t in ok_comment['threads'] if t['body'] == 'Right ver')
    assert saved_c['version'] == 3 and saved_c['version_id'] == v3_shared_id

    # 5. read_source legacy <number>.src fallback when row_num (3) > page.version (2).
    id_file = store.version_source_path(pid, v3_shared_id)
    legacy_file = store._version_file(pid, 3)  # noqa: SLF001
    id_file.rename(legacy_file)
    try:
        assert store.read_source(page, version_id=v3_shared_id) == '<h1>Frozen v3</h1>'
    finally:
        legacy_file.rename(id_file)

    # 6. set_sharing(share_version_id=...) works when ver.number (3) > page.version (2).
    _as(amos)
    await routes.set_sharing(pid, routes.SharingUpdate(share_version=0), _ctx(amos))
    refrozen = await routes.set_sharing(
        pid, routes.SharingUpdate(share_version_id=v3_shared_id), _ctx(amos),
    )
    assert refrozen['share_version'] == 3 and refrozen['share_version_id'] == v3_shared_id

    # 7. Owner publishes a new version after sync lowered page.version from 3 to 2:
    #    owner gets a new v3 head, while view-only Kofi & public link remain frozen on v3_shared_id.
    await _tool('publish_artifact', title='Quarterly Plan', content='<h1>Owner new v3</h1>', artifact_id=pid)
    page_after = await store.get_page(pid)
    assert page_after.version == 3
    assert page_after.head_version_id != v3_shared_id
    assert page_after.share_version == 3 and page_after.share_version_id == v3_shared_id

    owner_src = await routes.page_source(pid, None, _ctx(amos))
    assert owner_src['source'] == '<h1>Owner new v3</h1>'
    viewer_src = await routes.page_source(pid, None, _ctx(kofi))
    assert viewer_src['version_id'] == v3_shared_id and viewer_src['source'] == '<h1>Frozen v3</h1>'
    pub_resp = await routes.public_frame(page_after.public_token, 3)
    assert 'Frozen v3' in pub_resp.body.decode('utf-8')
    assert 'Owner new v3' not in pub_resp.body.decode('utf-8')


@pytest.mark.asyncio
async def test_new_document_supports_markdown_snapshot(db):
    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import store

    amos = await _user('Amos', 'amos-md@example.com')
    _as(amos)

    with pytest.raises(HTTPException) as exc:
        await routes.new_document(
            routes.NewDocument(title='Empty', format='markdown', content='   '),
            _ctx(amos),
        )
    assert exc.value.status_code == 400

    res = await routes.new_document(
        routes.NewDocument(
            title='Mortgage Snapshot',
            format='markdown',
            content='# Mortgage Snapshot\n\n- Monthly: $2,150\n',
        ),
        _ctx(amos),
    )
    assert res['id']
    assert res['title'] == 'Mortgage Snapshot'
    page = await store.get_page(res['id'])
    assert page is not None and page.format == 'markdown'
    assert 'Monthly: $2,150' in store.read_source(page)

