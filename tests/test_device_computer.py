"""Using another device of the group as a computer (cognitrix/devices/computer.py)."""
from __future__ import annotations

import pytest
from test_device_sync import _pair, _until, template, two  # noqa: F401 - fixtures

from cognitrix.computer.paired.hub import DeviceUnavailable, hub
from cognitrix.devices import computer
from cognitrix.devices import service as service_module

pytestmark = pytest.mark.sqlite_only


@pytest.fixture
async def lent(two, tmp_path, monkeypatch):  # noqa: F811
    a, b, sa, sb = two
    monkeypatch.setattr(hub, 'serving', True)
    monkeypatch.setattr(service_module, '_service', sa)
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    shared = tmp_path / 'vps-work'
    shared.mkdir()
    (shared / 'notes.txt').write_text('hello from the vps\n')
    yield a, b, sa, sb, shared
    for peer in (sa.home.identity().id, sb.home.identity().id):
        computer.disconnected(peer)


async def test_a_device_lends_nothing_until_a_folder_is_shared(lent):
    a, b, sa, sb, shared = lent
    vps = computer.PREFIX + sb.home.identity().id
    computer.save_settings(powers=['files'], svc=sb)  # a power but no folder
    await computer.connected(sa, sb.home.identity().id)
    assert hub.get(vps) is None
    assert computer.offer(sb)['powers'] == []


async def test_files_on_a_lent_device_are_read_there_within_its_folders(lent, tmp_path):
    a, b, sa, sb, shared = lent
    vps = computer.PREFIX + sb.home.identity().id
    computer.save_settings(folders=[{'path': str(shared), 'writable': True}], powers=['files'], svc=sb)
    # The change reaches the laptop by itself.
    conn = await _until(lambda: hub.get(vps))
    assert conn.powers == ['files'] and conn.folders[0]['path'] == str(shared.resolve())
    assert conn.name == 'VPS'
    text = await hub.call(vps, 'Read', {'file_path': str(shared / 'notes.txt')}, power='files')
    assert 'hello from the vps' in text
    # Outside the shared folder: refused there.
    outside = tmp_path / 'secret.txt'
    outside.write_text('no')
    refused = await hub.call(vps, 'Read', {'file_path': str(outside)}, power='files')
    assert refused.startswith('Error') and 'outside the working folders' in refused
    # Commands aren't lent: never sent.
    with pytest.raises(DeviceUnavailable, match='no_commands'):
        await hub.call(vps, 'Bash', {'command': 'echo hi'}, power='commands')
    # It is one of the person's computers in the chip, and can't be unpaired like a PC.
    from cognitrix.computer.paired import store

    rows = computer.records(sa.engine.owner)
    assert [r.id for r in rows] == [vps]
    view = store.view(rows[0])
    assert view['online'] and view['group'] and view['powers'] == ['files']
    with pytest.raises(store.PairingError):
        await store.unpair_device(sa.engine.owner, vps)
    # Paused there: the laptop is told.
    computer.save_settings(paused=True, svc=sb)
    await _until(lambda: hub.get(vps) is not None and hub.get(vps).paused)
    with pytest.raises(DeviceUnavailable, match='paused'):
        await hub.call(vps, 'Read', {'file_path': str(shared / 'notes.txt')}, power='files')


async def test_a_device_that_goes_offline_or_stops_lending_is_no_computer_here(lent):
    a, b, sa, sb, shared = lent
    vps = computer.PREFIX + sb.home.identity().id
    computer.save_settings(folders=[{'path': str(shared)}], powers=['files'], svc=sb)
    await _until(lambda: hub.get(vps))
    computer.save_settings(powers=[], svc=sb)
    await _until(lambda: hub.get(vps) is None)
    computer.save_settings(powers=['files'], svc=sb)
    await _until(lambda: hub.get(vps))
    channel = sa.channels[sb.home.identity().id]
    await sa._close_channel(sb.home.identity().id, channel)  # noqa: SLF001
    assert hub.get(vps) is None
    # Known by name while away, so a chat set to it can say where it is.
    record = computer.record(sa.engine.owner, vps)
    assert record is not None and record.name == 'VPS'
    assert computer.record('someone-else', vps) is None


