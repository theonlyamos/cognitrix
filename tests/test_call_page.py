"""Code in the pages of the sandbox browser, and what a call's page tells the
agent with it: who is speaking, what is presented, and a record of the page."""
import http.server
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from cognitrix.computer.sandbox import pages
from cognitrix.meetings import callpage

FIXTURES = Path(__file__).parent / 'fixtures'
HOST = 'meet.cognitrix.test'


# ------------------------------------------------------------------ which page, and where the socket is

def test_a_request_means_the_tab_on_that_address_called_what_the_window_is_called():
    targets = [
        {'type': 'page', 'targetId': 'a', 'url': 'https://meet.google.com/abc-defg-hij?authuser=0', 'title': 'Meet - abc'},
        {'type': 'page', 'targetId': 'b', 'url': 'https://mail.example/inbox', 'title': 'Inbox'},
        {'type': 'page', 'targetId': 'c', 'url': 'devtools://devtools/x', 'title': 'DevTools'},
        {'type': 'service_worker', 'targetId': 'd', 'url': 'https://meet.google.com/sw.js', 'title': ''},
    ]
    pick = lambda title, url: [t['targetId'] for t in pages.candidates(targets, title, url)]  # noqa: E731
    assert pick('', 'meet.google.com/abc-defg-hij') == ['a']
    assert pick('Meet - abc - Chromium', '') == ['a']
    assert pick('Inbox - Chromium', 'meet.google.com') == ['a']  # the address decides when the title is another tab's
    assert pick('Inbox - Chromium', '') == ['b']
    assert pick('Something else - Chromium', '') == []  # a title alone must match
    assert pick('', 'meet.google.com/zzz-zzzz-zzz') == []
    assert pick('', '') == ['a', 'b']  # internal pages and workers are never offered


def test_addresses_are_compared_without_scheme_query_or_www():
    assert pages.on_address('https://www.meet.google.com/abc-defg-hij/?x=1#y', 'meet.google.com/abc-defg-hij')
    assert pages.on_address('https://meet.google.com/abc-defg-hij/more', 'meet.google.com/abc-defg-hij')
    assert not pages.on_address('https://meet.google.com/abc-defg-hijk', 'meet.google.com/abc-defg-hij')
    assert not pages.on_address('https://evil.example/meet.google.com/abc', 'meet.google.com')
    assert not pages.on_address('https://meet.google.com/abc', '')


def test_the_socket_lives_in_a_folder_only_this_user_can_open(tmp_path, monkeypatch):
    private = tmp_path / 'run'
    private.mkdir(mode=0o700)
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(private))
    monkeypatch.setenv('DESKTOP_NAME', 'ada')
    assert pages.socket_path() == str(private / 'pages-ada.sock')
    assert pages.socket_path('Other/../x') == str(private / 'pages-other____x.sock')
    private.chmod(0o755)  # others can look in: not used
    assert pages.socket_path().startswith(f'/tmp/cognitrix-pages-{os.getuid()}/')


def test_no_host_is_told_apart_from_a_failing_script(tmp_path, monkeypatch):
    private = tmp_path / 'run'
    private.mkdir(mode=0o700)
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(private))
    with pytest.raises(pages.PagesError) as caught:
        pages.run('return 1', title='x', desktop='nobody')
    assert caught.value.kind == 'unavailable'


# ------------------------------------------------------------------ a real browser

def _browser() -> str | None:
    from cognitrix.computer.sandbox.pagecheck import find_browser

    return find_browser()


class _Site:
    """The made-up call page, served the way the browser will ask for it."""

    def __enter__(self):
        folder = str(FIXTURES)

        class Handler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=folder, **kwargs)

            def log_message(self, *args):
                pass

            def do_GET(self):  # noqa: N802
                if self.path.startswith('/abc-defg-hij'):
                    self.path = '/fake_meet.html'
                super().do_GET()

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        return self

    def __exit__(self, *exc):
        self.server.shutdown()


