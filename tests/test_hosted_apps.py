"""Apps: live web apps agents publish.

- AppHost runs versions side by side: a new one goes live only when it answers
  HTTP; a broken one leaves the live one serving. Sleep, wake, roll back.
- Uploads leave dependency folders out and can't write outside the app folder.
- Publish App (local runtime) makes an app and adds versions; App Status shows logs.
- The proxy needs a viewer token for this app, checks sharing, sandboxes the
  page, tells the app who is looking, and shows a waking page while it starts.
- The sandbox supervisor's /apps endpoints and proxy work the same way.
- Publish App asks first on this machine, not in the sandboxed computer.
"""
import io
import json
import os
import sys
import tarfile
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

APP_SRC = textwrap.dedent('''
    import http.server, json, os, sys
    if os.environ.get('BREAK'):
        sys.exit(3)
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith('/go'):
                self.send_response(302); self.send_header('Location', '/landing'); self.end_headers(); return
            body = json.dumps({'path': self.path, 'user': self.headers.get('X-Cognitrix-User-Name'),
                               'prefix': self.headers.get('X-Forwarded-Prefix'),
                               'version': os.environ['APP_VERSION'], 'data': os.environ['APP_DATA_DIR'],
                               'msg': open('msg.txt').read().strip(),
                               'api': bool(os.environ.get('COGNITRIX_API_KEY'))}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Set-Cookie', 'x=1')
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *a):
            print('request', self.path, flush=True)
    print('listening', flush=True)
    http.server.HTTPServer(('127.0.0.1', int(os.environ['PORT'])), H).serve_forever()
''')


def make_app(folder, msg='hello', broken=False):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'app.py').write_text(APP_SRC)
    (folder / 'msg.txt').write_text(msg)
    (folder / 'node_modules').mkdir(exist_ok=True)
    (folder / 'node_modules' / 'big.js').write_text('x')
    cmd = f'{sys.executable} app.py'
    return ('BREAK=1 ' + cmd) if broken else cmd


@pytest.fixture
def host(tmp_path):
    from cognitrix.computer.sandbox.apps import AppHost

    h = AppHost(str(tmp_path / 'host'))
    yield h
    h.shutdown()


def _get(port, path='/'):
    return json.loads(httpx.get(f'http://127.0.0.1:{port}{path}', timeout=5).text)


# --- AppHost ------------------------------------------------------------------

def test_pack_skips_dependency_folders_and_unpack_stays_inside(tmp_path):
    from cognitrix.computer.sandbox.apps import AppHostError, pack_folder, unpack

    make_app(tmp_path / 'src')
    data = pack_folder(str(tmp_path / 'src'))
    names = tarfile.open(fileobj=io.BytesIO(data)).getnames()
    assert 'app.py' in names and not any('node_modules' in n for n in names)

    evil = io.BytesIO()
    with tarfile.open(fileobj=evil, mode='w:gz') as tar:
        info = tarfile.TarInfo('../escape.txt')
        info.size = 1
        tar.addfile(info, io.BytesIO(b'x'))
    with pytest.raises(AppHostError):
        unpack(evil.getvalue(), str(tmp_path / 'dest'))
    assert not (tmp_path / 'escape.txt').exists()


def test_app_paths_stay_inside_the_apps_folder(host):
    from cognitrix.computer.sandbox.apps import AppHostError

    assert host.release_dir('board', 2).endswith(os.path.join('releases', 'board', 'v2'))
    for bad in ('../board', 'a/../../x', '', '.'):
        with pytest.raises(AppHostError):
            host.data_dir(bad)