def test_a_shared_folder_must_exist_on_the_device(tmp_path, monkeypatch):
    from types import SimpleNamespace

    settings: dict = {}
    home = SimpleNamespace(settings=lambda: dict(settings), save_settings=settings.update,
                           identity=lambda: SimpleNamespace(id='me'))
    svc = SimpleNamespace(home=home, channels={})
    with pytest.raises(ValueError, match="isn't a folder"):
        computer.save_settings(folders=[{'path': str(tmp_path / 'missing')}], svc=svc)
    out = computer.save_settings(folders=[str(tmp_path)], powers=['files', 'terminal', 'commands'], svc=svc)
    assert out['powers'] == ['files', 'commands']  # no terminal, ever


async def test_cognitrix_pair_shows_a_code_and_joins_with_it(two, monkeypatch, capsys):  # noqa: F811
    import asyncio

    from cognitrix.devices import cli

    a, b, sa, sb = two
    showing = asyncio.create_task(cli._show_code(cli.Local(sa, 'user-a'), yes=True))  # noqa: SLF001
    await _until(lambda: sa.codes)
    code = next(iter(sa.codes))
    assert await cli._join(cli.Local(sb, 'user-b'), f'127.0.0.1:{sa.port}', code, False) == 0  # noqa: SLF001
    assert await showing == 0
    out = capsys.readouterr().out
    assert 'Check number' in out and 'joined your device group' in out and 'Joined your device group' in out
    cli._print_status(await sb.status('user-b'))  # noqa: SLF001
    assert 'Laptop' in capsys.readouterr().out
    # Already in a group now: told, not joined again.
    assert await cli._join(cli.Local(sb, 'user-b'), f'127.0.0.1:{sa.port}', 'ABCD2345', False) == 1  # noqa: SLF001


async def test_a_task_worker_finds_a_lent_device_through_the_web_process(lent, monkeypatch):
    """Device sync runs only in the web process: a worker asks it (relay)."""
    from cognitrix.computer.paired import relay, turn

    a, b, sa, sb, shared = lent
    vps = computer.PREFIX + sb.home.identity().id
    computer.save_settings(folders=[{'path': str(shared)}], powers=['files'], svc=sb)
    await _until(lambda: hub.get(vps))
    owner = sa.engine.owner
    asked = []

    async def web_process(op, payload, timeout=30.0):
        # What the web process answers (api/routes/computer_devices.py relay).
        asked.append(op)
        if op == 'group_device':
            row = computer.record(payload['user_id'], payload['device_id'])
            return {'device': computer.record_fields(row)}
        if op == 'status':
            from cognitrix.computer.paired.hub import status
            monkeypatch.setattr(hub, 'serving', True)
            try:
                return await status(payload['device_id'])
            finally:
                monkeypatch.setattr(hub, 'serving', False)
        return None

    # In the worker: no sync service, the hub isn't served here.
    real = service_module._service
    monkeypatch.setattr(hub, 'serving', False)

    async def worker_view(user):
        monkeypatch.setattr(service_module, '_service', None)
        try:
            return await turn.device_view(user, vps)
        finally:
            monkeypatch.setattr(service_module, '_service', real)

    async def via_web(op, payload, timeout=30.0):
        monkeypatch.setattr(service_module, '_service', real)
        try:
            return await web_process(op, payload, timeout)
        finally:
            monkeypatch.setattr(service_module, '_service', None)

    monkeypatch.setattr(relay, 'send', via_web)
    view = await worker_view(owner)
    assert view is not None and view['id'] == vps and view['online'] and view['powers'] == ['files']
    assert 'group_device' in asked
    # Someone else's: not found there either.
    assert await worker_view('someone-else') is None


# -- review of PR 276 ---------------------------------------------------------------


def _local(tmp_path, settings: dict | None = None):
    """A lending device with no group connections: settings only."""
    from types import SimpleNamespace

    store = {} if settings is None else settings
    home = SimpleNamespace(settings=lambda: dict(store), save_settings=lambda data: (store.clear(), store.update(data)),
                           identity=lambda: SimpleNamespace(id='me'))
    return SimpleNamespace(home=home, channels={}), store