@pytest.fixture
def hosted(tmp_path, monkeypatch):
    """A headless Chromium started through the page host, on the made-up call
    page under a name of its own (the real one only loads over https)."""
    browser = _browser()
    if browser is None:
        pytest.skip('no Chromium-family browser here')
    private = tmp_path / 'run'
    private.mkdir(mode=0o700)
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(private))
    monkeypatch.setenv('DESKTOP_NAME', 'ada')
    with _Site() as site:
        address = f'{HOST}:{site.port}/abc-defg-hij'
        command = [sys.executable, '-m', 'cognitrix.computer.sandbox.pages', 'host', '--', browser,
                   '--headless=new', '--no-sandbox', '--no-proxy-server', '--disable-gpu', '--window-size=1280,800',
                   f'--host-resolver-rules=MAP {HOST} 127.0.0.1',
                   f'--user-data-dir={tmp_path / "profile"}', f'http://{address}']
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).parent.parent))
        proc = subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 40
            while True:
                try:
                    if pages.run('return [document.readyState, document.title]', url=address,
                                 timeout_s=5) == ['complete', 'Meet - abc-defg-hij']:
                        break
                except pages.PagesError:
                    pass
                if time.monotonic() > deadline or proc.poll() is not None:
                    pytest.skip('the browser did not come up here')
                time.sleep(0.3)
            yield SimpleNamespace(address=address, proc=proc, socket=pages.socket_path())
        finally:
            proc.terminate()
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()


def test_code_runs_in_the_page_and_only_the_owner_can_reach_the_browser(hosted):
    title = 'Meet - abc-defg-hij - Chromium'
    assert pages.run('return [document.title, 1 + 1]', title=title) == ['Meet - abc-defg-hij', 2]
    assert pages.run('await new Promise((r) => setTimeout(r, 50)); return {a: [1, null]}',
                     url=hosted.address) == {'a': [1, None]}
    # Sign-in pages refuse a browser that says it is automated.
    assert pages.run('return navigator.webdriver', url=hosted.address) is False
    assert pages.run('document.title', url=hosted.address) is None  # nothing returned
    assert os.stat(hosted.socket).st_mode & 0o777 == 0o600
    for code, kind in (('throw new Error("boom")', 'script'), ('return (', 'script'),
                       ('await new Promise(() => {})', 'timeout'), ('return "x".repeat(600000)', 'too_big')):
        with pytest.raises(pages.PagesError) as caught:
            pages.run(code, url=hosted.address, timeout_s=1)
        assert caught.value.kind == kind, code
    with pytest.raises(pages.PagesError) as caught:
        pages.run('return 1', title='Another window - Chromium')
    assert caught.value.kind == 'no_page'
    with pytest.raises(pages.PagesError) as caught:
        pages.run('return 1')  # no window, no address
    assert caught.value.kind == 'bad_request'
    # The page still answers after a script that never finished.
    assert pages.run('return 7', url=hosted.address) == 7


def _open(hosted, page: str, title: str) -> None:
    """Put another made-up call page in the same tab."""
    pages.run(f'location.href = "/{page}"', url=hosted.address)
    address = hosted.address.split('/')[0] + f'/{page}'
    deadline = time.monotonic() + 20
    while True:
        try:
            if pages.run('return [document.readyState, document.title]', url=address, timeout_s=5) == ['complete', title]:
                break
        except pages.PagesError:
            pass
        assert time.monotonic() < deadline, 'the page did not load'
        time.sleep(0.3)
    hosted.address = address


def test_the_watcher_reads_a_teams_page(hosted):
    _open(hosted, 'fake_teams.html', 'Teams - weekly sync')
    watch = callpage.watch_script('teams', hosts=(HOST,))
    first = pages.run(watch, url=hosted.address)
    assert first['people'] == ['Kofi Mensah (Guest)', 'Ama Owusu', 'Ada'] and first['captions'] is False
    voices = callpage.Voices(own=('Ada',))
    assert voices.take(first) and voices.people[0] == 'Kofi Mensah'
    assert pages.run('return window.captionClicks', url=hosted.address) == 1  # captions asked for once
    began = pages.run('window.play(); return Date.now()', url=hosted.address) / 1000
    for _ in range(5):
        time.sleep(1.5)
        assert voices.take(pages.run(watch, url=hosted.address))
    assert voices.info['captions'] and voices.info['classes']
    assert voices.presenting == 'Ama Owusu is sharing'
    assert voices.who(began + 0.5, began + 1.6) == 'Kofi Mensah'
    assert voices.who(began + 2.5, began + 3.6) == 'Ama Owusu'
    assert voices.who(began + 4.6, began + 5.6) == 'Esi Boateng'  # from the captions
    assert pages.run('return window.captionClicks', url=hosted.address) == 1
    # Not on a Teams address: the watcher does nothing.
    assert pages.run(callpage.watch_script('teams'), url=hosted.address) == {'off': 'not this call page'}


