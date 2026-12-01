"""Run code in the pages of a sandbox desktop's own browser.

The desktop's Chromium is started through :func:`host` (see
``sandbox/desktop/bin/chromium``), which gives it a DevTools pipe instead of
a debugging port: only the process that started the browser can talk to it,
so there is nothing on the network for another agent's programs to connect
to. The host answers on a Unix socket in the agent's own private folder:

    {"op": "run", "code": "return document.title", "title": "...", "url": "..."}
    -> {"ok": true, "value": "...", "url": "...", "title": "..."}
    -> {"ok": false, "error": "no_page" | "script" | "timeout" | ..., "message": "..."}
    {"op": "seal", "title": "...", "url": "..."}   (before a saved sign-in is typed)

``code`` is the body of an async function run in the page; what it returns
must be plain data (JSON). ``title`` is the browser window's title and
``url`` an address (without the scheme) the page must be on; the page is the
tab that matches them, the one showing if several do.

An agent's own code (``"guarded": true``) and saved sign-ins never share a
loaded page: code is refused in a page a sign-in was typed into, and a
sign-in is refused in a page the agent ran code in, until the tab loads a
page anew. Cognitrix's own code (reading a call's page) isn't guarded. Other
programs of the agent's own Linux user can still reach its browser, as they
could before: this keeps the page tool honest, it is not a wall.

Standard library only: the sandbox image copies ``cognitrix/computer`` in
without the rest of Cognitrix.

    python3 -m cognitrix.computer.sandbox.pages host -- /usr/bin/chromium --flag ...
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
from urllib.parse import urlsplit

logger = logging.getLogger('cognitrix.sandbox.pages')

MAX_REQUEST = 256 * 1024
MAX_RESULT = 512 * 1024
MAX_TIMEOUT_S = 60.0
PIPE_FLAGS = ('--remote-debugging-pipe',
              # A DevTools pipe alone makes pages see an automated browser
              # (navigator.webdriver), and sign-in pages refuse those.
              '--disable-blink-features=AutomationControlled')
_INTERNAL = ('devtools://', 'chrome://', 'chrome-extension://', 'chrome-untrusted://', 'chrome-error://')
MAX_DOCUMENTS = 2000
"""Loaded pages remembered as run in by an agent, or as holding a sign-in."""
SEALED = ('A saved sign-in was typed into this page, and its value stays hidden from you, so code does not run in '
          'it. Finish signing in with the window tools; once the site has loaded its next page (or you loaded this '
          'one again) code runs as usual.')
SCRIPTED = ("You ran code in this page, so a saved sign-in isn't typed into it. Load the page again (open its "
            'address with open_app, or press F5), look at the window, then type the sign-in.')


class PagesError(Exception):
    """``kind``: 'unavailable' (no host: an older image, or the browser was
    started some other way), 'no_page', 'script', 'timeout', 'too_big',
    'bad_request', 'browser', or, for an agent's own code and saved sign-ins
    (which never share a loaded page), 'sealed' and 'scripted'."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


# ------------------------------------------------------------------ where the socket is