def test_protected_places_are_never_lent(tmp_path, monkeypatch):
    """Keys, sign-ins and a whole drive can't be shared, like on a paired PC:
    shared as a folder, they would lose the per-file block inside them."""
    import os
    from pathlib import Path

    home = tmp_path / 'home'
    (home / '.ssh').mkdir(parents=True)
    (home / 'code').mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('USERPROFILE', str(home))
    svc, store = _local(tmp_path)
    root = Path(os.path.abspath(os.sep))
    for bad in (home / '.ssh', root):
        with pytest.raises(ValueError, match='protected place'):
            computer.save_settings(folders=[{'path': str(bad)}], svc=svc)
    assert 'computer' not in store  # nothing was saved
    with pytest.raises(ValueError, match="isn't a full path"):
        computer.save_settings(folders=[{'path': 'code'}], svc=svc)
    # The same folder twice is shared once.
    out = computer.save_settings(folders=[str(home / 'code'), {'path': str(home / 'code') + os.sep, 'writable': False}],
                                 powers=['files'], svc=svc)
    assert out['folders'] == [{'path': str((home / 'code').resolve()), 'writable': True}]
    # One written into the file by hand is not lent either.
    store['computer']['folders'].append({'path': str(home / '.ssh'), 'writable': True})
    assert [f['path'] for f in computer.settings(svc)['folders']] == [str((home / 'code').resolve())]
    store['computer']['folders'] = [{'path': str(home / '.ssh'), 'writable': True}]
    assert computer.offer(svc)['folders'] == [] and computer.offer(svc)['powers'] == []


def test_removing_the_last_folder_switches_everything_off(tmp_path):
    svc, store = _local(tmp_path)
    computer.save_settings(folders=[str(tmp_path)], powers=['files', 'commands'], svc=svc)
    assert computer.save_settings(folders=[], svc=svc)['powers'] == []
    # Sharing a folder again doesn't bring commands back by itself.
    assert computer.save_settings(folders=[str(tmp_path)], svc=svc)['powers'] == []


async def test_lending_stops_when_its_person_may_no_longer_lend(lent, monkeypatch):
    """The admin check is made when something is lent, not only when the switches are saved."""
    a, b, sa, sb, shared = lent
    vps = computer.PREFIX + sb.home.identity().id
    computer.save_settings(folders=[{'path': str(shared)}], powers=['files'], svc=sb)
    await _until(lambda: hub.get(vps))
    allowed = {'ok': True}

    async def may_lend(svc):
        return allowed['ok']

    monkeypatch.setattr(computer, 'may_lend', may_lend)
    assert 'hello' in await hub.call(vps, 'Read', {'file_path': str(shared / 'notes.txt')}, power='files')
    allowed['ok'] = False  # demoted or disabled on the VPS since
    with pytest.raises(DeviceUnavailable, match='no_files'):
        await hub.call(vps, 'Read', {'file_path': str(shared / 'notes.txt')}, power='files')
    assert (await sa.call(sb.home.identity().id, 'computer_offer', {}))['powers'] == []
    # Asked again from the laptop: it is no computer there any more.
    await computer.connected(sa, sb.home.identity().id)
    assert hub.get(vps) is None


async def test_may_lend_asks_the_accounts_of_a_real_install(monkeypatch):
    from types import SimpleNamespace

    from cognitrix.devices import provider_keys

    asked = []

    async def may_share(owner):
        asked.append(owner)
        return owner == 'admin'

    monkeypatch.setattr(provider_keys, 'may_share', may_share)
    monkeypatch.setattr(computer, '_may_lend_seen', {})
    app = SimpleNamespace(engine=SimpleNamespace(owner='admin'), _db_path=None)
    assert await computer.may_lend(app) and await computer.may_lend(app)
    assert asked == ['admin']  # a run of calls reads the accounts once
    assert not await computer.may_lend(SimpleNamespace(engine=SimpleNamespace(owner='member'), _db_path=None))
    assert not await computer.may_lend(SimpleNamespace(engine=None, _db_path=None))
    assert not await computer.may_lend(None)