def test_new_version_goes_live_only_when_it_answers(host, tmp_path):
    from cognitrix.computer.sandbox.apps import pack_folder

    cmd = make_app(tmp_path / 'src', 'one')
    first = host.deploy('demo', 1, pack_folder(str(tmp_path / 'src')), cmd)
    assert first['ok'] and first['status'] == 'online'
    got = _get(first['port'])
    assert got['msg'] == 'one' and got['version'] == '1' and got['data'].endswith(os.path.join('data', 'demo'))

    make_app(tmp_path / 'src', 'two')
    bad = host.deploy('demo', 2, pack_folder(str(tmp_path / 'src')), make_app(tmp_path / 'src', 'two', broken=True))
    assert not bad['ok'] and bad['status'] == 'failed' and 'Version 1 keeps serving' in bad['error']
    assert _get(host.port_for('demo'))['msg'] == 'one'

    good = host.deploy('demo', 3, pack_folder(str(tmp_path / 'src')), cmd)
    assert good['ok'] and _get(good['port'])['msg'] == 'two'
    assert 'starting v3' in host.logs('demo')

    back = host.promote('demo', 1)
    assert back['ok'] and _get(back['port'])['msg'] == 'one'


def test_rollback_starts_a_version_with_its_own_command(host, tmp_path):
    from cognitrix.computer.sandbox.apps import pack_folder

    first = tmp_path / 'first'
    cmd = make_app(first, 'old')
    assert host.deploy('swap', 1, pack_folder(str(first)), cmd)['ok']
    # v2 renames its entry point, so its start command can't run inside v1's files.
    second = tmp_path / 'second'
    make_app(second, 'new')
    (second / 'app.py').rename(second / 'server.py')
    assert host.deploy('swap', 2, pack_folder(str(second)), f'{sys.executable} server.py')['ok']
    back = host.promote('swap', 1)
    assert back['ok'], back
    assert _get(back['port'])['msg'] == 'old'


def test_sleep_and_wake(host, tmp_path):
    from cognitrix.computer.sandbox.apps import pack_folder

    cmd = make_app(tmp_path / 'src')
    host.deploy('nap', 1, pack_folder(str(tmp_path / 'src')), cmd)
    host.stop('nap')
    assert host.status('nap')['status'] == 'asleep' and host.port_for('nap', wake=False) is None
    port = host.port_for('nap', wake=True)
    assert port and _get(port)['msg'] == 'hello'


def test_crashed_app_is_restarted(host, tmp_path):
    from cognitrix.computer.sandbox.apps import pack_folder

    cmd = make_app(tmp_path / 'src')
    out = host.deploy('crashy', 1, pack_folder(str(tmp_path / 'src')), cmd)
    host.running['crashy'].proc.kill()
    deadline = time.time() + 20
    while time.time() < deadline:
        run = host.running.get('crashy')
        if run and run.proc.poll() is None and run.port != out['port'] or (run and run.restarts):
            break
        time.sleep(0.5)
    assert host.status('crashy')['status'] == 'online'


# --- store, tools and proxy (local runtime) ----------------------------------------