def _private_dir(path: str) -> bool:
    """A folder of our own that nobody else can look into."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077


def socket_path(desktop: str | None = None) -> str:
    """The page host's socket for ``desktop`` (this process's by default), in
    a folder only this user can open. Raises OSError when there is no such
    folder to be had."""
    name = re.sub(r'[^a-z0-9_-]', '_', (desktop or os.environ.get('DESKTOP_NAME') or 'main').lower())[:48]
    base = os.environ.get('XDG_RUNTIME_DIR') or ''
    if not _private_dir(base):
        base = f'/tmp/cognitrix-pages-{os.getuid()}'
        try:
            os.mkdir(base, 0o700)
        except FileExistsError:
            pass
        if not _private_dir(base):
            raise OSError(f'{base} is not a private folder')
    return os.path.join(base, f'pages-{name}.sock')


# ------------------------------------------------------------------ asking the host

def ask(request: dict, desktop: str | None = None, timeout: float = 15.0) -> dict:
    """One request to the page host of ``desktop``; the reply, or PagesError('unavailable')."""
    try:
        path = socket_path(desktop)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except OSError as exc:
        raise PagesError('unavailable', str(exc)) from None
    try:
        sock.settimeout(timeout)
        try:
            sock.connect(path)
        except OSError:
            raise PagesError('unavailable', 'no page host is running for this browser') from None
        try:
            sock.sendall(json.dumps(request).encode() + b'\n')
            data = b''
            while not data.endswith(b'\n'):
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
                if len(data) > MAX_RESULT + 4096:
                    raise PagesError('too_big', 'The page host sent too much back.')
        except TimeoutError:
            raise PagesError('timeout', 'The browser took too long to answer.') from None
        except OSError as exc:
            raise PagesError('browser', f'The page host stopped answering ({exc}).') from None
        try:
            reply = json.loads(data or b'{}')
        except ValueError:
            reply = None
        if not isinstance(reply, dict) or 'ok' not in reply:
            raise PagesError('browser', 'The page host closed the connection.')
        return reply
    finally:
        sock.close()


def run(code: str, *, title: str = '', url: str = '', timeout_s: float = 10.0, desktop: str | None = None,
        guarded: bool = False, details: bool = False, one: bool = False):
    """Run ``code`` in a page of the desktop's browser; what it returned. Raises PagesError.

    ``guarded``: this is an agent's own code, which is kept apart from saved
    sign-ins (see ``Browser.run``). ``details``: return the page's address
    and title with the value."""
    timeout_s = max(0.5, min(float(timeout_s or 10.0), MAX_TIMEOUT_S))
    request = {'op': 'run', 'code': str(code), 'title': title or '', 'url': url or '', 'timeout': timeout_s}
    if guarded:
        request['guarded'] = True
    if one:
        # Refuse (``ambiguous``) rather than choose when several tabs fit.
        request['one'] = True
    reply = ask(request, desktop, timeout=timeout_s + 5)
    if not reply.get('ok'):
        raise PagesError(str(reply.get('error') or 'browser'), str(reply.get('message') or 'The script failed.'))
    if details:
        return {'value': reply.get('value'), 'url': str(reply.get('url') or ''), 'title': str(reply.get('title') or '')}
    return reply.get('value')


def seal(*, title: str = '', url: str = '', desktop: str | None = None) -> None:
    """A saved sign-in is about to be typed into this page: from now on an
    agent's own code doesn't run in it. Raises PagesError('scripted') when
    the agent already ran code there, so nothing must be typed."""
    reply = ask({'op': 'seal', 'title': title or '', 'url': url or ''}, desktop)
    if not reply.get('ok'):
        raise PagesError(str(reply.get('error') or 'browser'), str(reply.get('message') or 'Could not check the page.'))


# ------------------------------------------------------------------ which page

def page_key(url: str) -> str:
    """An address without its scheme, 'www.', query and trailing slash: what two pages are compared by."""
    raw = (url or '').strip()
    try:
        parts = urlsplit(raw if '://' in raw else '//' + raw)
    except ValueError:
        return ''
    host = (parts.hostname or '').lower()
    if host.startswith('www.'):
        host = host[4:]
    if parts.port:
        host += f':{parts.port}'
    return (host + parts.path).rstrip('/')


def on_address(page_url: str, wanted: str) -> bool:
    """``page_url`` is ``wanted`` or a page under it."""
    have, want = page_key(page_url), page_key(wanted)
    return bool(want) and (have == want or have.startswith(want + '/'))


def shows_title(window_title: str, page_title: str) -> bool:
    """A browser window called ``window_title`` can be showing a tab called ``page_title``."""
    window_title, page_title = (window_title or '').strip(), (page_title or '').strip()
    return bool(page_title) and (window_title == page_title or window_title.startswith(page_title + ' - '))


def candidates(targets: list[dict], title: str, url: str) -> list[dict]:
    """The tabs a request can mean: on ``url`` if given, and called what the
    window is called if any tab is (a title alone must match)."""
    pages = [t for t in targets
             if t.get('type') == 'page' and not str(t.get('url') or '').startswith(_INTERNAL)]
    if url:
        pages = [t for t in pages if on_address(str(t.get('url') or ''), url)]
    if title:
        named = [t for t in pages if shows_title(title, str(t.get('title') or ''))]
        if named or not url:
            pages = named
    return pages


# ------------------------------------------------------------------ the browser's DevTools pipe

class Pipe:
    """DevTools over the browser's pipe: JSON messages that end in a zero byte."""

    def __init__(self, write_fd: int, read_fd: int):
        self._write_fd, self._read_fd = write_fd, read_fd
        self._send_lock = threading.Lock()
        self._guard = threading.Lock()
        self._next = 0
        self._waiting: dict[int, list] = {}  # id -> [event, reply]
        self.closed = threading.Event()
        self.on_event = None
        threading.Thread(target=self._read, daemon=True, name='devtools-pipe').start()

    def _read(self) -> None:
        buf = b''
        try:
            while True:
                chunk = os.read(self._read_fd, 1 << 16)
                if not chunk:
                    break
                buf += chunk
                while b'\0' in buf:
                    raw, buf = buf.split(b'\0', 1)
                    try:
                        self._got(json.loads(raw))
                    except ValueError:
                        continue
        except OSError:
            pass
        self.closed.set()
        with self._guard:
            waiting, self._waiting = list(self._waiting.values()), {}
        for slot in waiting:
            slot[0].set()

    def _got(self, data: dict) -> None:
        if 'id' in data:
            with self._guard:
                slot = self._waiting.pop(data['id'], None)
            if slot is not None:
                slot[1] = data
                slot[0].set()
        elif self.on_event is not None and 'method' in data:
            try:
                self.on_event(data)
            except Exception:
                logger.debug('devtools event handler failed', exc_info=True)

    def call(self, method: str, params: dict | None = None, session: str | None = None,
             timeout: float = 10.0) -> dict:
        if self.closed.is_set():
            raise PagesError('browser', 'The browser has closed.')
        slot: list = [threading.Event(), None]
        with self._guard:
            self._next += 1
            number = self._next
            self._waiting[number] = slot
        message: dict = {'id': number, 'method': method, 'params': params or {}}
        if session:
            message['sessionId'] = session
        try:
            with self._send_lock:
                data = json.dumps(message).encode() + b'\0'
                while data:
                    data = data[os.write(self._write_fd, data):]
        except OSError:
            with self._guard:
                self._waiting.pop(number, None)
            raise PagesError('browser', 'The browser has closed.') from None
        if not slot[0].wait(timeout):
            with self._guard:
                self._waiting.pop(number, None)
            raise PagesError('timeout', f'{method} took longer than {timeout:g} s.')
        reply = slot[1]
        if reply is None:
            raise PagesError('browser', 'The browser has closed.')
        if 'error' in reply:
            error = reply['error'] or {}
            raise PagesError('gone' if _session_gone(error) else 'browser',
                             f"{method}: {error.get('message') or 'failed'}")
        return reply.get('result') or {}