async def test_an_offer_that_got_no_answer_is_asked_for_again(lent, monkeypatch):
    """Right after reconnecting, a device busy sending a long sync answers late."""
    a, b, sa, sb, shared = lent
    peer = sb.home.identity().id
    vps = computer.PREFIX + peer
    monkeypatch.setattr(computer, 'RETRY_AFTER_S', (0.05, 0.05, 0.05))
    real = sa.call
    slow = {'left': 2, 'asked': 0}

    async def call(device_id, op, args=None, **kw):
        if op == 'computer_offer':
            slow['asked'] += 1
            if slow['left'] > 0:
                slow['left'] -= 1
                raise computer.CallError('timeout', 'did not answer in time')
        return await real(device_id, op, args, **kw)

    monkeypatch.setattr(sa, 'call', call)
    computer.save_settings(folders=[{'path': str(shared)}], powers=['files'], svc=sb)
    conn = await _until(lambda: hub.get(vps))
    assert slow['asked'] >= 3
    # Later asks that get no answer at all keep what is known.
    slow['left'] = 99
    await computer.connected(sa, peer)
    assert hub.get(vps) is conn and conn.powers == ['files']


async def test_stopping_a_call_stops_it_on_the_lent_device(lent, monkeypatch):
    import asyncio

    from cognitrix.computer.paired import connector

    a, b, sa, sb, shared = lent
    vps = computer.PREFIX + sb.home.identity().id
    computer.save_settings(folders=[{'path': str(shared)}], powers=['files'], svc=sb)
    await _until(lambda: hub.get(vps))
    seen = {'started': False, 'cancelled': False}

    async def long_call(cfg, message):
        seen['started'] = True
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            seen['cancelled'] = True
            raise
        return {'type': 'result', 'id': message.get('id'), 'ok': True, 'text': 'done'}

    monkeypatch.setattr(connector, 'run_call', long_call)
    # The tool's own deadline passes on the laptop.
    task = asyncio.create_task(hub.call(vps, 'Read', {'file_path': str(shared / 'notes.txt')}, power='files',
                                        timeout=30))
    await _until(lambda: seen['started'])
    task.cancel()  # the person pressed Stop
    with pytest.raises(asyncio.CancelledError):
        await task
    await _until(lambda: seen['cancelled'], seconds=5)
    # The connection between the devices is still the one they had.
    assert hub.get(vps) is not None and sb.home.identity().id in sa.channels


async def test_a_call_that_breaks_here_is_answered_at_once(lent, monkeypatch):
    a, b, sa, sb, shared = lent
    vps = computer.PREFIX + sb.home.identity().id
    computer.save_settings(folders=[{'path': str(shared)}], powers=['files'], svc=sb)
    await _until(lambda: hub.get(vps))
    real = sa.call

    async def call(device_id, op, args=None, **kw):
        if op == 'computer_call':
            raise RuntimeError('broke before it left')
        return await real(device_id, op, args, **kw)

    monkeypatch.setattr(sa, 'call', call)
    text = await hub.call(vps, 'Read', {'file_path': str(shared / 'notes.txt')}, power='files', timeout=5)
    assert text.startswith('Error') and 'broke before it left' in text


async def test_this_device_is_not_its_own_computer(lent):
    a, b, sa, sb, shared = lent
    me = computer.PREFIX + sa.home.identity().id
    assert computer.record(sa.engine.owner, me) is None
    assert computer.record(sa.engine.owner, computer.PREFIX) is None


