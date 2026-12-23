"""Computers a chat works on (cognitrix/computer/paired): one of the person's
own devices that lends itself (cognitrix/devices/computer.py, ``dev:<id>``).

The device-group side (the offer, calls over the sync connection) is tested in
test_device_computer.py. Here a lent device is stood in for in-process: its
calls run through the same ``connector.run_call`` a lending device uses, so
these tests cover the hub, the turn routing, the limits the lending device
enforces, undo, apps and the web routes.

PCs paired the old way (``cognitrix connect``) are gone: their tokens are
refused and their rows ignored.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

from cognitrix.computer import paired
from cognitrix.computer.paired import store
from cognitrix.computer.paired.hub import Connection, DeviceUnavailable, hub
from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context

DEVICE_ID = 'dev:pc1'


@pytest.fixture
async def db(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    db_file = str(tmp_path / 'paired.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()
    monkeypatch.setenv('COGNITRIX_PAIRED_CONFIG', str(tmp_path / 'pc' / 'paired.json'))
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    _own_device(monkeypatch)
    yield
    set_execution_context(ToolExecutionContext())
    conn = hub.get(DEVICE_ID)
    if conn is not None:
        hub.unregister(conn)


def _own_device(monkeypatch) -> None:
    """u1's device group lends DEVICE_ID while it is connected (devices/computer.py, stood in for)."""
    from cognitrix.devices import computer

    def mine(user_id, device_id=DEVICE_ID):
        conn = hub.get(DEVICE_ID)
        if str(user_id) != 'u1' or str(device_id) != DEVICE_ID or conn is None:
            return None
        return computer._record(conn, {})  # noqa: SLF001

    async def lookup(user_id, device_id):
        return mine(user_id, device_id)

    monkeypatch.setattr(computer, 'records', lambda user_id: [r for r in [mine(user_id)] if r is not None])
    monkeypatch.setattr(computer, 'record', mine)
    monkeypatch.setattr(computer, 'lookup', lookup)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


@pytest.fixture
async def server(db):
    """A real HTTP + WebSocket server with the devices API, signed in as u1."""
    import uvicorn
    from fastapi import FastAPI

    from cognitrix.api.routes.computer_devices import devices_api
    from cognitrix.common.security import AuthContext, jwt_only

    app = FastAPI()
    app.include_router(devices_api, prefix='/api/v1')
    user = SimpleNamespace(id='u1', name='Kofi Boateng', email='kofi@example.com')
    app.dependency_overrides[jwt_only] = lambda: AuthContext(user=user)
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning', lifespan='off'))
    task = asyncio.create_task(srv.serve())
    for _ in range(100):
        if srv.started:
            break
        await asyncio.sleep(0.05)
    yield SimpleNamespace(url=f'http://127.0.0.1:{port}', app=app)
    srv.should_exit = True
    await task


async def _wait(predicate, seconds: float = 10.0):
    for _ in range(int(seconds / 0.05)):
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return False