@pytest.fixture
async def db(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema, settings
    from cognitrix.hosted_apps import runner

    db_file = str(tmp_path / 'apps.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()
    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setenv('COGNITRIX_COMPUTER_SANDBOX', 'off')
    monkeypatch.delenv('COGNITRIX_APPS_LOCAL', raising=False)
    runner._local_host = None
    yield tmp_path
    if runner._local_host is not None:
        runner._local_host.shutdown()
        runner._local_host = None


async def _user(name, email):
    from cognitrix.models import User

    await User(name=name, email=email, password='x' * 20).save()
    return await User.find_one({'email': email})


def _as(user, **kw):
    from cognitrix.tools.utils import ToolExecutionContext, set_execution_context

    return set_execution_context(ToolExecutionContext(user_id=str(user.id), **kw))


AGENT = SimpleNamespace(id='a1', name='Builder')


async def _tool(name, **params):
    from cognitrix.tools.base import ToolManager

    return (await ToolManager.get_by_name(name).run(**params, parent=AGENT)).outcome


def _proxy_client():
    from fastapi import FastAPI

    from cognitrix.api.routes.hosted_apps import app_proxy

    api = FastAPI()
    api.include_router(app_proxy)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url='http://test')


async def test_publish_app_tool_and_versions(db, tmp_path):
    from cognitrix.hosted_apps import store

    amos = await _user('Amos', 'amos@example.com')
    _as(amos, session_id='s1', agent_id='a1')
    build = store.apps_root() / 'support-queue'
    cmd = make_app(build, 'v-one')
    # No folder: the app's own folder in the apps folder.
    out = await _tool('publish_app', title='Support queue', start_command=cmd)
    assert out.status == 'success', out.text
    app = await store.get_app(out.entities[0].id)
    assert app.slug == 'support-queue' and app.status == 'online' and app.version == 1 and app.runtime == 'local'
    assert app.folder == str(build.resolve())

    bad = make_app(build, 'v-two', broken=True)
    failed = await _tool('publish_app', title='Support queue', folder=str(build), start_command=bad)
    assert failed.status != 'success' and 'Version 1 keeps serving' in failed.text
    app = await store.get_app(app.id)
    assert app.version == 1 and app.latest == 2 and app.status == 'online'

    # Same title from the same chat updates the app (no app_id needed).
    again = await _tool('publish_app', title='Support queue', folder='support-queue', start_command=cmd,
                        note='fixed')
    assert again.status == 'success' and 'version 3' in again.text
    rows = await store.versions(await store.get_app(app.id))
    assert [(r.number, r.status) for r in rows] == [(3, 'live'), (2, 'failed'), (1, 'ok')]

    status = await _tool('app_status', app_id='support-queue')
    assert 'live version 3' in status.text and 'starting v3' in status.text

    # Someone who can only use the app doesn't get its commands, folders or logs.
    bea = await _user('Bea', 'bea@example.com')
    await store.set_sharing(await store.get_app(app.id), people={str(bea.id): 'view'})
    _as(bea, session_id='s2', agent_id='a2')
    denied = await _tool('app_status', app_id='support-queue')
    assert denied.status != 'success' and 'start command' not in denied.text


async def test_app_from_another_folder_is_copied_into_the_apps_folder(db, tmp_path):
    from cognitrix.common import folders as F
    from cognitrix.hosted_apps import store
    from cognitrix.tools.utils import reset_execution_context

    amos = await _user('Amos', 'amos@example.com')
    project = tmp_path / 'project'
    cmd = make_app(project, 'from-project')  # has a node_modules folder
    token = _as(amos, session_id='s1', agent_id='a1',
                folders=(F.Folder(str(project.resolve()), F.WRITE, 'project', True),))
    try:
        out = await _tool('publish_app', title='Preview', folder=str(project), start_command=cmd)
    finally:
        reset_execution_context(token)
    assert out.status == 'success', out.text
    app = await store.get_app(out.entities[0].id)
    home = store.apps_root() / app.slug
    assert app.folder == str(home) and (home / 'app.py').is_file() and not (home / 'node_modules').exists()

    # Publishing again replaces only its own copy.
    token = _as(amos, session_id='s1', agent_id='a1',
                folders=(F.Folder(str(project.resolve()), F.WRITE, 'project', True),))
    try:
        again = await _tool('publish_app', title='Preview', folder=str(project), start_command=cmd)
    finally:
        reset_execution_context(token)
    assert again.status == 'success' and (await store.get_app(app.id)).folder == str(home)

    # Another app's work in apps/<slug> is never replaced.
    (store.apps_root() / 'second').mkdir()
    (store.apps_root() / 'second' / 'mine.txt').write_text('keep me')
    token = _as(amos, session_id='s2', agent_id='a1',
                folders=(F.Folder(str(project.resolve()), F.WRITE, 'project', True),))
    try:
        second = await _tool('publish_app', title='Second', folder=str(project), start_command=cmd)
    finally:
        reset_execution_context(token)
    assert second.status == 'success', second.text
    other = await store.get_app(second.entities[0].id)
    assert (store.apps_root() / 'second' / 'mine.txt').read_text() == 'keep me'
    assert other.folder != str(store.apps_root() / 'second') and (Path(other.folder) / 'app.py').is_file()

    # A folder the chat can't see can't be published.
    secret = tmp_path / 'elsewhere'
    make_app(secret, 'nope')
    token = _as(amos, session_id='s1', agent_id='a1',
                folders=(F.Folder(str(project.resolve()), F.WRITE, 'project', True),))
    try:
        refused = await _tool('publish_app', title='Other', folder=str(secret), start_command=cmd)
    finally:
        reset_execution_context(token)
    assert refused.status != 'success' and 'outside the working folders' in refused.text


async def test_older_apps_move_into_the_apps_folder(db, tmp_path):
    from cognitrix.hosted_apps import store
    from cognitrix.hosted_apps.models import HostedApp

    old_src = tmp_path / 'old-place'
    make_app(old_src, 'old')
    await HostedApp(owner_id='u1', slug='old-one', title='Old one', runtime='local', folder=str(old_src)).save()
    await HostedApp(owner_id='u1', slug='gone', title='Gone', runtime='sandbox', folder=str(tmp_path / 'missing')).save()
    await HostedApp(owner_id='u1', slug='taken', title='Taken', runtime='local', folder=str(old_src)).save()
    (store.apps_root() / 'taken').mkdir()
    (store.apps_root() / 'taken' / 'other.txt').write_text('another app')
    assert await store.move_into_apps_folder() == 2
    moved = await store.by_slug('old-one')
    assert moved.folder == str(store.apps_root() / 'old-one') and (store.apps_root() / 'old-one' / 'app.py').is_file()
    taken = await store.by_slug('taken')
    assert taken.folder != str(store.apps_root() / 'taken') and (Path(taken.folder) / 'app.py').is_file()
    assert (store.apps_root() / 'taken' / 'other.txt').read_text() == 'another app'
    assert (await store.by_slug('gone')).folder == str(tmp_path / 'missing')
    assert await store.move_into_apps_folder() == 0


async def test_proxy_access_sandboxing_and_headers(db, tmp_path):
    from cognitrix.hosted_apps import store

    amos = await _user('Amos', 'amos@example.com')
    bea = await _user('Beatriz José', 'bea@example.com')
    app, _, _ = await store.publish(user_key=str(amos.id), title='Board', folder=str(tmp_path / 'b'),
                                    command=make_app(tmp_path / 'b', 'hi'))
    async with _proxy_client() as client:
        # No token: off to the sign-in page that fetches one.
        r = await client.get('/a/board/')
        assert r.status_code == 302 and r.headers['location'] == '/apps/open/board'
        r = await client.get('/a/board/~nonsense/')
        assert r.status_code == 403
        # Names that aren't app names never become redirects.
        assert (await client.get('/a/Bad%5Cevil.com/')).status_code == 404
        assert (await client.get('/a/board/~bad%5Ctoken')).status_code == 404

        token = store.open_token('board', str(amos.id))
        r = await client.get(f'/a/board/~{token}/items?q=1', headers={'Accept': 'application/json'})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body['path'] == '/items?q=1' and body['user'] == 'Amos' and body['prefix'] == f'/a/board/~{token}'
        assert 'sandbox allow-scripts' in r.headers['content-security-policy']
        assert 'allow-same-origin' not in r.headers['content-security-policy']
        assert 'set-cookie' not in r.headers
        r = await client.get(f'/a/board/~{token}/go')
        assert r.status_code == 302 and r.headers['location'] == f'/a/board/~{token}/landing'

        # Bea can't open it until it's shared; a token for another app doesn't work either.
        bea_token = store.open_token('board', str(bea.id))
        assert (await client.get(f'/a/board/~{bea_token}/')).status_code == 403
        await store.set_sharing(app, everyone='view')
        # Names outside ASCII reach the app percent-encoded instead of failing the request.
        assert (await client.get(f'/a/board/~{bea_token}/')).json()['user'] == 'Beatriz Jos%C3%A9'
        other = store.open_token('other', str(amos.id))
        assert (await client.get(f'/a/board/~{other}/')).status_code == 403

        # Page views are counted for navigations.
        await client.get(f'/a/board/~{token}/', headers={'Accept': 'text/html'})
        assert sum((await store.get_app(app.id)).visits.values()) >= 1


async def test_idle_apps_sleep_and_wake_on_visit(db, tmp_path):
    from cognitrix.hosted_apps import store

    amos = await _user('Amos', 'amos@example.com')
    app, _, _ = await store.publish(user_key=str(amos.id), title='Nap', folder=str(tmp_path / 'n'),
                                    command=make_app(tmp_path / 'n'))
    await store._set(app, sleep_after=1)
    store._last_active['nap'] = time.time() - 120
    assert await store.sleep_idle() == ['nap']
    app = await store.get_app(app.id)
    assert app.status == 'asleep'

    token = store.open_token('nap', str(amos.id))
    async with _proxy_client() as client:
        r = await client.get(f'/a/nap/~{token}/', headers={'Accept': 'text/html'})
        assert r.status_code == 503 and 'Waking up Nap' in r.text
        # A request that isn't a page load waits for it to start.
        r = await client.get(f'/a/nap/~{token}/x', headers={'Accept': 'application/json'})
        assert r.status_code == 200 and r.json()['msg'] == 'hello'
    assert (await store.get_app(app.id)).status == 'online'


async def test_app_api_key_rotates_only_when_live(db, tmp_path):
    from cognitrix.hosted_apps import store
    from cognitrix.models.api_key import APIKey

    amos = await _user('Amos', 'amos@example.com')
    cmd = make_app(tmp_path / 'k')
    app, _, _ = await store.publish(user_key=str(amos.id), title='Keyed', folder=str(tmp_path / 'k'), command=cmd,
                                    use_cognitrix_api=True)
    first = app.api_key_id
    assert first and (await APIKey.get(first)).scopes == store.API_SCOPES
    app, row, _ = await store.publish(user_key=str(amos.id), title='Keyed', folder=str(tmp_path / 'k'),
                                      command=make_app(tmp_path / 'k', broken=True), app_id=str(app.id))
    assert row.status == 'failed' and app.api_key_id == first and not (await APIKey.get(first)).revoked
    app, row, _ = await store.publish(user_key=str(amos.id), title='Keyed', folder=str(tmp_path / 'k'), command=cmd,
                                      app_id=str(app.id))
    assert row.status == 'live' and app.api_key_id != first and (await APIKey.get(first)).revoked
    await store.delete_app(app)
    assert (await APIKey.get(app.api_key_id)).revoked


# --- the sandbox supervisor's endpoints ------------------------------------------

def test_supervisor_apps_endpoints_and_proxy(tmp_path, monkeypatch):
    import threading

    from cognitrix.computer.sandbox import supervisor
    from cognitrix.computer.sandbox.apps import AppHost, free_port, pack_folder
    from cognitrix.computer.sandbox.client import Sandbox
    from cognitrix.hosted_apps.runner import SandboxRunner

    monkeypatch.setenv('COGNITRIX_SANDBOX_TOKEN', 'secret-token')
    apps = AppHost(str(tmp_path / 'box'))
    port = free_port()
    server = supervisor.make_server(SimpleNamespace(desktops={}), port=port, host='127.0.0.1', apps=apps)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        runner = SandboxRunner.__new__(SandboxRunner)
        runner.box = Sandbox('box', 'secret-token', port, 0)
        cmd = make_app(tmp_path / 'src', 'boxed')
        out = runner.deploy('boxed', 1, pack_folder(str(tmp_path / 'src')), cmd, '', {}, 0)
        assert out['ok'], out
        base, headers = runner.target('boxed')
        r = httpx.get(f'{base}/hello?x=1', headers=headers, timeout=10)
        assert r.json()['msg'] == 'boxed' and r.json()['path'] == '/hello?x=1'
        assert httpx.get(f'{base}/hello', timeout=10).status_code == 401  # no token, no app
        runner.stop('boxed')
        assert runner.status('boxed')['status'] == 'asleep'
        assert httpx.get(f'{base}/', headers=headers, timeout=30).json()['msg'] == 'boxed'  # woken by the request
        assert 'starting v1' in runner.logs('boxed')
        # Check App inside the sandbox wakes it too (text check: no browser here).
        monkeypatch.setenv('COGNITRIX_CHECK_BROWSER', 'off')
        runner.stop('boxed')
        checked = runner.check('boxed', 'hello', False, {'X-Cognitrix-User-Name': 'Amos'})
        assert checked['ok'] and checked['status'] == 200 and checked['text_only'] and 'No Edge' in checked['note']
        assert runner.status('boxed')['status'] == 'online'
    finally:
        server.shutdown()
        apps.shutdown()


# --- Check App -------------------------------------------------------------------

PAGE_SRC = textwrap.dedent('''
    import http.server, os
    PAGE = (b'<!doctype html><html><head><title>Todo board</title><link rel="stylesheet" href="missing.css">'
            b'</head><body><h1>Todo board</h1><p id="who"></p><script>console.error("boom"); notDefined();</script>'
            b'</body></html>')
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == '/' or self.path.startswith('/?'):
                self.send_response(200); self.send_header('Content-Type', 'text/html'); self.end_headers()
                self.wfile.write(PAGE.replace(b'<p id="who"></p>',
                                              b'<p>' + (self.headers.get('X-Cognitrix-User-Name') or '').encode() + b'</p>'))
            else:
                self.send_response(404); self.end_headers()
        def log_message(self, *a):
            pass
    http.server.HTTPServer(('127.0.0.1', int(os.environ['PORT'])), H).serve_forever()
''')


def make_page_app(folder):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'app.py').write_text(PAGE_SRC, encoding='utf-8')
    return f'{sys.executable} app.py'