def _session_gone(error: dict) -> bool:
    text = str(error.get('message') or '').lower()
    return error.get('code') == -32001 or 'session with given id not found' in text or 'no target with' in text


class Browser:
    """Finds the tab a request means and runs code in it."""

    def __init__(self, pipe: Pipe):
        self.pipe = pipe
        self._sessions: dict[str, str] = {}  # target id -> session id
        self._guard = threading.Lock()
        # Loaded pages (tab, document) an agent's own code ran in, and ones a
        # saved sign-in was typed into: the two never share a loaded page, so
        # code can't read a sign-in out of its field or wait there for one.
        self._scripted: dict[tuple[str, str], None] = {}
        self._sealed: dict[tuple[str, str], None] = {}
        pipe.on_event = self._event

    def _event(self, data: dict) -> None:
        if data.get('method') == 'Target.detachedFromTarget':
            gone = (data.get('params') or {}).get('sessionId')
            with self._guard:
                for target, session in list(self._sessions.items()):
                    if session == gone:
                        del self._sessions[target]

    def targets(self) -> list[dict]:
        return self.pipe.call('Target.getTargets').get('targetInfos') or []

    def _session(self, target_id: str) -> str:
        with self._guard:
            session = self._sessions.get(target_id)
        if session:
            return session
        session = self.pipe.call('Target.attachToTarget', {'targetId': target_id, 'flatten': True})['sessionId']
        with self._guard:
            self._sessions[target_id] = session
        return session

    def _forget(self, target_id: str) -> None:
        with self._guard:
            self._sessions.pop(target_id, None)

    def _ask_page(self, target_id: str, method: str, params: dict, timeout: float) -> dict:
        for attempt in (0, 1):
            try:
                return self.pipe.call(method, params, self._session(target_id), timeout=timeout)
            except PagesError as exc:
                if exc.kind != 'gone':
                    raise
                self._forget(target_id)  # the tab was detached: attach again, once
                if attempt:
                    raise PagesError('no_page', str(exc)) from None
        raise PagesError('no_page', 'The page has closed.')

    def _evaluate(self, target_id: str, expression: str, timeout: float) -> dict:
        return self._ask_page(target_id, 'Runtime.evaluate',
                              {'expression': expression, 'awaitPromise': True, 'returnByValue': True}, timeout)

    def _document(self, target_id: str) -> tuple[str, str]:
        """The page a tab has loaded now: a reload or another address makes a
        new one, a change within the page (a hash, pushState) does not."""
        tree = self._ask_page(target_id, 'Page.getFrameTree', {}, 5.0)
        loaded = str(((tree.get('frameTree') or {}).get('frame') or {}).get('loaderId') or '')
        if not loaded:
            raise PagesError('browser', "The browser didn't say which page this is.")
        return target_id, loaded

    @staticmethod
    def _keep(pages: dict, document: tuple[str, str]) -> None:
        pages[document] = None
        while len(pages) > MAX_DOCUMENTS:
            del pages[next(iter(pages))]

    def _showing(self, target_id: str) -> bool:
        try:
            out = self._evaluate(target_id, 'document.visibilityState', 3.0)
        except PagesError:
            return False
        return (out.get('result') or {}).get('value') == 'visible'

    def _title(self, target_id: str) -> str:
        try:
            out = self._evaluate(target_id, 'document.title', 3.0)
        except PagesError:
            return ''
        return str((out.get('result') or {}).get('value') or '')

    def pick(self, title: str, url: str, one: bool = False) -> dict:
        targets = self.targets()
        pages = candidates(targets, title, url)
        if not pages and title and not url:
            # The browser's list of tabs can be a moment behind a page that
            # just loaded or renamed itself: ask the pages themselves.
            pages = [t for t in candidates(targets, '', '')
                     if shows_title(title, self._title(str(t.get('targetId'))))]
        if len(pages) > 1:
            pages = [t for t in pages if self._showing(str(t.get('targetId')))] or pages
        if not pages:
            raise PagesError('no_page', 'No tab of this browser matches that window.')
        if one and len(pages) > 1:
            raise PagesError('ambiguous', 'More than one tab of this browser matches that window.')
        return pages[0]

    def run(self, code: str, title: str = '', url: str = '', timeout: float = 10.0, guarded: bool = False,
            one: bool = False) -> dict:
        if not title and not url:
            raise PagesError('bad_request', 'Say which window or address the page is on.')
        target = self.pick(title, url, one)
        if guarded:
            document = self._document(str(target.get('targetId')))
            with self._guard:
                if document in self._sealed:
                    raise PagesError('sealed', SEALED)
                self._keep(self._scripted, document)
        out = self._evaluate(str(target.get('targetId')), '(async () => {\n' + code + '\n})()', timeout)
        problem = out.get('exceptionDetails')
        if problem:
            thrown = problem.get('exception') or {}
            message = thrown.get('description') or thrown.get('value') or problem.get('text') or 'The script failed.'
            raise PagesError('script', str(message)[:2000])
        value = (out.get('result') or {}).get('value')
        if len(json.dumps(value)) > MAX_RESULT:
            raise PagesError('too_big', f'The script returned more than {MAX_RESULT // 1024} KB.')
        return {'value': value, 'url': target.get('url') or '', 'title': target.get('title') or ''}

    def seal(self, title: str = '', url: str = '') -> int:
        """Before a saved sign-in is typed: refuse when the agent ran code in
        the page, else keep its code out of it from now on. When the browser
        can't tell which tab the window shows, every open page counts."""
        try:
            tabs = [self.pick(title, url)] if title or url else []
        except PagesError as exc:
            if exc.kind != 'no_page':
                raise
            tabs = []
        tabs = tabs or candidates(self.targets(), '', '')
        documents = []
        for tab in tabs:
            try:
                documents.append(self._document(str(tab.get('targetId'))))
            except PagesError as exc:
                if exc.kind != 'no_page':  # a tab that closed meanwhile holds nothing
                    raise
        with self._guard:
            if any(document in self._scripted for document in documents):
                raise PagesError('scripted', SCRIPTED)
            for document in documents:
                self._keep(self._sealed, document)
        return len(documents)

    def handle(self, request: dict) -> dict:
        try:
            op = request.get('op')
            if op == 'pages':
                return {'ok': True, 'pages': [{'url': t.get('url') or '', 'title': t.get('title') or ''}
                                              for t in candidates(self.targets(), '', '')]}
            if op == 'run':
                code = request.get('code')
                if not isinstance(code, str) or not code.strip():
                    raise PagesError('bad_request', 'No code to run.')
                timeout = max(0.5, min(float(request.get('timeout') or 10.0), MAX_TIMEOUT_S))
                return {'ok': True, **self.run(code, str(request.get('title') or ''),
                                               str(request.get('url') or ''), timeout,
                                               guarded=bool(request.get('guarded')),
                                               one=bool(request.get('one')))}
            if op == 'seal':
                return {'ok': True, 'pages': self.seal(str(request.get('title') or ''), str(request.get('url') or ''))}
            raise PagesError('bad_request', f'unknown op {op!r}')
        except PagesError as exc:
            return {'ok': False, 'error': exc.kind, 'message': str(exc)}
        except Exception as exc:  # keep the host alive
            logger.exception('page host request failed')
            return {'ok': False, 'error': 'browser', 'message': f'{type(exc).__name__}: {exc}'}