def test_the_watcher_reads_a_zoom_page_drawn_in_a_frame(hosted):
    _open(hosted, 'fake_zoom.html', 'Zoom - weekly sync')
    watch = callpage.watch_script('zoom', hosts=(HOST,))
    voices = callpage.Voices(own=('Ada',))
    assert voices.take(pages.run(watch, url=hosted.address))
    assert voices.people == ['Kofi Mensah', 'Ama Owusu']
    began = pages.run('window.play(); return Date.now()', url=hosted.address) / 1000
    for _ in range(4):
        time.sleep(1.5)
        assert voices.take(pages.run(watch, url=hosted.address))
    assert voices.who(began + 0.5, began + 1.6) == 'Kofi Mensah'  # the big picture of whoever speaks
    assert voices.who(began + 2.5, began + 3.6) == 'Ama Owusu'  # the tile marked as active
    assert voices.who(began + 5.0, began + 5.8) == ''
    assert voices.presenting == "You are viewing Ama Owusu's screen"


def test_which_calls_have_a_watcher():
    assert callpage.can_watch('meet') and callpage.can_watch('teams') and callpage.can_watch('zoom')
    assert not callpage.can_watch('other')
    assert 'data-participant-id' in callpage.watch_script('meet')
    assert '"kind": "zoom"' in callpage.watch_script('zoom')
    assert callpage.tile_selector('other') == '[data-participant-id]'
    assert 'video-tile' in callpage.tile_selector('teams')
    assert callpage.clean_name('Kofi Mensah (Host) (Guest)') == 'Kofi Mensah'


def test_the_browser_closes_with_its_host_and_the_socket_goes(hosted):
    hosted.proc.terminate()
    assert hosted.proc.wait(15) is not None
    assert not os.path.exists(hosted.socket)


def test_the_watcher_reads_who_speaks_from_tiles_and_captions(hosted):
    watch = callpage.script(callpage.WATCH_JS, captions=True, host=HOST)
    first = pages.run(watch, url=hosted.address)
    assert first['people'] == ['Kofi Mensah', 'Ama Owusu', 'Ada'] and first['captions'] is False
    voices = callpage.Voices(own=('Ada',))
    assert voices.take(first)
    # Asking turned the captions on (once), as the person would with the button.
    assert pages.run('return [window.captionClicks, !!document.querySelector("[role=region]")]',
                     url=hosted.address) == [1, True]
    began = pages.run('window.play(); return Date.now()', url=hosted.address) / 1000
    for _ in range(4):  # read as the call goes on, the way the engine does
        time.sleep(1.5)
        assert voices.take(pages.run(watch, url=hosted.address))
    assert voices.info['captions'] and voices.info['classes']
    assert all(voices.info['seen'][source] for source in callpage.SOURCES)
    assert voices.presenting == 'Kofi Mensah is presenting'
    assert voices.who(began + 0.5, began + 1.6) == 'Kofi Mensah'  # Meet's own class names
    assert voices.who(began + 2.5, began + 3.6) == 'Ama Owusu'  # an indicator that just keeps changing
    assert voices.who(began + 4.4, began + 5.4) == 'Esi Boateng'  # captions, and never the agent's own "You"
    assert voices.who(began + 0.4, began + 3.9) == 'Kofi Mensah and Ama Owusu'
    assert voices.who(began + 30, began + 31) == ''
    assert pages.run('return window.captionClicks', url=hosted.address) == 1
    # A record of how the page is built, without what was said in it.
    record = pages.run(callpage.script(callpage.DUMP_JS, words=False), url=hosted.address)
    assert [t['named'][0]['text'] for t in record['tiles']] == ['Kofi Mensah', 'Ama Owusu', 'Ada']
    assert 'Oaajhc' not in json.dumps(record['regions']) and 'Captions' in [r['label'] for r in record['regions']]
    assert 'budget' not in json.dumps(record['regions'])
    assert 'Turn off captions' in record['buttons'] and record['watcher']['counts']['captions'] >= 1