async def test_read_only_folders_and_commands_on_a_lent_device(lent, tmp_path):
    a, b, sa, sb, shared = lent
    vps = computer.PREFIX + sb.home.identity().id
    looked = tmp_path / 'look-only'
    looked.mkdir()
    computer.save_settings(folders=[{'path': str(looked), 'writable': False}], powers=['files', 'commands'], svc=sb)
    await _until(lambda: hub.get(vps))
    refused = await hub.call(vps, 'Write', {'file_path': str(looked / 'new.txt'), 'content': 'x'}, power='files')
    assert refused.startswith('Error') and not (looked / 'new.txt').exists()
    # A command could change files, so a device that shares only read only folders runs none.
    no = await hub.call(vps, 'Bash', {'command': 'echo hi', 'approved': True}, power='commands')
    assert no.startswith('Error') and 'read only' in no
    computer.save_settings(folders=[{'path': str(shared), 'writable': True}], svc=sb)
    await _until(lambda: hub.get(vps) is not None and hub.get(vps).folders[0]['path'] == str(shared.resolve()))
    await hub.call(vps, 'Write', {'file_path': str(shared / 'new.txt'), 'content': 'made on the vps'}, power='files')
    assert (shared / 'new.txt').read_text() == 'made on the vps'


async def test_leaving_the_group_stops_lending(lent):
    a, b, sa, sb, shared = lent
    vps = computer.PREFIX + sb.home.identity().id
    computer.save_settings(folders=[{'path': str(shared)}], powers=['files'], svc=sb)
    await _until(lambda: hub.get(vps))
    await sb.leave('user-b')
    await _until(lambda: hub.get(vps) is None)
    assert computer.settings(sb) == {'folders': [], 'powers': [], 'paused': False, 'recording': False}
    # Gone from the laptop's group: not even known by name.
    await _until(lambda: computer.record(sa.engine.owner, vps) is None)


async def test_the_lend_settings_api_is_for_the_groups_admin(lent, monkeypatch, tmp_path):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from cognitrix import audit
    from cognitrix.api.routes import devices
    from cognitrix.devices import provider_keys

    a, b, sa, sb, shared = lent
    monkeypatch.setattr(service_module, '_service', sb)  # the request is made on the VPS
    allowed = {'ok': True}

    async def may_share(owner):
        return allowed['ok']

    monkeypatch.setattr(provider_keys, 'may_share', may_share)
    written = []
    monkeypatch.setattr(audit, 'record', lambda kind, action, **fields: written.append((kind, fields)))
    ctx = SimpleNamespace(user=SimpleNamespace(id='user-b', email='ama@example.com'))
    assert await devices.get_computer(ctx) == {'folders': [], 'powers': [], 'paused': False, 'recording': False}
    out = await devices.put_computer(devices.ComputerBody(folders=[{'path': str(shared)}], powers=['commands']), ctx)
    assert out['powers'] == ['commands'] and out['folders'][0]['path'] == str(shared.resolve())
    assert written and written[0][0] == 'settings' and 'commands' in written[0][1]['detail']
    with pytest.raises(HTTPException) as caught:
        await devices.put_computer(devices.ComputerBody(folders=[{'path': str(tmp_path / 'missing')}]), ctx)
    assert caught.value.status_code == 400
    # Another person on the install, or its owner once not an admin: refused.
    with pytest.raises(HTTPException) as caught:
        await devices.put_computer(devices.ComputerBody(paused=True), SimpleNamespace(user=SimpleNamespace(id='x')))
    assert caught.value.status_code == 403
    allowed['ok'] = False
    with pytest.raises(HTTPException) as caught:
        await devices.get_computer(ctx)
    assert caught.value.status_code == 403
    # Not in a group: nothing to lend to.
    allowed['ok'] = True
    await sb.leave('user-b')
    with pytest.raises(HTTPException) as caught:
        await devices.get_computer(ctx)
    assert caught.value.status_code == 409