def test_text_check_lists_missing_files(tmp_path):
    from cognitrix.computer.sandbox import pagecheck
    from cognitrix.computer.sandbox.apps import AppHost, pack_folder

    host = AppHost(str(tmp_path / 'host'))
    try:
        cmd = make_page_app(tmp_path / 'src')
        assert host.deploy('todo', 1, pack_folder(str(tmp_path / 'src')), cmd, '', {}, 0)['ok']
        out = pagecheck.check_text(f'http://127.0.0.1:{host.port_for("todo")}/', headers={'X-Cognitrix-User-Name': 'Bea'})
        assert out['ok'] and out['status'] == 200 and out['title'] == 'Todo board'
        assert out['failed'] == ['404 missing.css'] and out['text_length'] > 0 and not out['screenshot']
    finally:
        host.shutdown()


@pytest.mark.skipif(not __import__('cognitrix.computer.sandbox.pagecheck', fromlist=['x']).find_browser(),
                    reason='no Chromium-family browser installed')
async def test_check_app_tool_screenshots_and_reports_errors(db, tmp_path):
    import base64

    from cognitrix.hosted_apps import store

    amos = await _user('Amos', 'amos@example.com')
    _as(amos, session_id='s1', agent_id='a1')
    cmd = make_page_app(store.apps_root() / 'todo-board')
    assert (await _tool('publish_app', title='Todo board', start_command=cmd)).status == 'success'
    from cognitrix.tools import misc

    token, images = misc.start_image_collection()
    try:
        out = await _tool('check_app', app_id='todo-board')
    finally:
        misc.end_image_collection(token)
    assert out.status == 'success', out.text
    if 'The browser check failed' in out.text:
        # e.g. CI runners where Chrome's own sandbox can't start (AppArmor user namespaces).
        pytest.skip(f'browser could not start here: {out.text.splitlines()[1]}')
    assert 'title "Todo board"' in out.text and 'notDefined' in out.text and 'boom' in out.text
    assert '404 /missing.css' in out.text and 'Screenshot attached' in out.text
    assert images and base64.b64decode(images[0].split(',', 1)[1])[:8] == b'\x89PNG\r\n\x1a\n'
    app = await store.by_slug('todo-board')
    assert store.shot_file(app.slug, str(amos.id)) is not None

    phone = await _tool('check_app', app_id='todo-board', phone=True)
    assert 'phone (390x844)' in phone.text

    # The card shows the saved screenshot through a thumbnail token, to people who can see the app.
    from fastapi import FastAPI

    from cognitrix.api.routes.hosted_apps import _shot_url, app_proxy

    api = FastAPI()
    api.include_router(app_proxy)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url='http://test') as client:
        url = _shot_url(app.slug, str(amos.id))
        ok = await client.get(url)
        assert ok.status_code == 200 and ok.content[:4] == b'\x89PNG'
        assert (await client.get(f'/app-shots/{app.slug}.png?t=nope')).status_code == 404
        bea = await _user('Bea', 'bea@example.com')
        forged = f'/app-shots/{app.slug}.png?t={store.open_token(app.slug, str(bea.id), thumb=True)}'
        assert (await client.get(forged)).status_code == 404  # not shared with her
        # Shared with her, she still never sees the owner's picture (apps show each person their own data).
        await store.set_sharing(app, people={str(bea.id): 'view'})
        assert _shot_url(app.slug, str(bea.id)) == ''
        assert (await client.get(forged)).status_code == 404
    await store.delete_app(app)
    assert store.shot_file(app.slug, str(amos.id)) is None