def test_in_a_real_browser_a_reload_is_a_new_page_for_code_and_sign_ins(hosted):
    title = 'Meet - abc-defg-hij - Chromium'
    assert pages.run('window.mine = 1; return document.title', title=title, guarded=True, details=True) == {
        'value': 'Meet - abc-defg-hij', 'url': f'http://{hosted.address}', 'title': 'Meet - abc-defg-hij'}
    with pytest.raises(pages.PagesError) as refused:
        pages.seal(title=title, url=hosted.address)
    assert refused.value.kind == 'scripted'

    def reload():
        pages.run('location.reload()', url=hosted.address)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                if pages.run('return [document.readyState, window.mine || 0]', url=hosted.address) == ['complete', 0]:
                    return
            except pages.PagesError:
                pass
            time.sleep(0.2)
        raise AssertionError('the page did not load again')

    reload()
    pages.seal(title=title, url=hosted.address)  # a page the agent ran no code in: the sign-in may go in
    with pytest.raises(pages.PagesError) as refused:
        pages.run('return 1', title=title, guarded=True)
    assert refused.value.kind == 'sealed'
    assert pages.run('return 1', title=title) == 1  # Cognitrix's own code still reads it
    pages.run('history.pushState({}, "", "#step-two"); window.mine = 0', url=hosted.address)
    with pytest.raises(pages.PagesError):  # the same loaded page under another address
        pages.run('return 1', url=hosted.address, guarded=True)
    reload()
    assert pages.run('return 1', title=title, guarded=True) == 1


def test_in_a_real_browser_only_a_picture_its_tile_marks_as_shared_is_taken(hosted):
    find = callpage.script(callpage.SHARED_JS)

    def found(seen):
        deadline = time.monotonic() + 15
        while True:
            reply = pages.run(find, url=hosted.address)
            if reply['seen'] == seen or time.monotonic() > deadline:
                return reply
            time.sleep(0.2)

    nothing = found(0)
    assert nothing['box'] is None and nothing['seen'] == 0  # the tile's video isn't playing
    # A person's camera, the biggest picture on the page, while the page says someone presents:
    # a camera is never taken for the shared screen.
    assert pages.run('return await window.camera([8, 8, 760, 428])', url=hosted.address) is True
    pages.run('document.getElementById("banner").textContent = "Kofi Mensah is presenting"', url=hosted.address)
    camera = found(1)
    assert camera['seen'] == 1 and camera['box'] is None and camera['label'] == ''
    assert callpage.shared_area(camera, None, None) == (
        None, 'no picture playing on the page is marked as a shared screen')
    # The shared screen has its own tile that says so, smaller than the camera here.
    assert pages.run('return await window.share([780, 8, 480, 270])', url=hosted.address) is True
    shared = found(2)
    assert shared['seen'] == 2 and shared['kind'] == 'video' and shared['box'] == [780, 8, 480, 270]
    assert shared['label'] == 'Kofi Mensah (Presentation)'
    assert shared['view'][0] == 1280 and shared['outer'][0] >= shared['view'][0]
    # Cut out of a picture of the window, with nothing around it.
    from PIL import Image

    window = Image.new('RGB', (shared['outer'][0], shared['outer'][1]), (10, 10, 10))
    box, why = callpage.shared_area(shared, window, SimpleNamespace(elements=[], origin=(0, 0), scale=1.0))
    top = shared['outer'][1] - shared['view'][1]
    assert why == '' and box == (780, top + 8, 1260, top + 278)


