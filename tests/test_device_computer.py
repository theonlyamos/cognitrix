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
    showing = asyncio.create_task(cli._show_code(sa, 'user-a', yes=True))  # noqa: SLF001
    await _until(lambda: sa.codes)
    code = next(iter(sa.codes))
    assert await cli._join(sb, 'user-b', f'127.0.0.1:{sa.port}', code, False) == 0  # noqa: SLF001
    assert await showing == 0
    out = capsys.readouterr().out
    assert 'Check number' in out and 'joined your device group' in out and 'Joined your device group' in out
    cli._print_status(await sb.status('user-b'))  # noqa: SLF001
    assert 'Laptop' in capsys.readouterr().out
    # Already in a group now: told, not joined again.
    assert await cli._join(sb, 'user-b', f'127.0.0.1:{sa.port}', 'ABCD2345', False) == 1  # noqa: SLF001