async def test_group_devices_in_the_paired_pc_places(lent, monkeypatch):
    from cognitrix.computer.paired import store, turn
    from cognitrix.tools import paired as paired_tool

    a, b, sa, sb, shared = lent
    vps = computer.PREFIX + sb.home.identity().id
    owner = sa.engine.owner
    computer.save_settings(folders=[{'path': str(shared)}], powers=['files'], svc=sb)
    await _until(lambda: hub.get(vps))
    # The agent tool lists it as a computer and as a device of the group, and can't rename or unpair it.
    listed = (await paired_tool.perform(owner, 'list'))['text']
    assert f'[id {vps}]' in listed and "one of the person's own devices" in listed
    assert 'Your device group (1 other device(s)' in listed and f"[device {sb.home.identity().id}]" in listed
    for action in ('rename', 'unpair'):
        out = await paired_tool.perform(owner, action, computer=vps, name='Other')
        assert not out['ok'] and out['code'] == 'group_device'
    with pytest.raises(store.PairingError):
        await store.rename_device(owner, vps, 'Other')
    # Offline: the advice is about that device's own Settings, not a paired PC's connector.
    said = turn._unavailable('offline', 'VPS', turn._is_group(vps))  # noqa: SLF001
    assert 'Use this device as a computer' in said and 'cognitrix connect' not in said
    assert 'extension linked' in turn._unavailable('offline', 'Chrome')  # noqa: SLF001
    prompt = turn.device_prompt({**store.view(computer.record(owner, vps)), 'online': False})
    assert 'Use this device as a computer' in prompt and 'cognitrix connect' not in prompt
    # A worker (no sync service of its own) lists no group, and makes no service doing so.
    monkeypatch.setattr(service_module, '_service', None)
    assert await paired_tool._group_lines(owner) == []  # noqa: SLF001
    assert service_module._service is None  # noqa: SLF001


# -- cognitrix pair -------------------------------------------------------------------


def _args(**given):
    from types import SimpleNamespace

    return SimpleNamespace(**{'address': '', 'code': '', 'fresh': False, 'yes': False, 'status': False, 'leave': False,
                              'user': '', **given})


@pytest.fixture
def pair_command(two, monkeypatch):  # noqa: F811
    """``cognitrix pair`` on the VPS, whose app isn't running."""
    from types import SimpleNamespace

    from cognitrix.cli import core
    from cognitrix.cli import main_assistant as cli_agent
    from cognitrix.devices import cli

    a, b, sa, sb = two

    async def nothing():
        return None

    async def owner(email=''):
        return SimpleNamespace(id='user-b', email='vps@example.com')

    monkeypatch.setattr(core, 'run_configuration', nothing)
    monkeypatch.setattr(cli_agent, 'cli_owner', owner)
    monkeypatch.setattr(service_module, 'service', lambda: sb)
    monkeypatch.setattr(cli, 'FIRST_SYNC_S', 5.0)
    return cli, sa, sb


async def test_cognitrix_pair_checks_what_it_was_given(pair_command, capsys):
    cli, sa, sb = pair_command
    assert await cli.run(_args(address='127.0.0.1:1')) == 2
    assert await cli.run(_args(fresh=True)) == 2
    err = capsys.readouterr().err
    assert 'both the address and the code' in err and '--fresh is for joining' in err


async def test_cognitrix_pair_refuses_while_cognitrix_runs_here(pair_command, capsys, monkeypatch):
    """The running app holds the lock even when it is in no group (and so listens on no port)."""
    from cognitrix.devices.identity import Home
    from cognitrix.devices.service import DeviceSync

    cli, sa, sb = pair_command
    assert not sb.home.group() and sb._runner is None  # noqa: SLF001 - the app is up, in no group: the port is free
    command = DeviceSync(sb._db_path, host='127.0.0.1', port=0, home=Home(sb.home.folder()))  # noqa: SLF001
    monkeypatch.setattr(service_module, 'service', lambda: command)
    assert await cli.run(_args()) == 1
    assert 'Cognitrix is running here' in capsys.readouterr().err
    assert not command.home.group() and not command.codes  # nothing was made under the app
    # Once the app stops, the command has it (and lets go again when it ends).
    await sb.stop()
    assert command.claim()
    await command.stop()
    assert sb.claim()


async def test_cognitrix_pair_refuses_a_busy_port(pair_command, capsys, monkeypatch):
    import socket

    cli, sa, sb = pair_command
    await sb.stop()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
        held.bind(('127.0.0.1', 0))
        held.listen(1)
        port = held.getsockname()[1]
        assert cli._port_busy(port, '127.0.0.1')  # noqa: SLF001
        sb.port_wanted = port
        assert await cli.run(_args()) == 1
    assert f'Port {port} is in use' in capsys.readouterr().err
    assert not cli._port_busy(port, '127.0.0.1')  # noqa: SLF001