# ------------------------------------------------------------------ the socket

def _same_user(conn: socket.socket) -> bool:
    try:
        _pid, uid, _gid = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                              struct.calcsize('3i')))
    except (OSError, AttributeError, struct.error):
        return False
    return uid in (os.getuid(), 0)


def _answer(conn: socket.socket, browser: Browser) -> None:
    try:
        conn.settimeout(MAX_TIMEOUT_S + 10)
        if not _same_user(conn):
            return
        data = b''
        while not data.endswith(b'\n') and len(data) <= MAX_REQUEST:
            chunk = conn.recv(65536)
            if not chunk:
                break
            data += chunk
        try:
            request = json.loads(data) if len(data) <= MAX_REQUEST else None
        except ValueError:
            request = None
        reply = browser.handle(request) if isinstance(request, dict) else \
            {'ok': False, 'error': 'bad_request', 'message': 'invalid request'}
        conn.sendall(json.dumps(reply).encode() + b'\n')
    except OSError:
        pass
    finally:
        conn.close()


def listen(path: str) -> socket.socket | None:
    """The host's socket at ``path``, or None when another host of this
    desktop already has it (a second browser start that handed over to the
    first)."""
    lock = os.open(path + '.lock', os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(lock)
        return None
    # The lock is ours for as long as this process lives (the descriptor
    # stays open): whatever is at the path is left over from a host that died.
    try:
        os.unlink(path)
    except OSError:
        pass
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        server.bind(path)
    finally:
        os.umask(old)
    server.listen(16)
    return server


def serve(server: socket.socket, browser: Browser) -> None:
    while True:
        try:
            conn, _ = server.accept()
        except OSError:
            return
        threading.Thread(target=_answer, args=(conn, browser), daemon=True).start()


# ------------------------------------------------------------------ starting the browser

def _high(fd: int) -> int:
    """``fd`` moved out of the way of 3 and 4."""
    new = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 10)
    os.close(fd)
    return new