def test_check_sees_the_app_the_way_people_get_it(tmp_path):
    """Under a path prefix with the proxy's sandbox header: links starting with "/" fail."""
    from cognitrix.api.routes.hosted_apps import APP_CSP
    from cognitrix.computer.sandbox import pagecheck
    from cognitrix.computer.sandbox.apps import AppHost, pack_folder

    assert pagecheck.APP_CSP == APP_CSP
    src = tmp_path / 'src'
    make_page_app(src)
    (src / 'app.py').write_text(PAGE_SRC.replace('missing.css', '/abs.css'), encoding='utf-8')
    host = AppHost(str(tmp_path / 'host'))
    try:
        assert host.deploy('todo', 1, pack_folder(str(src)), f'{sys.executable} app.py', '', {}, 0)['ok']
        out = pagecheck.check_app_port(host.port_for('todo'), '', headers={'X-Cognitrix-User-Name': 'Bea'})
        assert out['ok'] and out['status'] == 200
        assert any(f.startswith('404 /abs.css') and 'make it relative' in f for f in out['failed']), out['failed']
    finally:
        host.shutdown()


async def test_check_app_without_a_browser_does_a_text_check(db, tmp_path, monkeypatch):
    from cognitrix.hosted_apps import store

    monkeypatch.setenv('COGNITRIX_CHECK_BROWSER', 'off')
    amos = await _user('Amos', 'amos@example.com')
    _as(amos, session_id='s1', agent_id='a1')
    cmd = make_page_app(store.apps_root() / 'todo-board')
    assert (await _tool('publish_app', title='Todo board', start_command=cmd)).status == 'success'
    out = await _tool('check_app', app_id='todo-board')
    assert out.status == 'success' and 'text check' in out.text and '404 missing.css' in out.text
    assert store.shot_file('todo-board', str(amos.id)) is None
    unknown = await _tool('check_app', app_id='nope')
    assert unknown.status != 'success'