async def test_cognitrix_pair_status_lists_the_group_without_running(pair_command, capsys):
    cli, sa, sb = pair_command
    await _pair(sa, sb)
    await _until(lambda: len(sb.channels) == 1)
    await cli.run(_args(status=True))  # the app is running: status only reads
    assert '- Laptop (' in capsys.readouterr().out
    await _until(lambda: ((sb.home.settings().get('peers') or {}).get(sa.home.identity().id) or {}).get('synced_at'))
    await sb.stop()
    from cognitrix.devices.identity import Home
    from cognitrix.devices.service import DeviceSync

    stopped = DeviceSync(sb._db_path, host='127.0.0.1', port=0, home=Home(sb.home.folder()))  # noqa: SLF001
    status = await cli._status(stopped, 'user-b')  # noqa: SLF001
    assert stopped.engine is None and [d['name'] for d in status['devices'] if not d['this']] == ['Laptop']
    cli._print_status(status)  # noqa: SLF001
    out = capsys.readouterr().out
    assert '- Laptop (' in out and 'last synced' in out and 'No other devices' not in out
    # Another account on the install: told so, and shown nothing of the group.
    cli._print_status(await cli._status(stopped, 'someone-else'))  # noqa: SLF001
    out = capsys.readouterr().out
    assert 'belongs to another account' in out and 'Laptop' not in out


async def test_cognitrix_pair_takes_no_work_while_it_pairs(pair_command):
    from cognitrix.devices.calls import CallError

    cli, sa, sb = pair_command
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    sb.pairing_only = True
    with pytest.raises(CallError, match='only pairing') as caught:
        await sa.call(sb.home.identity().id, 'computer_offer', {})
    assert caught.value.code == 'offline'
    # Syncing itself still goes on.
    assert 'v' in await sa.call(sb.home.identity().id, '_sync_state', {})


async def test_cognitrix_pair_show_code_without_an_answer(two, monkeypatch, capsys):  # noqa: F811
    import asyncio
    import builtins

    from cognitrix.devices import cli
    from cognitrix.devices.service import DeviceError

    a, b, sa, sb = two

    def no_keyboard(prompt=''):
        raise EOFError

    monkeypatch.setattr(builtins, 'input', no_keyboard)
    showing = asyncio.create_task(cli._show_code(cli.Local(sa, 'user-a'), yes=False))  # noqa: SLF001
    await _until(lambda: sa.codes)
    await sb.start_join('user-b', f'127.0.0.1:{sa.port}', next(iter(sa.codes)))
    assert await showing == 1
    io = capsys.readouterr()
    assert 'No answer could be read here' in io.err and 'Not allowed' in io.out
    await _until(lambda: sb.join_status().get('state') == 'denied')
    # A request that ran out while the question was open.
    sb.cancel_join()
    showing = asyncio.create_task(cli._show_code(cli.Local(sa, 'user-a'), yes=True))  # noqa: SLF001
    await _until(lambda: sa.codes)

    def gone(request_id, allow, invite=None):
        raise DeviceError('That request is gone. Ask the other device to try again.', 404)

    monkeypatch.setattr(sa, 'decide', gone)
    await sb.start_join('user-b', f'127.0.0.1:{sa.port}', next(iter(sa.codes)))
    assert await showing == 1
    assert 'ran out before it was answered' in capsys.readouterr().err


