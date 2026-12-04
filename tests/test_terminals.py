"""Terminals in the chat's drawer (cognitrix/terminals, /api/v1/terminals)."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

posix_only = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX pseudo-terminal')


@pytest.fixture(autouse=True)
def _fresh_manager(monkeypatch):
    from cognitrix.terminals import manager as mod
    fresh = mod.Manager()
    monkeypatch.setattr(mod, 'manager', fresh)
    for name in ('cognitrix.terminals.places', 'cognitrix.terminals.pc', 'cognitrix.api.routes.terminals'):
        module = sys.modules.get(name) or __import__(name, fromlist=['manager'])
        monkeypatch.setattr(module, 'manager', fresh)
    yield fresh
    fresh.close_all()


class FakeBackend:
    def __init__(self):
        self.written: list[str] = []
        self.sizes: list[tuple[int, int]] = []
        self.closed = False

    def write(self, data):
        self.written.append(data)

    def resize(self, cols, rows):
        self.sizes.append((cols, rows))

    def close(self):
        self.closed = True


def _term(owner='u1', chat='c1', place='this_pc', **kw):
    from cognitrix.terminals.manager import Terminal
    return Terminal(id=kw.pop('id', f'term-{time.monotonic_ns()}'), owner=owner, chat=chat, place=place,
                    place_label='This PC', title='bash', cwd='/tmp', **kw)


# ---------------------------------------------------------------------------
# The manager
# ---------------------------------------------------------------------------

def test_scrollback_views_and_close(_fresh_manager):
    from cognitrix.terminals import SCROLLBACK_CHARS

    async def run():
        term = _fresh_manager.add(_term(backend=FakeBackend()))
        term.feed('hello ')
        view, seen = term.attach(asyncio.get_running_loop())
        assert seen == 'hello '
        term.feed('world')
        term.write('ls\r')
        term.resize(120, 30)
        term.resize(120, 30)  # the same size is sent once
        assert term.backend.written == ['ls\r'] and term.backend.sizes == [(120, 30)]
        term.ended(3)
        term.ended(4)  # only the first exit counts
        backend = term.backend
        term.close()
        items = [await asyncio.wait_for(view.queue.get(), 1) for _ in range(3)]
        assert items == [('data', 'world'), ('exit', 3), ('closed', None)]
        assert backend.closed and term.exit_code == 3 and not term.watched

        long = _term(id='long')
        long.feed('x' * (SCROLLBACK_CHARS * 3))
        assert len(long.scrollback()) == SCROLLBACK_CHARS

    asyncio.run(run())


def test_terminals_are_per_person_and_capped(_fresh_manager, monkeypatch):
    from cognitrix.terminals import manager as mod
    from cognitrix.terminals.manager import TerminalError

    a = _fresh_manager.add(_term(owner='u1', chat='c1'))
    _fresh_manager.add(_term(owner='u1', chat='c2'))
    _fresh_manager.add(_term(owner='u2', chat='c1'))
    assert [t.id for t in _fresh_manager.list('u1', 'c1')] == [a.id]
    assert len(_fresh_manager.list('u1')) == 2
    with pytest.raises(TerminalError) as err:
        _fresh_manager.get('u2', a.id)
    assert err.value.status == 404

    monkeypatch.setattr(mod, 'MAX_PER_PERSON', 2)
    with pytest.raises(TerminalError):
        _fresh_manager.check_room('u1')
    _fresh_manager.check_room('u2')

    # Nobody watching for a day: closed.
    a.last_seen -= mod.IDLE_CLOSE_S + 1
    _fresh_manager.reap()
    assert a.id not in {t.id for t in _fresh_manager.list('u1')}


def test_tickets_are_one_use_and_expire(_fresh_manager):
    token = _fresh_manager.issue('u1', 'terminal', 't1')
    ticket = _fresh_manager.redeem(token)
    assert (ticket.owner, ticket.kind, ticket.target) == ('u1', 'terminal', 't1')
    assert _fresh_manager.redeem(token) is None
    old = _fresh_manager.issue('u1', 'terminal', 't1')
    _fresh_manager._tickets[old].expires = time.monotonic() - 1
    assert _fresh_manager.redeem(old) is None
    assert _fresh_manager.redeem('') is None


# ---------------------------------------------------------------------------
# A pseudo-terminal on this machine
# ---------------------------------------------------------------------------

@posix_only
def test_local_pty_runs_a_shell(tmp_path):
    from cognitrix.terminals.pty import LocalPty, shell_env

    out: list[str] = []
    codes: list[int | None] = []
    pty = LocalPty(['/bin/sh'], cwd=str(tmp_path), env=shell_env(), cols=90, rows=20,
                   on_data=out.append, on_exit=codes.append)
    pty.write('stty size; pwd; exit 7\n')
    deadline = time.time() + 10
    while not codes and time.time() < deadline:
        time.sleep(0.05)
    text = ''.join(out)
    assert codes == [7]
    assert '20 90' in text and str(tmp_path) in text


def test_shell_env_hides_the_engines_settings(monkeypatch):
    from cognitrix.terminals.pty import shell_env
    monkeypatch.setenv('COGNITRIX_SECRET_THING', 'x')
    monkeypatch.setenv('PLAIN_VAR', 'y')
    env = shell_env()
    assert 'COGNITRIX_SECRET_THING' not in env and env['PLAIN_VAR'] == 'y'
    assert env['TERM'] == 'xterm-256color'


# ---------------------------------------------------------------------------
# Places
# ---------------------------------------------------------------------------

def _request(host='127.0.0.1', door=None):
    from cognitrix.tailscale import doors
    scope = {} if door is None else {doors.SCOPE_KEY: door}
    return SimpleNamespace(client=SimpleNamespace(host=host), headers={}, scope=scope)


def test_this_pc_only_in_the_desktop_app_from_this_pc(monkeypatch):
    from cognitrix.terminals import places

    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    assert places.this_pc_allowed(_request())[0] is False
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    assert places.this_pc_allowed(_request())[0] is True
    assert places.this_pc_allowed(_request('192.168.1.20'))[0] is False
    assert places.this_pc_allowed(_request(door='tailnet'))[0] is False
    assert places.this_pc_allowed(None)[0] is False


def test_places_list_sandbox_and_paired_pcs(monkeypatch, tmp_path):
    from cognitrix.computer.paired import COMMANDS, store
    from cognitrix.computer.sandbox import client
    from cognitrix.terminals import places

    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    monkeypatch.setattr(client, 'sandbox_mode', lambda: 'docker')
    devices = [SimpleNamespace(id='d1', name='Laptop'), SimpleNamespace(id='d2', name='Old PC'),
               SimpleNamespace(id='d3', name='Browser')]
    info = {
        'd1': {'online': True, 'paused': False, 'powers': [COMMANDS],
               'folders': [{'path': str(tmp_path), 'writable': True}, {'path': '/ro', 'writable': False}],
               'platform': 'linux'},
        'd2': {'online': True, 'paused': False, 'powers': [], 'folders': []},
    }

    async def devices_of(user_id):
        return devices

    monkeypatch.setattr(store, 'devices_of', devices_of)
    monkeypatch.setattr(store, 'is_browser', lambda d: d.id == 'd3')
    monkeypatch.setattr(store, 'view', lambda d: info[d.id])

    agent = SimpleNamespace(id='a1', name='Ada', folders=[])
    found = asyncio.run(places.places_for(SimpleNamespace(id='u1'), None, agent, _request()))
    by_id = {p['id']: p for p in found['places']}
    assert 'this_pc' not in by_id  # not the desktop app
    assert by_id['sandbox']['available'] and by_id['sandbox']['label'] == "Ada's sandbox"
    assert by_id['pc:d1']['available'] and [f['path'] for f in by_id['pc:d1']['folders']] == [str(tmp_path)]
    assert not by_id['pc:d2']['available'] and 'Commands are switched off' in by_id['pc:d2']['reason']
    assert 'pc:d3' not in by_id
    assert found['default'] == 'sandbox'


def test_folder_must_be_one_of_the_chats(tmp_path):
    from cognitrix.terminals.manager import TerminalError
    from cognitrix.terminals.places import _pick_folder

    inner = tmp_path / 'src'
    inner.mkdir()
    place = {'kind': 'this_pc', 'folders': [{'path': str(tmp_path), 'name': 'x'}]}
    assert _pick_folder(place, None) == str(tmp_path)
    assert _pick_folder(place, str(inner)) == str(inner)
    with pytest.raises(TerminalError):
        _pick_folder(place, '/etc')
    with pytest.raises(TerminalError):
        _pick_folder({'kind': 'sandbox', 'folders': [{'path': '/home/agent', 'name': 'Home'}]}, '/root')
    with pytest.raises(TerminalError):
        _pick_folder({'kind': 'pc', 'folders': []}, None)


def test_sandbox_shell_runs_as_the_computers_user():
    from cognitrix.terminals.places import sandbox_argv
    argv = sandbox_argv('docker', 'box', "/home/agent/work/it's")
    assert argv[:5] == ['docker', 'exec', '-it', '-u', 'agent']
    assert 'box' in argv and argv[-3:-1] == ['sh', '-c']
    assert "'/home/agent/work/it'\\''s'" in argv[-1] and 'umask 007' in argv[-1]
    # The shell keeps its stderr (errors and prompts show).
    assert 'then exec bash -l;' in argv[-1] and 'bash -l 2>' not in argv[-1]


# ---------------------------------------------------------------------------
# Paired PCs
# ---------------------------------------------------------------------------

def test_only_the_pc_a_terminal_is_on_speaks_for_it(_fresh_manager):
    from cognitrix.terminals import pc

    term = _fresh_manager.add(_term(place='pc:d1'))
    pc.on_message('d2', {'type': 'term_data', 'id': term.id, 'data': 'spoof'})
    pc.on_message('d1', {'type': 'term_data', 'id': term.id, 'data': 'real'})
    assert term.scrollback() == 'real'
    pc.on_message('d1', {'type': 'term_exit', 'id': term.id, 'code': 0})
    assert term.exited and term.exit_code == 0

    other = _fresh_manager.add(_term(place='pc:d1'))
    pc.pc_gone('d1')
    assert other.exited and 'went offline' in other.scrollback()


class FakeWs:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_json(self, message):
        self.sent.append(message)


def test_pc_refuses_shells_it_should_not_open(tmp_path):
    from cognitrix.computer.paired import COMMANDS
    from cognitrix.terminals.pc import PcShells

    async def ask(cfg):
        ws = FakeWs()
        shells = PcShells(ws, asyncio.get_running_loop())
        await shells.handle(cfg, {'type': 'term_open', 'id': 't1', 'cwd': str(tmp_path)})
        shells.close_all()
        return ws.sent[0]

    async def run():
        folders = [{'path': str(tmp_path), 'writable': True}]
        paused = await ask({'paused': True, 'powers': [COMMANDS], 'folders': folders})
        assert not paused['ok'] and 'paused' in paused['error']
        off = await ask({'powers': [], 'folders': folders})
        assert not off['ok'] and 'Commands are switched off' in off['error']
        readonly = await ask({'powers': [COMMANDS], 'folders': [{'path': str(tmp_path), 'writable': False}]})
        assert not readonly['ok'] and 'no read & write folder' in readonly['error']

    asyncio.run(run())


@posix_only
def test_pc_opens_a_shell_inside_a_shared_folder(tmp_path, monkeypatch):
    from cognitrix.computer.paired import COMMANDS
    from cognitrix.terminals import pc

    monkeypatch.setattr('cognitrix.terminals.pty.default_shell', lambda: (['/bin/sh'], 'sh'))
    monkeypatch.setattr(pc, '_log_open', lambda cwd: None)
    shared = tmp_path / 'shared'
    shared.mkdir()

    async def run():
        ws = FakeWs()
        shells = pc.PcShells(ws, asyncio.get_running_loop())
        cfg = {'powers': [COMMANDS], 'folders': [{'path': str(shared), 'writable': True}]}
        # Asking for a folder outside the shared ones starts in the shared one.
        await shells.handle(cfg, {'type': 'term_open', 'id': 't1', 'cwd': str(tmp_path), 'cols': 80, 'rows': 24})
        opened = ws.sent[0]
        assert opened['ok'] and opened['cwd'] == str(shared.resolve())
        await shells.handle(cfg, {'type': 'term_input', 'id': 't1', 'data': 'pwd; exit 2\n'})
        for _ in range(200):
            if any(m['type'] == 'term_exit' for m in ws.sent):
                break
            await asyncio.sleep(0.05)
        data = ''.join(m['data'] for m in ws.sent if m['type'] == 'term_data')
        assert str(shared.resolve()) in data
        assert ws.sent[-1] == {'type': 'term_exit', 'id': 't1', 'code': 2}

        # Commands switched off on the PC after a shell opened: the next key closes it.
        await shells.handle(cfg, {'type': 'term_open', 'id': 't2', 'cwd': str(shared), 'cols': 80, 'rows': 24})
        assert ws.sent[-1]['ok']
        await shells.handle({**cfg, 'powers': []}, {'type': 'term_input', 'id': 't2', 'data': 'echo nope\n'})
        assert 't2' not in shells.shells
        for _ in range(200):
            if ws.sent[-1].get('type') == 'term_exit':
                break
            await asyncio.sleep(0.05)
        notes = ''.join(m['data'] for m in ws.sent if m['type'] == 'term_data' and m['id'] == 't2')
        assert 'Commands are switched off' in notes and 'nope' not in notes.replace('echo nope', '')
        assert ws.sent[-1]['type'] == 'term_exit' and ws.sent[-1]['id'] == 't2'

        # The shell's folder stopped being shared: closed too.
        other = tmp_path / 'other'
        other.mkdir()
        await shells.handle(cfg, {'type': 'term_open', 'id': 't3', 'cwd': str(shared), 'cols': 80, 'rows': 24})
        moved = {**cfg, 'folders': [{'path': str(other), 'writable': True}]}
        await shells.handle(moved, {'type': 'term_resize', 'id': 't3', 'cols': 90, 'rows': 30})
        assert 't3' not in shells.shells
        shells.close_all()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Agents' background commands
# ---------------------------------------------------------------------------

@posix_only
def test_background_commands_show_up_in_their_chat(tmp_path):
    from cognitrix.common import shell as sh
    from cognitrix.terminals import jobs

    shell = sh.start_background(['/bin/sh', '-c', 'echo one; echo two'], owner='u-jobs', command='echo one',
                                cwd=tmp_path, session_id='chat-1', agent_id='a1')
    try:
        sh.wait_background(shell, 5)
        shell.reader.join(timeout=2)
        listed = jobs.local_jobs(SimpleNamespace(id='u-jobs'), 'chat-1', {'a1': 'Ada'})
        assert [j['key'] for j in listed] == [f'local:{shell.id}'] and listed[0]['agent'] == 'Ada'
        assert jobs.local_jobs(SimpleNamespace(id='u-jobs'), 'chat-2', {}) == []

        data, offset = sh.peek_background(shell, 0)
        assert b'one' in data and b'two' in data
        assert sh.peek_background(shell, offset)[0] == b''
        # Watching doesn't move what the agent reads next.
        assert 'one' in sh.read_background(shell)

        sent: list[tuple[str, object]] = []

        async def send(kind, value):
            sent.append((kind, value))

        asyncio.run(jobs.stream(SimpleNamespace(id='u-jobs'), None, f'local:{shell.id}', send, asyncio.Event()))
        assert sent[-1] == ('exit', 0) and 'two' in ''.join(v for k, v in sent if k == 'data')
    finally:
        sh.stop_background(shell)


def test_job_keys():
    from cognitrix.terminals import jobs
    from cognitrix.terminals.manager import TerminalError
    assert jobs.parse_key('local:shell_3') == ('local', '', 'shell_3')
    assert jobs.parse_key('sandbox:agent-a1:7') == ('sandbox', 'agent-a1', '7')
    for bad in ('', 'local:', 'sandbox:x', 'other:1', 'local:a:b'):
        with pytest.raises(TerminalError):
            jobs.parse_key(bad)


# ---------------------------------------------------------------------------
# Routes and the socket
# ---------------------------------------------------------------------------

def _client(monkeypatch, user_id='u1'):
    from cognitrix.api.routes import terminals as routes
    from cognitrix.common.security import AuthContext, jwt_only
    from cognitrix.computer.paired import store

    async def no_devices(user_id):
        return []

    monkeypatch.setattr(store, 'devices_of', no_devices)  # no paired PCs (and no database)

    app = FastAPI()
    app.include_router(routes.terminals_api)
    ctx = AuthContext(user=SimpleNamespace(id=user_id, name='Amos', email=''))
    app.dependency_overrides[jwt_only] = lambda: ctx
    return TestClient(app)


def test_a_web_server_offers_no_shell_on_itself(monkeypatch):
    from cognitrix.computer.sandbox import client as sandbox_client

    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    monkeypatch.setattr(sandbox_client, 'sandbox_mode', lambda: None)
    client = _client(monkeypatch)
    assert client.get('/terminals/places').json() == {'places': [], 'default': None}
    res = client.post('/terminals', json={'place': 'this_pc'})
    assert res.status_code == 404


@posix_only
def test_open_type_and_close_a_terminal(monkeypatch, tmp_path):
    from cognitrix.computer.sandbox import client as sandbox_client
    from cognitrix.terminals import places

    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    monkeypatch.setattr(places, 'at_this_pc', lambda request: True)
    monkeypatch.setattr(sandbox_client, 'sandbox_mode', lambda: None)
    monkeypatch.setattr('cognitrix.terminals.pty.default_shell', lambda: (['/bin/sh'], 'sh'))
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    client = _client(monkeypatch)

    found = client.get('/terminals/places').json()
    assert found['default'] == 'this_pc' and found['places'][0]['folders'][0]['path'] == str(tmp_path)
    opened = client.post('/terminals', json={'place': 'this_pc', 'cols': 80, 'rows': 24}).json()
    assert opened['running'] and opened['cwd'] == str(tmp_path) and opened['title'] == 'sh'
    assert [t['id'] for t in client.get('/terminals').json()['terminals']] == [opened['id']]
    # The same person over the tailnet or the network can't reach this PC's shell.
    monkeypatch.setattr(places, 'at_this_pc', lambda request: False)
    assert client.get('/terminals').json()['terminals'] == []
    assert client.post(f"/terminals/{opened['id']}/ticket").status_code == 403
    monkeypatch.setattr(places, 'at_this_pc', lambda request: True)
    early = client.post(f"/terminals/{opened['id']}/ticket").json()['path']
    monkeypatch.setattr(places, 'at_this_pc', lambda request: False)
    with client.websocket_connect('/' + early) as ws:  # a ticket carried elsewhere
        assert json.loads(ws.receive_text()) == {'t': 'closed'}
    monkeypatch.setattr(places, 'at_this_pc', lambda request: True)
    # Someone else's ticket request fails.
    assert _client(monkeypatch, 'u2').post(f"/terminals/{opened['id']}/ticket").status_code == 404

    path = client.post(f"/terminals/{opened['id']}/ticket").json()['path']
    with client.websocket_connect('/' + path) as ws:
        hello = json.loads(ws.receive_text())
        assert hello['t'] == 'hello' and hello['terminal']['id'] == opened['id']
        ws.send_text(json.dumps({'t': 'resize', 'c': 100, 'r': 30}))
        ws.send_text(json.dumps({'t': 'in', 'd': 'echo $((40+2))\n'}))
        seen = ''
        while '42' not in seen:
            frame = json.loads(ws.receive_text())
            assert frame['t'] == 'out'
            seen += frame['d']
        assert client.delete(f"/terminals/{opened['id']}").json() == {'closed': opened['id']}
        kinds = set()
        while 'closed' not in kinds:
            kinds.add(json.loads(ws.receive_text())['t'])
    assert client.get('/terminals').json()['terminals'] == []

    # A used ticket is refused.
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect), client.websocket_connect('/' + path) as ws:
        ws.receive_text()


@posix_only
def test_watch_an_agents_command_over_the_socket(monkeypatch, tmp_path):
    from cognitrix.api.routes import terminals as routes
    from cognitrix.common import shell as sh

    async def chat(ctx, session_id, agent_id=None):
        return SimpleNamespace(id=session_id), None

    monkeypatch.setattr(routes, '_chat', chat)
    shell = sh.start_background(['/bin/sh', '-c', 'echo building; sleep 0.3; echo built'], owner='u1',
                                command='npm run build', cwd=tmp_path, session_id='s1', agent_id='a1')
    try:
        client = _client(monkeypatch)
        listed = client.get('/terminals', params={'session_id': 's1'}).json()['jobs']
        assert [j['key'] for j in listed] == [f'local:{shell.id}']
        # 'jobs' must not be read as a terminal id by the /{id}/ticket route.
        res = client.post('/terminals/jobs/ticket', json={'session_id': 's1', 'key': f'local:{shell.id}'})
        assert res.status_code == 200, res.text
        with client.websocket_connect('/' + res.json()['path']) as ws:
            assert json.loads(ws.receive_text())['t'] == 'hello'
            seen, frame = '', {}
            while frame.get('t') != 'exit':
                frame = json.loads(ws.receive_text())
                seen += frame.get('d', '') if frame['t'] == 'out' else ''
        assert 'building' in seen and 'built' in seen and frame['code'] == 0
    finally:
        sh.stop_background(shell)


def test_a_paired_pcs_folder_is_never_looked_up_on_the_server():
    from cognitrix.terminals.manager import TerminalError
    from cognitrix.terminals.places import _pick_folder

    place = {'kind': 'pc', 'folders': [{'path': 'C:\\Users\\amos\\code', 'name': 'code'}]}
    assert _pick_folder(place, 'C:\\Users\\amos\\code\\app') == 'C:\\Users\\amos\\code\\app'
    with pytest.raises(TerminalError):
        _pick_folder(place, 'C:\\Users\\amos\\codex')