# ------------------------------------------------------------------ the desktop's driver

def _remote(monkeypatch, run=None):
    from cognitrix.computer import Driver, WindowInfo
    from cognitrix.computer.sandbox.client import RemoteDriver
    from cognitrix.computer.sandbox.worker import Worker
    from tests.test_background_computer_use import FakeBackend

    backend = FakeBackend()
    backend.windows[7] = WindowInfo(7, 'Meet - abc-defg-hij - Chromium', 'chromium', 20, rect=(0, 0, 1280, 800))
    worker = Worker(Driver(backend, sandbox=True))
    asked = []

    def default(code, *, title='', url='', timeout_s=10.0, desktop=None, guarded=False, details=False):
        asked.append((code, title, url))
        return {'value': {'title': title}, 'url': 'https://' + (url or 'x.example'), 'title': title, 'guarded': guarded}

    monkeypatch.setattr(pages, 'run', run or default)

    class Box:
        def request(self, method, path, body=None, timeout=None):
            return worker.call(body['method'], body.get('args') or {}, body.get('actor'))

    return RemoteDriver(Box(), 'ada'), worker, asked


def test_the_driver_runs_code_in_a_chromium_windows_page(monkeypatch):
    from cognitrix.computer import Blocked, HumanControl, Stale, Unsupported

    remote, worker, asked = _remote(monkeypatch)
    assert remote.page_script(7, 'return 1', url='meet.google.com') == {'title': 'Meet - abc-defg-hij - Chromium'}
    assert asked == [('return 1', 'Meet - abc-defg-hij - Chromium', 'meet.google.com')]
    with pytest.raises(Unsupported):  # not a browser
        remote.page_script(2, 'return 1')
    with pytest.raises(Blocked):  # a terminal
        remote.page_script(4, 'return 1')
    with pytest.raises(Stale):
        remote.page_script(99, 'return 1')
    worker.driver.hold('Sam')  # the person has the computer: the agent runs nothing
    with pytest.raises(HumanControl):
        remote.page_script(7, 'return 1')
    assert len(asked) == 1


def test_an_agent_the_person_stopped_runs_no_code_in_pages(monkeypatch):
    from cognitrix.computer import Actor, Blocked, current_actor

    remote, worker, asked = _remote(monkeypatch)
    token = current_actor.set(Actor(agent_id='a1', agent='Ada'))
    try:
        assert remote.page_script(7, 'return 1')
        worker.stop_agent('a1')  # Stop on the agent cursor
        with pytest.raises(Blocked, match='pressed Stop'):
            remote.page_script(7, 'document.querySelector("form").submit()')
        current_actor.set(Actor(agent_id='a2', agent='Kojo'))  # another agent carries on
        assert remote.page_script(7, 'return 1')
    finally:
        current_actor.reset(token)
    assert len(asked) == 2


def test_page_errors_reach_the_agent_as_what_they_mean(monkeypatch):
    from cognitrix.computer import Blocked, DriverError, Stale, Unsupported

    kind = ['unavailable']

    def run(code, **kwargs):
        raise pages.PagesError(kind[0], 'Error: boom')

    remote, _worker, _ = _remote(monkeypatch, run)
    with pytest.raises(Unsupported, match='without page scripts'):
        remote.page_script(7, 'return 1')
    kind[0] = 'no_page'
    with pytest.raises(Stale):
        remote.page_script(7, 'return 1')
    kind[0] = 'script'
    with pytest.raises(DriverError, match='boom'):
        remote.page_script(7, 'throw new Error("boom")')
    kind[0] = 'sealed'  # a saved sign-in was typed into the page
    with pytest.raises(Blocked, match='boom'):
        remote.page_script(7, 'return 1')


def test_an_agents_code_is_guarded_unless_cognitrix_itself_asks(monkeypatch):
    remote, _worker, _ = _remote(monkeypatch)
    assert remote.page_script(7, 'return 1', details=True) == {
        'value': {'title': 'Meet - abc-defg-hij - Chromium'}, 'url': 'https://x.example',
        'title': 'Meet - abc-defg-hij - Chromium'}
    seen = []
    monkeypatch.setattr(pages, 'run', lambda code, **kw: seen.append(kw['guarded']) or {'value': 1})
    remote.page_script(7, 'return 1')
    remote.page_script(7, 'return 1', guarded=False)  # reading a call's page
    assert seen == [True, False]