async def test_cognitrix_pair_asks_the_running_app_to_pair(pair_command, capsys, monkeypatch):
    """A service holds the lock: the command pairs through it, then can leave through it."""
    import asyncio

    from cognitrix.devices.identity import Home
    from cognitrix.devices.service import DeviceSync

    cli, sa, sb = pair_command
    await sb.stop()
    app = DeviceSync(sb._db_path, host='127.0.0.1', port=0, home=Home(sb.home.folder()))  # noqa: SLF001
    app.serve_control = True
    await app.start()
    try:
        assert (app.home.folder() / 'control.json').exists()
        command = DeviceSync(sb._db_path, host='127.0.0.1', port=0, home=Home(sb.home.folder()))  # noqa: SLF001
        monkeypatch.setattr(service_module, 'service', lambda: command)
        made = await sa.make_code('user-a')
        job = asyncio.create_task(cli.run(_args(address=f'127.0.0.1:{sa.port}', code=made['code'])))
        request = await _until(lambda: sa.pending_requests())
        sa.decide(request[0]['id'], True)
        assert await job == 0
        assert 'The Cognitrix running here keeps syncing' in capsys.readouterr().out
        assert app.home.group() and command.engine is None  # the app joined, not the command
        await cli.run(_args(status=True))
        assert '- Laptop (' in capsys.readouterr().out
        assert await cli.run(_args(leave=True, yes=True)) == 0
        assert 'Left the device group' in capsys.readouterr().out
        assert not app.home.group()
    finally:
        await app.stop()
    assert not (app.home.folder() / 'control.json').exists()


async def test_apps_and_record_can_be_lent_without_a_shared_folder(lent, monkeypatch):
    from cognitrix.tools import base as tools_base

    a, b, sa, sb, _shared = lent
    vps = computer.PREFIX + sb.home.identity().id

    saved = computer.save_settings(folders=[], powers=['files', 'apps', 'record'], svc=sb)
    assert saved['folders'] == []
    assert saved['powers'] == ['apps', 'record']
    assert computer.offer(sb)['powers'] == ['apps', 'record']

    conn = await _until(lambda: hub.get(vps))
    assert conn is not None
    assert conn.folders == []
    assert conn.powers == ['apps', 'record']

    class FakeListWindows:
        name = 'List Windows'

        async def run(self, **kw):
            return f"windows on {kw.get('computer')}"

    real = tools_base.ToolManager.get_by_name
    monkeypatch.setattr(
        tools_base.ToolManager, 'get_by_name',
        classmethod(lambda cls, n: FakeListWindows() if n == 'List Windows' else real(n)),
    )
    out = await hub.call(vps, 'List Windows', {}, power='apps')
    assert out == 'windows on person'

    with pytest.raises(DeviceUnavailable, match='no_files'):
        await hub.call(vps, 'Read', {'file_path': 'x.txt'}, power='files')


async def test_offline_call_error_maps_to_device_unavailable_and_send_text_forwards_tell(lent, monkeypatch):
    a, b, sa, sb, _shared = lent
    peer = sb.home.identity().id
    vps = computer.PREFIX + peer
    computer.save_settings(folders=[], powers=['apps'], svc=sb)
    await _until(lambda: hub.get(vps))

    real_call = sa.call
    told = []

    async def fake_call(device_id, op, args=None, **kw):
        if op == 'computer_tell':
            told.append((device_id, args))
            return True
        if op == 'computer_call':
            raise computer.CallError('offline', f'{sa.device_name(peer)} is offline')
        return await real_call(device_id, op, args, **kw)

    monkeypatch.setattr(sa, 'call', fake_call)

    with pytest.raises(DeviceUnavailable, match='offline'):
        await hub.call(vps, 'List Windows', {}, power='apps')

    assert await hub.tell(vps, {'type': 'turn_end', 'session_id': 's1'}) is True
    await _until(lambda: len(told) == 1)
    assert told[0] == (peer, {'message': {'type': 'turn_end', 'session_id': 's1'}})


async def test_socket_send_text_ignores_non_dict_and_computer_tell_truncates_type(caplog):
    import logging

    sock = computer._Socket(svc=None, peer='p1')
    await sock.send_text('["not", "a", "dict"]')
    await sock.send_text('"plain-string"')

    long_type = 'x' * 200
    with caplog.at_level(logging.DEBUG, logger='cognitrix.devices'):
        ok = await computer._computer_tell('p1', {'message': {'type': long_type}}, None)
    assert ok is True
    assert any(('x' * 80) in r.getMessage() and ('x' * 81) not in r.getMessage() for r in caplog.records)