def start_browser(command: list[str]) -> tuple[subprocess.Popen, Pipe]:
    """Start the browser with a DevTools pipe: it reads on its descriptor 3 and writes on 4."""
    to_browser_r, to_browser_w = (_high(fd) for fd in os.pipe())
    from_browser_r, from_browser_w = (_high(fd) for fd in os.pipe())
    os.dup2(to_browser_r, 3, inheritable=True)
    os.dup2(from_browser_w, 4, inheritable=True)
    try:
        proc = subprocess.Popen([*command, *PIPE_FLAGS], pass_fds=(3, 4), close_fds=True)  # noqa: S603
    finally:
        for fd in (3, 4, to_browser_r, from_browser_w):
            os.close(fd)
    return proc, Pipe(to_browser_w, from_browser_r)


def host(command: list[str], path: str | None = None) -> int:
    """Run the browser ``command`` and answer page requests until it exits."""
    try:
        proc, pipe = start_browser(command)
    except Exception:
        logger.exception('could not start the browser with a DevTools pipe')
        os.execv(command[0], command)  # noqa: S606 (the browser itself, without page scripts)
        raise
    server = None
    try:
        path = path or socket_path()
        server = listen(path)
    except OSError:
        logger.warning('no private folder for the page host socket; page scripts are off', exc_info=True)
    if server is not None:
        threading.Thread(target=serve, args=(server, Browser(pipe)), daemon=True).start()

    def stop(*_: object) -> None:
        if proc.poll() is None:
            proc.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    while True:
        try:
            code = proc.wait()
            break
        except InterruptedError:
            continue
    if server is not None:
        server.close()
        try:
            os.unlink(path)
        except OSError:
            pass
    return code


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 3 or args[0] != 'host' or '--' not in args:
        print('usage: python -m cognitrix.computer.sandbox.pages host [--socket PATH] -- BROWSER [ARGS...]',
              file=sys.stderr)
        return 2
    split = args.index('--')
    options, command = args[1:split], args[split + 1:]
    path = options[options.index('--socket') + 1] if '--socket' in options[:-1] else None
    if not command:
        return 2
    logging.basicConfig(level=logging.INFO)
    return host(command, path)


if __name__ == '__main__':
    sys.exit(main())