class _LentDevice:
    """A device lending itself, in-process: calls run through connector.run_call
    with this device's own offer (``cfg``), as on the real lending device."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.conn: Connection | None = None
        self._tasks: set = set()

    async def send_text(self, text: str) -> None:
        message = json.loads(text)
        if message.get('type') == 'call':
            task = asyncio.get_running_loop().create_task(self._run(message))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _run(self, message: dict) -> None:
        from cognitrix.computer.paired.connector import run_call

        reply = await run_call({**self.cfg, 'device_id': DEVICE_ID}, message)
        if self.conn is not None:
            hub.answer(self.conn, reply)

    async def close(self, code: int = 1000) -> None:
        return None

    async def push_state(self) -> None:
        """The offer changed on the device: the hub hears it (devices/computer.connected)."""
        self.conn.folders = paired.clean_folders(self.cfg['folders'])
        self.conn.powers = list(self.cfg['powers'])
        self.conn.paused = bool(self.cfg.get('paused'))

    async def stop(self) -> None:
        if self.conn is not None and hub.get(DEVICE_ID) is self.conn:
            hub.unregister(self.conn)


async def _paired_pc(server, tmp_path, *, powers=('files', 'commands'), name='Kofi desktop'):
    shared = tmp_path / 'project'
    shared.mkdir(exist_ok=True)
    (shared / 'notes.txt').write_text('first line\n', encoding='utf-8')
    folders = [{'path': str(shared.resolve()), 'writable': True}]
    lent = _LentDevice({'folders': folders, 'powers': list(powers), 'paused': False})
    conn = Connection(device_id=DEVICE_ID, user_id='u1', name=name, socket=lent,
                      loop=asyncio.get_running_loop(), platform='Linux', folders=folders, powers=list(powers))
    lent.conn = conn
    hub.serving = True
    hub.register(conn)
    return {'device_id': DEVICE_ID}, lent, shared


def test_codes_are_short_unambiguous_and_normalized():
    code = paired.new_code()
    assert len(code) == 9 and code[4] == '-'
    assert not set(code.replace('-', '')) & set('01OIL')
    assert paired.normalize_code(code.lower().replace('-', ' ')) == code
    assert paired.normalize_code('abc') == ''


def test_powers_and_folders_are_cleaned():
    assert paired.clean_powers(['commands', 'root', 'files']) == ['files', 'commands']
    assert paired.clean_folders(['/a', {'path': '/b', 'writable': False}, 5, {'path': ''}]) == [
        {'path': '/a', 'writable': True}, {'path': '/b', 'writable': False}]
    assert paired.tool_power('Bash') == 'commands' and paired.tool_power('Read') == 'files'
    assert paired.tool_power('Web Fetch') is None


async def test_idle_browsers_must_link_again(db):
    from cognitrix.models.paired_device import PairedDevice

    device, token = await store.link_browser('u1', 'sid-1', name='Chrome', platform='', version='', powers=['page'])
    assert (await store.device_for_token(token)).id == device.id
    await PairedDevice.update_one({'id': device.id}, {'last_seen_at': '2020-01-01 00:00:00'})
    assert await store.device_for_token(token) is None


async def test_a_pc_paired_the_old_way_is_refused_and_forgotten(server):
    """``cognitrix connect`` is gone: an old PC row is never listed or used, and its token is refused."""
    import httpx
    import websockets

    from cognitrix import signins
    from cognitrix.models.paired_device import PairedDevice
    from cognitrix.models.sign_in import SignIn

    user = SimpleNamespace(id='u1', email='kofi@example.com')
    sid = await signins.start(user, method='code', name='Old PC', kind='desktop')
    device, token = await store._make_device('u1', name='Old PC', platform='Linux', folders=['/tmp'],  # noqa: SLF001
                                             powers=['files'], version='', sign_in_sid=sid)
    assert await store.devices_of('u1') == []
    assert await store.device_of('u1', device.id) is None
    async with httpx.AsyncClient(base_url=server.url) as http:
        assert (await http.get('/api/v1/computer/devices')).json()['devices'] == []
    url = server.url.replace('http', 'ws') + '/api/v1/computer/devices/connect'
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({'type': 'hello', 'token': token}))
        reply = json.loads(await ws.recv())
    assert reply['type'] == 'error' and reply['code'] == 'revoked'
    assert await PairedDevice.find({'id': device.id}) in ([], None)
    # The sign-in that PC was linked with ends with it.
    assert (await SignIn.find_one({'sid': sid})).ended_at


async def test_old_pcs_are_removed_when_the_server_starts(db):
    """Nothing can use a PC paired the old way, so its record, token and sign-in don't linger.
    Linked browsers stay."""
    from cognitrix import signins
    from cognitrix.models.paired_device import PairedDevice
    from cognitrix.models.sign_in import SignIn

    user = SimpleNamespace(id='u1', email='kofi@example.com')
    sid = await signins.start(user, method='code', name='Old PC', kind='cli')
    old, old_token = await store._make_device('u1', name='Old PC', platform='Linux', folders=['/tmp'],  # noqa: SLF001
                                              powers=['files'], version='', sign_in_sid=sid)
    browser, token = await store.link_browser('u1', 'sid-b', name='Chrome', platform='', version='', powers=['page'])
    assert await store.forget_old_pcs() == 1
    assert await PairedDevice.find({'id': old.id}) in ([], None)
    assert await store.device_for_token(old_token) is None
    assert (await SignIn.find_one({'sid': sid})).ended_at
    assert (await store.device_for_token(token)).id == browser.id
    assert await store.forget_old_pcs() == 0


def test_the_old_link_on_this_pc_is_removed(tmp_path, monkeypatch):
    """What `cognitrix connect` left on a PC: the file with the server and token goes, and the
    token in the keychain when it was kept there. The log and undo copies beside it stay."""
    import subprocess
    import sys

    from cognitrix.computer.paired import connector

    path = tmp_path / 'paired.json'
    monkeypatch.setenv('COGNITRIX_PAIRED_CONFIG', str(path))
    assert connector.forget_old_link() is False  # never linked: nothing to do
    log = tmp_path / 'paired-log.jsonl'
    log.write_text('{}\n')
    path.write_text(json.dumps({'server': 'https://cognitrix.example', 'token': 'secret', 'folders': []}))
    ran = []
    monkeypatch.setattr(subprocess, 'run', lambda cmd, **kw: ran.append(cmd))
    assert connector.forget_old_link() is True
    assert not path.exists() and log.exists() and ran == []  # the token was in the file, not a keychain

    path.write_text(json.dumps({'server': 'https://cognitrix.example', 'token_store': 'keychain'}))
    monkeypatch.setattr(sys, 'platform', 'linux')
    assert connector.forget_old_link() is True
    assert not path.exists()
    assert ran == [['secret-tool', 'clear', 'service', 'Cognitrix paired PC', 'account', 'device-token']]

    # A keychain that can't be asked doesn't keep the file.
    path.write_text(json.dumps({'token_store': 'keychain'}))

    def refuse(cmd, **kw):
        raise FileNotFoundError(cmd[0])
    monkeypatch.setattr(subprocess, 'run', refuse)
    assert connector.forget_old_link() is True and not path.exists()


def test_protected_folders_cant_be_shared(tmp_path):
    from cognitrix.computer.paired.connector import LinkError, check_folders

    with pytest.raises(LinkError):
        check_folders([str(Path.home() / '.ssh')] if (Path.home() / '.ssh').exists() else ['/etc'])
    with pytest.raises(LinkError):
        check_folders([str(tmp_path / 'missing')])
    assert check_folders([str(tmp_path)])[0]['path'] == str(tmp_path.resolve())


async def test_pair_connect_and_run_tools_on_the_pc(server, tmp_path):
    view, connector, shared = await _paired_pc(server, tmp_path)
    try:
        device_id = view['device_id']
        assert hub.online(device_id)
        conn = hub.get(device_id)
        assert conn.powers == ['files', 'commands'] and conn.folders[0]['path'] == str(shared.resolve())

        out = await hub.call(device_id, 'Write', {'file_path': 'hello.txt', 'content': 'hi from the web'},
                             power='files')
        assert 'hello.txt' in out
        assert (shared / 'hello.txt').read_text(encoding='utf-8') == 'hi from the web'

        out = await hub.call(device_id, 'Read', {'file_path': str(shared / 'notes.txt')}, power='files')
        assert 'first line' in out

        # Outside the shared folder: refused on the PC.
        outside = tmp_path / 'secret.txt'
        outside.write_text('nope', encoding='utf-8')
        out = await hub.call(device_id, 'Read', {'file_path': str(outside)}, power='files')
        assert 'outside the working folders' in out and 'nope' not in out
        out = await hub.call(device_id, 'Read', {'file_path': '../secret.txt'}, power='files')
        assert 'nope' not in out

        out = await hub.call(device_id, 'Bash', {'command': 'echo paired-ok', 'approved': True}, power='commands')
        assert 'paired-ok' in out

        # The web lists it online, with what the device lends.
        import httpx
        async with httpx.AsyncClient(base_url=server.url) as http:
            listed = (await http.get('/api/v1/computer/devices')).json()['devices']
        assert listed[0]['online'] is True and listed[0]['name'] == 'Kofi desktop' and listed[0]['group'] is True
    finally:
        await connector.stop()


async def test_the_pc_enforces_pause_and_powers(server, tmp_path):
    from cognitrix.computer.paired.connector import run_call

    view, connector, shared = await _paired_pc(server, tmp_path, powers=('files',))
    try:
        device_id = view['device_id']
        with pytest.raises(DeviceUnavailable) as no_commands:
            await hub.call(device_id, 'Bash', {'command': 'echo hi', 'approved': True}, power='commands')
        assert str(no_commands.value) == 'no_commands'
        # Even if the caller asked anyway, the lending device refuses.
        reply = await run_call(connector.cfg, {'id': 'x', 'tool': 'Bash', 'args': {'command': 'echo hi'}})
        assert reply['ok'] is False and reply['error'] == 'no_commands'
        reply = await run_call(connector.cfg, {'id': 'y', 'tool': 'Web Fetch', 'args': {}})
        assert reply['error'] == 'not_allowed'

        connector.cfg['paused'] = True
        await connector.push_state()
        assert await _wait(lambda: hub.get(device_id).paused)
        with pytest.raises(DeviceUnavailable):
            await hub.call(device_id, 'Read', {'file_path': 'notes.txt'}, power='files')
    finally:
        await connector.stop()


async def test_a_chat_turn_on_the_pc_sends_file_tools_there(server, tmp_path):
    from cognitrix.computer.paired.turn import chat_device, device_prompt, run_remote
    from cognitrix.tools.base import ToolManager

    view, connector, shared = await _paired_pc(server, tmp_path)
    try:
        session = SimpleNamespace(computer=view['device_id'])
        device = await chat_device(session, 'u1')
        assert device and device['online']
        assert await chat_device(session, 'someone-else') is None
        prompt = device_prompt(device)
        assert 'Kofi desktop' in prompt and str(shared.resolve()) in prompt and 'asks the person' in prompt

        read = ToolManager.get_by_name('Read')
        fetch = ToolManager.get_by_name('Web Fetch') or SimpleNamespace(name='Web Fetch')
        token = set_execution_context(ToolExecutionContext(user_id='u1', device=view['device_id']))
        try:
            assert 'first line' in await run_remote(read, {'file_path': 'notes.txt'})
            assert await run_remote(fetch, {'url': 'https://example.com'}) is None  # runs on the server
        finally:
            reset_execution_context(token)
        # Not a PC turn: nothing is sent.
        assert await run_remote(read, {'file_path': 'notes.txt'}) is None
    finally:
        await connector.stop()

    # Offline: a clear error, no silent move to another computer.
    assert await _wait(lambda: not hub.online(view['device_id']))
    token = set_execution_context(ToolExecutionContext(user_id='u1', device=view['device_id']))
    try:
        out = await run_remote(ToolManager.get_by_name('Read'), {'file_path': 'notes.txt'})
    finally:
        reset_execution_context(token)
    assert 'offline' in out and "Don't switch" in out


def test_every_command_on_a_pc_needs_a_person():
    from cognitrix.safety.permissions import needs_person
    from cognitrix.tools.base import ToolManager

    bash = ToolManager.get_by_name('Bash')
    token = set_execution_context(ToolExecutionContext(user_id='u1', device='d1'))
    try:
        assert needs_person((bash, bash), {'command': 'ls'}) is True
    finally:
        reset_execution_context(token)


def test_folder_block_names_the_pc_not_the_servers_folders():
    from cognitrix.sessions.base import _with_folder_block

    device = {'id': 'd1', 'name': 'Kofi desktop', 'platform': 'Windows 11', 'online': False,
              'folders': [{'path': 'C:\\code\\app', 'writable': True}], 'powers': ['files']}
    prompt = _with_folder_block([{'role': 'system', 'content': 'base'}], (), {'device': device})
    text = prompt[0]['content']
    assert 'Kofi desktop' in text and 'C:\\code\\app' in text and 'Windows' in text
    assert 'offline' in text and 'Bash will be refused' in text


def test_the_wire_format_is_plain_json():
    from cognitrix.computer.paired.turn import _jsonable

    assert _jsonable({'command': 'ls', 'approved': True, 'parent': object(), 'interface': 'web'}) == {
        'command': 'ls', 'approved': True}
    json.dumps(_jsonable({'a': [1, 2], 'b': object()}))


async def test_commands_never_start_in_a_read_only_folder(server, tmp_path):
    from cognitrix.computer.paired.connector import run_call

    view, connector, shared = await _paired_pc(server, tmp_path)
    try:
        connector.cfg['folders'] = [{'path': str(shared), 'writable': False}]
        reply = await run_call(connector.cfg, {'id': 'a', 'tool': 'Bash',
                                               'args': {'command': 'echo hi > made.txt', 'approved': True}})
        assert reply['ok'] is False and reply['error'] == 'read_only'
        assert not (shared / 'made.txt').exists()
        # Reading still works there.
        reply = await run_call(connector.cfg, {'id': 'b', 'tool': 'Read', 'args': {'file_path': 'notes.txt'}})
        assert reply['ok'] and 'first line' in reply['text']
    finally:
        await connector.stop()


async def test_a_helper_agent_works_on_the_pc_unless_its_caller_only_looks(server, tmp_path):
    from cognitrix.computer.paired.turn import device_view, run_remote, tools_for
    from cognitrix.tools.base import ToolManager
    from cognitrix.tools.utils import delegated_execution_context

    view, connector, shared = await _paired_pc(server, tmp_path)
    try:
        parent = ToolExecutionContext(user_id='u1', device=view['device_id'])
        working = delegated_execution_context(parent)
        assert working.device == view['device_id'] and not working.device_read_only
        # A caller that may only look (here: a call made with an API key) hands on no more.
        child = delegated_execution_context(dataclasses.replace(parent, api_key_id='k1'))
        assert child.device == view['device_id'] and child.device_read_only
        token = set_execution_context(child)
        try:
            assert 'first line' in await run_remote(ToolManager.get_by_name('Read'), {'file_path': 'notes.txt'})
            out = await run_remote(ToolManager.get_by_name('Write'), {'file_path': 'x.txt', 'content': 'no'})
            assert out.startswith('Error') and not (shared / 'x.txt').exists()
            out = await run_remote(ToolManager.get_by_name('Bash'), {'command': 'echo hi', 'approved': True})
            assert out.startswith('Error')
        finally:
            reset_execution_context(token)
        device = await device_view('u1', view['device_id'], read_only=True)
        assert set(tools_for(device)) == {'read', 'glob', 'grep'}
    finally:
        await connector.stop()


async def test_apps_on_the_pc_use_its_own_screen_and_send_screenshots_back(server, tmp_path, monkeypatch):
    import httpx

    from cognitrix.computer.paired import connector as pc
    from cognitrix.tools import base as tools_base
    from cognitrix.tools.misc import end_image_collection, queue_image, start_image_collection

    seen = {}

    class FakeWindowTool:
        name = 'Look At Window'

        async def run(self, **kw):
            seen.update(kw)
            queue_image('data:image/png;base64,AAAA')
            return 'window 7: Notepad'

    real = tools_base.ToolManager.get_by_name
    monkeypatch.setattr(tools_base.ToolManager, 'get_by_name',
                        classmethod(lambda cls, n: FakeWindowTool() if n == 'Look At Window' else real(n)))
    monkeypatch.setattr(pc, '_screen_image', lambda max_width=1280: 'data:image/jpeg;base64,SCREEN')

    view, connector, shared = await _paired_pc(server, tmp_path, powers=('files',))
    try:
        device_id = view['device_id']
        async with httpx.AsyncClient(base_url=server.url) as http:
            refused = await http.get(f'/api/v1/computer/devices/{device_id}/screen')
            assert refused.status_code == 409 and "doesn't allow apps" in refused.json()['detail']

        connector.cfg['powers'] = ['files', 'apps']
        await connector.push_state()
        assert await _wait(lambda: 'apps' in hub.get(device_id).powers)

        token, images = start_image_collection()
        try:
            text = await hub.call(device_id, 'Look At Window', {'window_id': 7, 'computer': 'agent'}, power='apps')
        finally:
            end_image_collection(token)
        assert text == 'window 7: Notepad'
        assert seen['computer'] == 'person'  # always the PC's own screen
        assert images == ['data:image/png;base64,AAAA']

        async with httpx.AsyncClient(base_url=server.url) as http:
            shot = (await http.get(f'/api/v1/computer/devices/{device_id}/screen')).json()
        assert shot['image'] == 'data:image/jpeg;base64,SCREEN'
    finally:
        await connector.stop()


def test_opening_an_app_on_a_pc_needs_a_person():
    from cognitrix.safety.permissions import needs_person
    from cognitrix.tools.base import ToolManager

    open_app = ToolManager.get_by_name('Open App')
    assert not needs_person((open_app,), {'target': 'notepad'})
    token = set_execution_context(ToolExecutionContext(user_id='u1', device='d1'))
    try:
        assert needs_person((open_app,), {'target': 'notepad'})
    finally:
        reset_execution_context(token)


async def test_the_task_worker_reaches_a_pc_through_the_web_process(server, tmp_path, monkeypatch):
    import httpx

    from cognitrix.computer.paired import relay
    from cognitrix.computer.paired.hub import status

    view, connector, shared = await _paired_pc(server, tmp_path)
    try:
        monkeypatch.setenv('COGNITRIX_INTERNAL_URL', server.url)
        # What a worker does: no connection here, so it relays.
        text, _images, _effect = await hub._relay_call(view['device_id'], 'Read', {'file_path': 'notes.txt'}, power='files',
                                        ctx={}, timeout=20)
        assert 'first line' in text
        assert (await relay.send('status', {'device_id': view['device_id']}))['online'] is True
        async with httpx.AsyncClient(base_url=server.url) as http:
            forged = await http.post(relay.PATH, json={'op': 'status', 'device_id': view['device_id']},
                                     headers={relay.HEADER: '1:abc'})
        assert forged.status_code == 403
        monkeypatch.setattr(hub, 'serving', False)
        assert (await status('not-connected-here'))['online'] is False  # asked the web process
    finally:
        await connector.stop()


async def test_a_task_waits_for_an_offline_pc_then_tells_the_person(db, monkeypatch):
    from cognitrix.computer.paired import turn
    from cognitrix.tasks import automation
    from cognitrix.tools.base import ToolManager

    told = []

    async def fake_notify(user_id, title, message, **kw):
        told.append((user_id, title, message, kw.get('task_id')))

    monkeypatch.setattr(automation, 'create_notification', fake_notify)
    monkeypatch.setenv('COGNITRIX_PAIRED_TASK_WAIT_S', '0.5')
    monkeypatch.setattr(hub, 'serving', True)
    turn._gave_up.clear()
    token = set_execution_context(ToolExecutionContext(user_id='u1', device='gone', task_id='t1'))
    try:
        out = await turn.run_remote(ToolManager.get_by_name('Read'), {'file_path': 'x'})
        assert 'offline' in out
        assert told and told[0][0] == 'u1' and told[0][3] == 't1'
        # Once it gave up, the task's next call doesn't wait again.
        await turn.run_remote(ToolManager.get_by_name('Read'), {'file_path': 'x'})
        assert len(told) == 1
    finally:
        reset_execution_context(token)


async def test_edits_on_the_pc_can_be_undone_from_the_chat(server, tmp_path, monkeypatch):
    import httpx

    from cognitrix.api.routes import sessions as sessions_routes

    view, connector, shared = await _paired_pc(server, tmp_path)
    device_id = view['device_id']
    chat = {'session_id': 's1'}
    try:
        await hub.call(device_id, 'Edit', {'file_path': 'notes.txt', 'old_string': 'first line',
                                           'new_string': 'agent was here'}, power='files', ctx=chat)
        await hub.call(device_id, 'Write', {'file_path': 'notes.txt', 'content': 'and again'}, power='files', ctx=chat)
        await hub.call(device_id, 'Write', {'file_path': 'new.txt', 'content': 'brand new'}, power='files', ctx=chat)
        # Another chat's edit is its own.
        await hub.call(device_id, 'Write', {'file_path': 'other.txt', 'content': 'x'}, power='files',
                       ctx={'session_id': 's2'})
        assert (shared / 'notes.txt').read_text(encoding='utf-8') == 'and again'

        async def owned(session_id, ctx):
            return None, SimpleNamespace(id=session_id, computer=device_id)
        monkeypatch.setattr(sessions_routes, '_load_authorized_session', owned)
        async with httpx.AsyncClient(base_url=server.url) as http:
            listed = (await http.get('/api/v1/computer/devices/chats/s1/changes')).json()
            kinds = {Path(c['path']).name: c['kind'] for c in listed['changes']}
            assert kinds == {'notes.txt': 'changed', 'new.txt': 'created'}
            assert listed['device']['name'] == 'Kofi desktop'

            # One file back: the version from before the chat touched it.
            out = (await http.post('/api/v1/computer/devices/chats/s1/undo',
                                   json={'paths': [str((shared / 'notes.txt').resolve())]})).json()
            assert out['restored'][0]['ok'] is True
            assert (shared / 'notes.txt').read_text(encoding='utf-8') == 'first line\n'

            # The rest: the new file goes away; s2's file stays.
            out = (await http.post('/api/v1/computer/devices/chats/s1/undo', json={})).json()
            assert [r['ok'] for r in out['restored']] == [True]
            assert not (shared / 'new.txt').exists() and (shared / 'other.txt').exists()
            assert (await http.get('/api/v1/computer/devices/chats/s1/changes')).json()['changes'] == []
    finally:
        await connector.stop()


async def test_a_task_step_waits_for_its_pc_before_the_step_clock_starts(db, monkeypatch):
    from cognitrix.computer.paired import turn

    monkeypatch.setenv('COGNITRIX_PAIRED_TASK_WAIT_S', '0.4')
    turn._gave_up.clear()
    why = await turn.wait_before_step('dev:gone', task_id='t9', user_id='u1')
    assert why and 'offline' in why

    online = {'online': False}

    async def status(device_id):
        return dict(online)
    monkeypatch.setattr('cognitrix.computer.paired.hub.status', status)
    turn._gave_up.clear()

    async def come_back():
        await asyncio.sleep(0.1)
        online['online'] = True
    asyncio.get_running_loop().create_task(come_back())
    monkeypatch.setenv('COGNITRIX_PAIRED_TASK_WAIT_S', '5')
    assert await turn.wait_before_step('dev:back', task_id='t10', user_id='u1') is None


async def test_a_task_whose_computer_is_not_linked_any_more_fails_at_once(db, monkeypatch):
    """A task saved with a browser that was unlinked since, or with a PC paired the old way: it
    can never come online, so the step fails with what to do instead of waiting half an hour."""
    from cognitrix.computer.paired import turn
    from cognitrix.tasks import automation

    told = []

    async def fake_notify(*a, **kw):
        told.append(a)

    monkeypatch.setattr(automation, 'create_notification', fake_notify)
    monkeypatch.setenv('COGNITRIX_PAIRED_TASK_WAIT_S', '60')
    turn._gave_up.clear()
    old, _ = await store._make_device('u1', name='Old PC', platform='Linux', folders=['/tmp'],  # noqa: SLF001
                                      powers=['files'], version='', sign_in_sid='')
    for gone in (old.id, 'unlinked-browser'):
        why = await asyncio.wait_for(turn.wait_before_step(gone, task_id='t11', user_id='u1'), 5)
        assert why == turn.GONE and "isn't linked" in why and 'pick another computer' in why
    assert told == []
    # A linked browser that is only offline is still waited for.
    browser, _ = await store.link_browser('u1', 'sid-w', name='Chrome', platform='', version='', powers=['act'])
    monkeypatch.setenv('COGNITRIX_PAIRED_TASK_WAIT_S', '0.3')
    monkeypatch.setattr('cognitrix.browser.companion_on', lambda: True)
    why = await turn.wait_before_step(browser.id, task_id='t12', user_id='u1')
    assert why and 'offline' in why and why != turn.GONE
    assert len(told) == 1


async def test_the_pc_folder_s_agents_md_is_read_on_the_pc(server, tmp_path):
    from cognitrix.common import agents_md
    from cognitrix.computer.paired.turn import chat_device, device_prompt

    agents_md._pc_cache.clear()
    view, connector, shared = await _paired_pc(server, tmp_path)
    try:
        (shared / 'AGENTS.md').write_text('PC rule: run make test.\n', encoding='utf-8')
        device = await chat_device(SimpleNamespace(computer=view['device_id']), 'u1')
        path, text = await agents_md.pc_instructions(device)
        assert path.endswith('AGENTS.md') and text == 'PC rule: run make test.'
        assert 'PC rule: run make test.' in device_prompt({**device, 'agents_md': (path, text)})
        # A PC without file access is never asked.
        assert await agents_md.pc_instructions({**device, 'powers': ['commands']}) == ('', '')
    finally:
        await connector.stop()


def test_app_and_browser_tool_allowlists_match_registered_tools():
    from cognitrix.tools.base import ToolManager

    browser_new = {
        'Move Mouse In Window', 'Drag In Window', 'Mouse Button In Window',
        'Key Hold In Window', 'Manage Window', 'Wait In Window',
    }
    desktop_only = {'Run Action Plan', 'Clipboard Read', 'Clipboard Write', 'List Monitors'}

    assert browser_new <= set(paired.BROWSER_TOOLS)
    assert browser_new <= set(paired.APP_TOOLS)
    assert desktop_only <= set(paired.APP_TOOLS)
    assert not (desktop_only & set(paired.BROWSER_TOOLS))
    assert 'Show Screenshot' not in paired.BROWSER_TOOLS
    assert paired.PC_TOOL_KEYS['show_screenshot'] == paired.APPS

    for name in paired.APP_TOOLS:
        assert paired.PC_TOOLS[name] == paired.APPS
        key = name.lower().replace(' ', '_')
        assert paired.PC_TOOL_KEYS[key] == paired.APPS
        assert ToolManager.get_by_name(key) is not None, f'{key} not registered in ToolManager'

    for key in paired.PC_TOOL_KEYS:
        assert ToolManager.get_by_name(key) is not None, f'{key} not registered in ToolManager'


async def test_app_call_forwards_pacing_and_returns_effect(monkeypatch):
    from cognitrix.computer.pacing import turn_action_pacing
    from cognitrix.computer.paired import connector as pc
    from cognitrix.tools import base as tools_base
    from cognitrix.tools.utils import ToolCallResult, ToolOutcome

    observed = {}

    class FakeTool:
        def __init__(self, name, result):
            self.name = name
            self._result = result

        async def run(self, **kw):
            observed['pacing'] = turn_action_pacing.get()
            observed['computer'] = kw.get('computer')
            return self._result

    real = tools_base.ToolManager.get_by_name
    cfg = {'folders': [], 'powers': ['apps'], 'paused': False}

    monkeypatch.setattr(
        tools_base.ToolManager, 'get_by_name',
        classmethod(lambda cls, n: FakeTool(n, 'clicked') if n == 'Click Element' else real(n)),
    )
    assert turn_action_pacing.get() is None
    reply = await pc.run_call(cfg, {
        'id': 'c1', 'tool': 'Click Element', 'args': {'window_id': 1, 'element': 2},
        'ctx': {'pacing': 'fast'},
    })
    assert reply['ok'] is True
    assert reply['effect'] == 'acted'
    assert observed == {'pacing': 'fast', 'computer': 'person'}
    assert turn_action_pacing.get() is None

    monkeypatch.setattr(
        tools_base.ToolManager, 'get_by_name',
        classmethod(lambda cls, n: FakeTool(n, 'window 1') if n == 'Look At Window' else real(n)),
    )
    reply_read = await pc.run_call(cfg, {
        'id': 'c2', 'tool': 'Look At Window', 'args': {'window_id': 1},
        'ctx': {'pacing': 'deliberate'},
    })
    assert reply_read['ok'] is True
    assert reply_read['effect'] == 'read'
    assert observed['pacing'] == 'deliberate'

    failing = ToolCallResult(content='', tool_name='Click Element',
                             outcome=ToolOutcome.failure('unsupported', 'nope'))
    monkeypatch.setattr(
        tools_base.ToolManager, 'get_by_name',
        classmethod(lambda cls, n: FakeTool(n, failing) if n == 'Click Element' else real(n)),
    )
    reply_fail = await pc.run_call(cfg, {
        'id': 'c3', 'tool': 'Click Element', 'args': {'window_id': 1, 'element': 2},
    })
    assert reply_fail['ok'] is True
    assert reply_fail['effect'] == 'refused'
    assert reply_fail['text'] == 'nope'


async def test_run_action_plan_runs_on_paired_pc_and_falls_back_gracefully(server, tmp_path, monkeypatch):
    from cognitrix.computer.paired import connector as pc
    from cognitrix.tools import base as tools_base
    from cognitrix.tools import computer as ctools

    seen = {}

    class FakePlanTool:
        name = 'Run Action Plan'

        async def run(self, **kw):
            seen.update(kw)
            return 'Plan completed (1/1 steps)'

    real = tools_base.ToolManager.get_by_name
    monkeypatch.setattr(
        tools_base.ToolManager, 'get_by_name',
        classmethod(lambda cls, n: FakePlanTool() if n == 'Run Action Plan' else real(n)),
    )

    view, lent, _shared = await _paired_pc(server, tmp_path, powers=('apps',))
    try:
        token = set_execution_context(ToolExecutionContext(user_id='u1', device=view['device_id']))
        try:
            res = await ctools.run_action_plan.run(window_id=7, steps=[{'action': 'sleep', 'ms': 5}], pacing='fast')
        finally:
            reset_execution_context(token)
        assert res.outcome.status == 'success'
        assert 'Plan completed' in res.content
        assert seen['computer'] == 'person'
        assert seen['window_id'] == 7
        assert seen['pacing'] == 'fast'

        # Older paired PC rejecting Run Action Plan returns a graceful unsupported outcome.
        async def old_pc_run_call(cfg, message):
            return {'type': 'result', 'id': message.get('id'), 'ok': False,
                    'error': 'not_allowed', 'message': "Run Action Plan doesn't run on a paired PC."}

        monkeypatch.setattr(pc, 'run_call', old_pc_run_call)
        token = set_execution_context(ToolExecutionContext(user_id='u1', device=view['device_id']))
        try:
            fallback = await ctools.run_action_plan.run(window_id=7, steps=[{'action': 'sleep', 'ms': 5}])
        finally:
            reset_execution_context(token)
        assert fallback.outcome.status != 'success'
        assert fallback.outcome.error.code == 'unsupported'
        assert 'individual window tools' in fallback.outcome.error.message
    finally:
        await lent.stop()


def test_upload_file_is_in_browser_and_app_allowlists():
    assert 'Upload File' in paired.BROWSER_TOOLS
    assert 'Upload File' in paired.APP_TOOLS
    assert paired.PC_TOOLS['Upload File'] == paired.APPS
    assert paired.PC_TOOL_KEYS['upload_file'] == paired.APPS


async def test_run_remote_forwards_pacing_reports_effect_queues_images_and_redacts_clipboard(monkeypatch):
    from types import SimpleNamespace
    from cognitrix import credentials
    from cognitrix.computer.pacing import turn_action_pacing
    from cognitrix.computer.paired import hub as hub_mod
    from cognitrix.computer.paired import turn as turn_mod
    from cognitrix.tasks import evidence
    from cognitrix.tools.misc import end_image_collection, start_image_collection

    calls = []
    reported = []

    async def fake_call_effect(device_id, tool, args, *, power, ctx=None, timeout=0):
        calls.append((device_id, tool, args, power, ctx))
        if tool == 'Clipboard Read':
            return 'token is super-secret-pw', [], 'read'
        return 'done', ['data:image/png;base64,AAAA'], 'acted'

    async def fake_redaction_map_for(owner):
        assert owner == 'u-real'
        return {'super-secret-pw': 'secret'}

    monkeypatch.setattr(hub_mod.hub, 'call_effect', fake_call_effect)
    monkeypatch.setattr(evidence, 'report', lambda eff: reported.append(eff))
    monkeypatch.setattr(credentials, 'redaction_map_for', fake_redaction_map_for)

    ctx_tok = set_execution_context(ToolExecutionContext(user_id='u-real', device='d1', session_id='s1'))
    pace_tok = turn_action_pacing.set('fast')
    img_tok, imgs = start_image_collection()
    try:
        out = await turn_mod.run_remote(SimpleNamespace(name='Click Element'), {'window_id': 1})
        assert out == 'done'
        assert imgs == ['data:image/png;base64,AAAA']
        assert reported == ['acted']
        assert calls[0][4]['pacing'] == 'fast'

        clip = await turn_mod.run_remote(SimpleNamespace(name='Clipboard Read'), {})
        assert 'super-secret-pw' not in clip
        assert '[saved sign-in hidden]' in clip
        assert reported == ['acted', 'read']
    finally:
        end_image_collection(img_tok)
        turn_action_pacing.reset(pace_tok)
        reset_execution_context(ctx_tok)


async def test_run_remote_run_action_plan_older_pc_not_allowed_fallback(monkeypatch):
    from types import SimpleNamespace
    from cognitrix.computer.paired import hub as hub_mod
    from cognitrix.computer.paired import turn as turn_mod

    async def fake_call_effect(device_id, tool, args, *, power, ctx=None, timeout=0):
        return 'Error: Run Action Plan is not available on this PC.', [], 'refused'

    monkeypatch.setattr(hub_mod.hub, 'call_effect', fake_call_effect)
    ctx_tok = set_execution_context(ToolExecutionContext(user_id='u1', device='d1'))
    try:
        out = await turn_mod.run_remote(SimpleNamespace(name='Run Action Plan'), {'window_id': 1, 'steps': []})
    finally:
        reset_execution_context(ctx_tok)
    assert out is not None
    assert "doesn't run on a paired PC" in out
    assert 'individual window tools' in out


async def test_hub_preserves_refused_effect_and_connector_logs_failed_ok(monkeypatch):
    from cognitrix.computer.paired import connector as pc
    from cognitrix.computer.paired.hub import Connection, Hub
    from cognitrix.tools import base as tools_base
    from cognitrix.tools.utils import ToolCallResult, ToolOutcome

    class FakeSocket:
        def __init__(self, hub_ref, conn_ref):
            self.hub_ref = hub_ref
            self.conn_ref = conn_ref

        async def send_text(self, text):
            msg = json.loads(text)
            self.hub_ref.answer(self.conn_ref, {'type': 'result', 'id': msg['id'], 'ok': True,
                                                'text': 'nope', 'effect': 'refused'})

    h = Hub()
    conn = Connection(device_id='d1', user_id='u1', name='PC', socket=None,
                      loop=asyncio.get_running_loop(), powers=['apps'])
    conn.socket = FakeSocket(h, conn)
    h.register(conn)
    text, imgs, eff = await h.call_effect('d1', 'Click Element', {}, power='apps')
    assert text == 'nope'
    assert imgs == []
    assert eff == 'refused'

    logged = []
    monkeypatch.setattr(pc, '_log', lambda entry: logged.append(entry))

    class FailTool:
        name = 'Click Element'
        async def run(self, **kw):
            return ToolCallResult(content='', tool_name='Click Element',
                                  outcome=ToolOutcome.failure('unsupported', 'nope'))

    real = tools_base.ToolManager.get_by_name
    monkeypatch.setattr(tools_base.ToolManager, 'get_by_name',
                        classmethod(lambda cls, n: FailTool() if n == 'Click Element' else real(n)))
    reply = await pc.run_call({'folders': [], 'powers': ['apps'], 'paused': False},
                              {'id': 'c1', 'tool': 'Click Element', 'args': {'window_id': 1}})
    assert reply['effect'] == 'refused'
    assert logged and logged[-1]['ok'] is False