def test_a_page_is_closed_to_the_agents_code_before_a_saved_sign_in_is_typed(monkeypatch):
    from cognitrix.computer import Blocked, DriverError, Stale

    remote, _worker, _ = _remote(monkeypatch)
    asked, kind = [], [None]

    def seal(*, title='', url='', desktop=None):
        asked.append((title, url))
        if kind[0]:
            raise pages.PagesError(kind[0], 'You ran code in this page')

    monkeypatch.setattr(pages, 'seal', seal)
    assert remote.page_seal(7, url='github.com') is True
    assert asked == [('Meet - abc-defg-hij - Chromium', 'github.com')]
    assert remote.page_seal(2) is False and len(asked) == 1  # not Chromium: no code runs in its pages
    kind[0] = 'unavailable'  # this browser was started without page scripts: the same
    assert remote.page_seal(7) is False
    kind[0] = 'scripted'
    with pytest.raises(Blocked, match='You ran code'):
        remote.page_seal(7)
    kind[0] = 'browser'  # the browser couldn't say: nothing is typed
    with pytest.raises(DriverError, match="Couldn't check the page"):
        remote.page_seal(7)
    with pytest.raises(Stale):
        remote.page_seal(99)


class _Tabs:
    """The browser's DevTools pipe, for a few tabs that can load new pages."""

    def __init__(self, **tabs):
        self.tabs = {name: {'title': title, 'url': url, 'loaded': 1} for name, (title, url) in tabs.items()}
        self.ran = []
        self.on_event = None

    def call(self, method, params=None, session=None, timeout=10.0):
        tab = (session or '')[2:]
        if method == 'Target.getTargets':
            return {'targetInfos': [{'type': 'page', 'targetId': name, 'title': t['title'], 'url': t['url']}
                                    for name, t in self.tabs.items()]}
        if method == 'Target.attachToTarget':
            return {'sessionId': 's-' + params['targetId']}
        if method == 'Page.getFrameTree':
            return {'frameTree': {'frame': {'id': tab, 'loaderId': f"{tab}-{self.tabs[tab]['loaded']}"}}}
        if method == 'Runtime.evaluate':
            if params['expression'] == 'document.visibilityState':
                return {'result': {'value': 'visible'}}
            if params['expression'] == 'document.title':
                return {'result': {'value': self.tabs[tab]['title']}}
            self.ran.append(tab)
            return {'result': {'value': 'ok'}}
        raise AssertionError(method)


def test_an_agents_code_and_a_saved_sign_in_never_share_a_loaded_page():
    tabs = _Tabs(shop=('Shop', 'https://shop.example/cart'), login=('Sign in', 'https://github.com/login'))
    browser = pages.Browser(tabs)

    # Code ran in the sign-in page: it could be waiting for the password, so none is typed there...
    assert browser.run('return 1', title='Sign in - Chromium', guarded=True)['value'] == 'ok'
    with pytest.raises(pages.PagesError) as refused:
        browser.seal('Sign in - Chromium', 'github.com')
    assert refused.value.kind == 'scripted' and 'press F5' in str(refused.value)
    # ...until the page is loaded again. A change within the page is still the same page.
    tabs.tabs['login']['url'] = 'https://github.com/login#again'
    with pytest.raises(pages.PagesError):
        browser.seal('Sign in - Chromium', 'github.com')
    tabs.tabs['login']['loaded'] += 1
    assert browser.seal('Sign in - Chromium', 'github.com') == 1

    # Now it holds a sign-in: the agent's code stays out, Cognitrix's own code and other tabs carry on.
    with pytest.raises(pages.PagesError) as refused:
        browser.run('return document.querySelector("input[type=password]").value', title='Sign in - Chromium',
                    guarded=True)
    assert refused.value.kind == 'sealed' and tabs.ran == ['login']
    assert browser.run('return 1', title='Sign in - Chromium')['value'] == 'ok'
    assert browser.run('return 1', title='Shop - Chromium', guarded=True)['value'] == 'ok'
    # Signed in: the site loads its next page, and code runs there as usual.
    tabs.tabs['login'].update(title='GitHub', url='https://github.com/', loaded=3)
    assert browser.run('return 1', title='GitHub - Chromium', guarded=True)['value'] == 'ok'


