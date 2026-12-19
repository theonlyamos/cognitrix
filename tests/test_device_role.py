"""What each device in a group is, in its synced row: its role (the desktop
app or a server) and its form (laptop, desktop or unknown), next to its
platform. The chat list uses them for the usual device and the icons.

- role is 'desktop' when COGNITRIX_DESKTOP is '1' (the desktop app), else 'server'.
- form is a battery heuristic (psutil.sensors_battery): a battery means
  'laptop', none means 'desktop', an error or a server means 'unknown'.
- Both go out in the device row, reach the other device, and an older
  devices table gets the columns on start.
"""
from __future__ import annotations

import sqlite3
import sys
import types

import pytest

from tests.test_device_sync import Device, _pair, _until, template  # noqa: F401  (fixture)


def _psutil(monkeypatch, battery=None, error: Exception | None = None):
    fake = types.ModuleType('psutil')

    def sensors_battery():
        if error is not None:
            raise error
        return battery

    fake.sensors_battery = sensors_battery
    monkeypatch.setitem(sys.modules, 'psutil', fake)


def test_the_desktop_app_is_a_desktop_and_anything_else_a_server(monkeypatch):
    from cognitrix.devices import service

    monkeypatch.delenv('COGNITRIX_DEVICE_ROLE', raising=False)
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    assert service.device_role() == 'desktop'
    monkeypatch.setenv('COGNITRIX_DESKTOP', '0')
    assert service.device_role() == 'server'
    monkeypatch.delenv('COGNITRIX_DESKTOP')
    assert service.device_role() == 'server'


def test_the_role_can_be_set_outright(monkeypatch):
    """COGNITRIX_DEVICE_ROLE wins over the desktop-app check: a laptop
    running `cognitrix --ui web` for development isn't the server."""
    from cognitrix.devices import service

    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    monkeypatch.setenv('COGNITRIX_DEVICE_ROLE', 'desktop')
    assert service.device_role() == 'desktop'
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    monkeypatch.setenv('COGNITRIX_DEVICE_ROLE', 'server')
    assert service.device_role() == 'server'
    monkeypatch.setenv('COGNITRIX_DEVICE_ROLE', ' Desktop ')
    assert service.device_role() == 'desktop'


def test_an_unknown_role_setting_is_ignored(monkeypatch):
    from cognitrix.devices import service

    for value in ('laptop', 'moon', '', '1'):
        monkeypatch.setenv('COGNITRIX_DEVICE_ROLE', value)
        monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
        assert service.device_role() == 'server', value
        monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
        assert service.device_role() == 'desktop', value


def test_the_real_psutil_tells_a_laptop_from_a_desktop():
    """No fake module: psutil is a dependency, so on a desktop the form is a
    real answer, never 'unknown' because the import failed."""
    import importlib

    from cognitrix.devices import service

    assert not isinstance(sys.modules.get('psutil'), types.ModuleType) or hasattr(
        sys.modules['psutil'], '__file__'), 'a fake psutil leaked in from another test'
    importlib.import_module('psutil')
    assert service.device_form('desktop') in ('laptop', 'desktop')


def test_a_battery_means_a_laptop_and_none_a_desktop(monkeypatch):
    from cognitrix.devices import service

    _psutil(monkeypatch, battery=types.SimpleNamespace(percent=80, power_plugged=True))
    assert service.device_form('desktop') == 'laptop'
    _psutil(monkeypatch, battery=None)
    assert service.device_form('desktop') == 'desktop'


def test_the_form_is_unknown_on_an_error_or_a_server(monkeypatch):
    from cognitrix.devices import service

    _psutil(monkeypatch, error=RuntimeError('no battery support'))
    assert service.device_form('desktop') == 'unknown'
    _psutil(monkeypatch, battery=types.SimpleNamespace(percent=80, power_plugged=True))
    assert service.device_form('server') == 'unknown'
    monkeypatch.setitem(sys.modules, 'psutil', None)  # not installed: import fails
    assert service.device_form('desktop') == 'unknown'


def test_an_older_devices_table_gets_role_and_form_on_start(tmp_path, template):  # noqa: F811
    from cognitrix.devices.engine import Engine
    from cognitrix.devices.tables import DEVICES_TABLE

    d = Device(tmp_path, template, 'old', 'user-a')
    d.run(f'DROP TABLE {DEVICES_TABLE}')
    d.run(f'CREATE TABLE {DEVICES_TABLE} (id TEXT PRIMARY KEY, name TEXT, public_key TEXT, platform TEXT, '
          'version TEXT, addresses TEXT, added_at TEXT, added_by TEXT, removed_at TEXT, removed_by TEXT, '
          'created_at TEXT, updated_at TEXT)')
    d.run(f"INSERT INTO {DEVICES_TABLE} (id, name, platform) VALUES ('mac-1', 'Mac mini', 'Darwin')")
    Engine(str(d.path), 'old', 'user-a').setup()
    row = sqlite3.connect(d.path).execute(f'SELECT name, platform, role, form FROM {DEVICES_TABLE}').fetchone()
    assert row == ('Mac mini', 'Darwin', None, None)


@pytest.fixture
async def desktop_and_server(tmp_path, template, monkeypatch):  # noqa: F811
    """The desktop app on a laptop ('laptop') and a server ('vps'). Both run
    in this one process, so the laptop's desktop role is set on its own
    DeviceSync; the server's comes from the real check (COGNITRIX_DESKTOP unset)."""
    from cognitrix.devices import service
    from cognitrix.devices.identity import Home
    from cognitrix.devices.service import DeviceSync

    monkeypatch.delenv('COGNITRIX_DEVICE_ROLE', raising=False)
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    _psutil(monkeypatch, battery=types.SimpleNamespace(percent=55, power_plugged=False))
    a = Device(tmp_path, template, 'laptop', 'user-a')
    b = Device(tmp_path, template, 'vps', 'user-b')
    sa = DeviceSync(str(a.path), host='127.0.0.1', port=0, home=Home(tmp_path / 'home-a'))
    sb = DeviceSync(str(b.path), host='127.0.0.1', port=0, home=Home(tmp_path / 'home-b'))
    sa._traits = lambda: {'role': 'desktop', 'form': service.device_form('desktop')}
    sa.home.rename('Laptop')
    sb.home.rename('VPS')
    await sa.start()
    await sb.start()
    yield a, b, sa, sb
    await sa.stop()
    await sb.stop()


def _rows(sync) -> dict[str, tuple]:
    return {d['name']: (d.get('platform'), d.get('role'), d.get('form')) for d in sync.engine.devices()}


async def test_role_form_and_platform_go_out_in_the_device_row(desktop_and_server):
    import platform

    a, b, sa, sb = desktop_and_server
    await _pair(sa, sb)
    system = platform.system()
    expected = {'Laptop': (system, 'desktop', 'laptop'), 'VPS': (system, 'server', 'unknown')}
    # Each device's own row, and the other's as it arrived.
    await _until(lambda: _rows(sa) == expected)
    await _until(lambda: _rows(sb) == expected)