# --- approvals ---------------------------------------------------------------------

def test_publish_app_asks_only_on_this_machine(monkeypatch):
    from cognitrix.safety.destructive_ops import DestructiveOpDetector

    monkeypatch.setenv('COGNITRIX_COMPUTER_SANDBOX', 'off')
    local = DestructiveOpDetector().analyze('Publish App', {'start_command': 'python3 app.py'})
    assert local.risk_level.value == 'high'
    monkeypatch.setenv('COGNITRIX_COMPUTER_SANDBOX', 'docker')
    boxed = DestructiveOpDetector().analyze('Publish App', {'start_command': 'python3 app.py'})
    assert boxed.risk_level.value == 'low'
    assert DestructiveOpDetector().analyze('App Status', {}).risk_level.value == 'low'


def test_local_host_strips_pyinstaller_env_when_frozen(tmp_path, monkeypatch):
    from cognitrix.config import settings
    from cognitrix.hosted_apps import runner

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setenv('LD_LIBRARY_PATH', '/opt/cognitrix-engine/_internal')
    monkeypatch.setenv('LD_LIBRARY_PATH_ORIG', '/usr/lib/host')
    monkeypatch.setenv('_PYI_LINUX_PROCESS_NAME', 'cognitrix-engine')
    monkeypatch.setenv('COGNITRIX_SECRET_TEST', 'hidden')
    monkeypatch.setattr(sys, 'frozen', True, raising=False)

    prev = runner._local_host
    runner._local_host = None
    try:
        host = runner.local_host()
        assert host.base_env is not None
        assert host.base_env.get('LD_LIBRARY_PATH') == '/usr/lib/host'
        assert 'LD_LIBRARY_PATH_ORIG' not in host.base_env
        assert '_PYI_LINUX_PROCESS_NAME' not in host.base_env
        assert 'COGNITRIX_SECRET_TEST' not in host.base_env
    finally:
        if runner._local_host is not None:
            runner._local_host.shutdown()
        runner._local_host = prev