def test_when_the_tab_cannot_be_told_every_open_page_counts():
    tabs = _Tabs(shop=('Shop', 'https://shop.example/cart'), login=('Sign in', 'https://github.com/login'))
    browser = pages.Browser(tabs)
    browser.run('return 1', title='Shop - Chromium', guarded=True)
    # The window's title matches no tab (it just changed): the page the agent ran code in may be the one.
    with pytest.raises(pages.PagesError) as refused:
        browser.seal('Something else - Chromium', '')
    assert refused.value.kind == 'scripted'
    tabs.tabs['shop']['loaded'] += 1
    assert browser.seal('Something else - Chromium', '') == 2
    for title in ('Shop - Chromium', 'Sign in - Chromium'):
        with pytest.raises(pages.PagesError):
            browser.run('return 1', title=title, guarded=True)
    assert pages.Browser(tabs).handle({'op': 'seal', 'title': 'Shop - Chromium'}) == {'ok': True, 'pages': 1}
    assert pages.Browser(tabs).handle({'op': 'run', 'code': 'return 1', 'title': 'Shop - Chromium',
                                       'guarded': True})['ok'] is True


def test_an_older_computer_says_it_cannot_run_page_code():
    from cognitrix.computer import Unsupported
    from cognitrix.computer.sandbox.client import RemoteDriver

    class Box:
        def request(self, method, path, body=None, timeout=None):
            return {'ok': False, 'error': 'bad_method', 'message': "unknown method 'page_script'"}

    with pytest.raises(Unsupported, match='too old'):
        RemoteDriver(Box(), 'ada').page_script(7, 'return 1')


def test_a_desktops_worker_only_answers_its_supervisor():
    import urllib.error
    import urllib.request

    from cognitrix.computer.sandbox.worker import serve

    class Quiet:
        def call(self, method, args, actor):
            return {'ok': True, 'result': method}

    server = serve(Quiet(), 0, token='s3cret')
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{server.server_address[1]}/call'

    def post(headers):
        request = urllib.request.Request(url, data=b'{"method": "status"}',
                                         headers={'Content-Type': 'application/json', **headers})
        with urllib.request.urlopen(request, timeout=5) as reply:  # noqa: S310
            return json.loads(reply.read())

    try:
        assert post({'X-Worker-Token': 's3cret'}) == {'ok': True, 'result': 'status'}
        for headers in ({}, {'X-Worker-Token': 'guess'}):  # another agent's program on the same machine
            with pytest.raises(urllib.error.HTTPError) as refused:
                post(headers)
            assert refused.value.code == 403
    finally:
        server.shutdown()


def test_the_supervisor_gives_each_worker_its_own_token(monkeypatch):
    from cognitrix.computer.sandbox import supervisor

    one = supervisor.Desktop('a', 1, 'p', 'f')
    two = supervisor.Desktop('b', 2, 'p', 'f')
    assert one.worker_token and one.worker_token != two.worker_token
    sent = {}

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"ok": true}'

    def urlopen(request, timeout=None):
        sent.update(request.headers)
        return Reply()

    monkeypatch.setattr(supervisor.urllib.request, 'urlopen', urlopen)
    sup = supervisor.Supervisor.__new__(supervisor.Supervisor)
    assert sup._call_worker(one, {'method': 'status'}) == {'ok': True}
    assert sent.get('X-worker-token') == one.worker_token


# ------------------------------------------------------------------ settings

def test_names_from_the_page_are_tidied_and_the_agents_own_are_left_out():
    assert callpage.clean_name('  Kofi   Mensah (Host) ') == 'Kofi Mensah'
    assert callpage.clean_name('Ama Owusu (Presentation)') == 'Ama Owusu'
    assert callpage.clean_name('x' * 200) == '' and callpage.clean_name(None) == ''
    voices = callpage.Voices(own=('Ada', 'Ada Notes'))
    assert not voices.take('nothing') and not voices.take({'off': 'not a Meet page'})
    assert voices.take({'now': 10_000, 'spans': [['captions', 'You', 1000, 9000], ['classes', 'ada', 1000, 9000],
                                                  ['made up', 'Eve', 1000, 9000], ['captions', 'Kofi', 'x', 2],
                                                  ['activity', 'Ama Owusu', 8000, 9000]]})
    assert voices.spans == [('activity', 'Ama Owusu', 8.0, 9.0)] and voices.until == 10.0
    assert voices.who(8.0, 9.0) == 'Ama Owusu'
    assert voices.who(1.0, 2.0) == '' and voices.who(9.0, 9.0) == ''


async def test_the_slides_switch_is_a_meeting_setting_old_tables_get(tmp_path):
    from cognitrix import config
    from cognitrix.meetings import extras

    assert extras.MeetingSettings(user_id='u').slides is True
    assert extras.MeetingSettings(user_id='u', slides=None).slides is True  # a row from before the column
    assert extras.MeetingSettings(user_id='u', slides=0).slides is False
    assert extras.settings_view(extras.MeetingSettings(user_id='u', slides=False))['slides'] is False
    assert ('slides', 'BOOLEAN') in config._MEETING_SETTINGS_MIGRATION_COLUMNS
    # A record of the call's page by itself is the other way round: off unless turned on.
    assert extras.MeetingSettings(user_id='u').page_records is False
    assert extras.MeetingSettings(user_id='u', page_records=None).page_records is False
    assert extras.MeetingSettings(user_id='u', page_records=1).page_records is True
    assert extras.settings_view(extras.MeetingSettings(user_id='u'))['page_records'] is False
    assert ('page_records', 'BOOLEAN') in config._MEETING_SETTINGS_MIGRATION_COLUMNS
    assert extras.MeetingSettings.table_name() == 'meeting_settings'
    source = Path(config.__file__).read_text()
    assert source.count("('meeting_settings', _MEETING_SETTINGS_MIGRATION_COLUMNS)") == 2  # SQLite and the others


def test_each_caption_line_keeps_its_own_speaker_and_comma_names_stay_whole(hosted):
    _open(hosted, 'fake_zoom_captions.html', 'Zoom - captions')
    watch = callpage.watch_script('zoom', hosts=(HOST,))
    first = pages.run(watch, url=hosted.address)
    assert first['people'] == ['Mensah, Kofi', 'Mensah, Ama']
    pages.run("window.say('Kofi Mensah', 'Good morning all'); return 1", url=hosted.address)
    time.sleep(0.8)
    pages.run("window.say('Ama Owusu', 'Morning Kofi'); return 1", url=hosted.address)
    time.sleep(0.8)
    spans = pages.run(watch, url=hosted.address)['spans']
    assert [span[1] for span in spans if span[0] == 'captions'] == ['Kofi Mensah', 'Ama Owusu']


def test_two_tabs_that_look_the_same_are_refused_when_one_is_asked_for():
    browser = pages.Browser.__new__(pages.Browser)
    tabs = [{'type': 'page', 'targetId': 'a', 'url': 'https://app.zoom.us/wc/1/join', 'title': 'Zoom'},
            {'type': 'page', 'targetId': 'b', 'url': 'https://app.zoom.us/wc/2/join', 'title': 'Zoom'}]
    browser.targets = lambda: tabs
    browser._showing = lambda target_id: True
    assert browser.pick('Zoom - Chromium', 'app.zoom.us')['targetId'] == 'a'
    with pytest.raises(pages.PagesError) as caught:
        browser.pick('Zoom - Chromium', 'app.zoom.us', one=True)
    assert caught.value.kind == 'ambiguous'
    browser._showing = lambda target_id: target_id == 'b'
    assert browser.pick('Zoom - Chromium', 'app.zoom.us', one=True)['targetId'] == 'b'
