"""`cognitrix pair` while Cognitrix runs here (devices/control.py), `--leave`,
and SQL that works on the SQLite that Linux builds carry."""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from test_device_sync import _until, template, two  # noqa: F401 - fixtures

from cognitrix.devices import cli, control

pytestmark = pytest.mark.sqlite_only

ROOT = Path(__file__).resolve().parent.parent


def _owner(user):
    async def resolve(email):
        return user
    return resolve


def _remote(svc):
    info = control.read(svc.home.folder())
    return cli.Remote(control.ControlClient(info)) if info else None


@pytest.fixture
async def answering(two, monkeypatch):  # noqa: F811
    """Both devices answer `pair` from a terminal, as the running app does."""
    monkeypatch.setattr(cli, 'FIRST_SYNC_S', 3.0)
    monkeypatch.setattr(cli, 'ADMIT_WAIT_S', 10.0)
    a, b, sa, sb = two
    servers = [control.ControlServer(sa, resolve=_owner('user-a')), control.ControlServer(sb, resolve=_owner('user-b'))]
    for server in servers:
        await server.start()
    yield a, b, sa, sb
    for server in servers:
        await server.stop()


async def test_joining_from_a_terminal_while_cognitrix_runs_and_leaving_again(answering):
    a, b, sa, sb = answering
    made = await sa.make_code('user-a')
    vps = _remote(sb)
    assert vps is not None and vps.remote
    job = asyncio.create_task(cli._join(vps, f'127.0.0.1:{sa.port}', made['code'], False))
    request = await _until(lambda: sa.pending_requests())
    sa.decide(request[0]['id'], True)
    assert await job == 0
    # The running app joined, and keeps the group.
    assert sb.join_status()['state'] == 'joined'
    assert sb.home.group()['id'] == sa.home.group()['id']
    await _until(lambda: sa.channels)

    assert await cli._leave(vps, yes=True) == 0
    assert not sb.home.group()
    me = sb.home.identity().id
    await _until(lambda: any(d['id'] == me and d.get('removed_at') for d in sa.engine.devices()))


async def test_showing_a_code_from_a_terminal_while_cognitrix_runs(answering):
    a, b, sa, sb = answering
    laptop = _remote(sa)
    job = asyncio.create_task(cli._show_code(laptop, yes=True))
    code = await _until(lambda: next(iter(sa.codes), ''))
    await sb.start_join('user-b', f'127.0.0.1:{sa.port}', code)
    assert await job == 0
    await _until(lambda: sb.join_status().get('state') == 'joined')
    assert not sa.codes  # used up


async def test_stopping_the_command_lets_go_of_its_code(answering):
    a, b, sa, sb = answering
    laptop = _remote(sa)
    job = asyncio.create_task(cli._show_code(laptop, yes=True))
    await _until(lambda: sa.codes)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert not sa.codes
    # Nobody joined: the one-device group is let go, so it can join another.
    assert not sa.home.group()


async def test_the_running_app_only_answers_with_its_token(answering):
    a, b, sa, sb = answering
    from cognitrix.devices.service import DeviceError

    info = control.read(sa.home.folder())
    wrong = control.ControlClient({**info, 'token': 'nope'})
    with pytest.raises(DeviceError, match='Not allowed'):
        await wrong.call('make_code')
    # Another person's group isn't theirs to pair.
    await sa.make_code('user-a')
    server = control.ControlServer(sa, resolve=_owner('someone-else'))
    with pytest.raises(DeviceError, match='another person'):
        await server.run('make_code', 'someone-else', {})


async def test_no_file_means_no_running_app_to_ask(two):  # noqa: F811
    a, b, sa, sb = two
    assert control.read(sa.home.folder()) == {}
    assert await cli._running(sa, '') is None
    # A file left by an app that stopped without cleaning up: nobody answers.
    (sa.home.folder() / control.FILE).write_text('{"port": 9, "token": "x"}')
    assert await cli._running(sa, '') is None
    assert 'Settings › Devices' in cli._running_here()


async def test_leaving_from_a_terminal_with_nothing_running(two, monkeypatch):  # noqa: F811
    """`--leave` when this command runs device sync itself."""
    from test_device_sync import _pair

    a, b, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: sa.channels and sb.channels)
    assert await cli._leave(cli.Local(sb, 'user-b'), yes=True) == 0
    assert not sb.home.group()
    # Not in one any more: nothing to do.
    assert await cli._leave(cli.Local(sb, 'user-b'), yes=True) == 0


async def test_leaving_asks_first(two, monkeypatch):  # noqa: F811
    from test_device_sync import _pair

    a, b, sa, sb = two
    await _pair(sa, sb)

    async def no(question):
        return False

    monkeypatch.setattr(cli, '_ask', no)
    assert await cli._leave(cli.Local(sb, 'user-b'), yes=False) == 1
    assert sb.home.group()


def test_help_names_the_command_as_typed(monkeypatch, capsys):
    from cognitrix.desktop import build_parser

    with pytest.raises(SystemExit):
        build_parser().parse_args(['pair', '--help'])
    out = capsys.readouterr().out
    assert 'cognitrix-engine pair --leave' in out and 'cognitrix pair ' not in out
    monkeypatch.setattr(cli.sys, 'frozen', True, raising=False)
    assert cli._pair_cmd() == 'cognitrix-engine pair'
    assert 'cognitrix-engine pair' in cli._running_here()


def test_leave_goes_alone():
    import argparse

    parser = argparse.ArgumentParser()
    cli.add_parser(parser.add_subparsers())
    args = parser.parse_args(['pair', '--leave', '--status'])
    assert asyncio.run(cli.run(args)) == 2


# Added after SQLite 3.37 (Ubuntu 22.04, what the Linux engine is built on):
# a fresh Linux install failed to join a group on unixepoch().
NEWER_SQL = re.compile(r'\b(unixepoch|unhex|octet_length|timediff|concat_ws|string_agg)\s*\(|->>|'
                       r'\bRIGHT\s+JOIN\b|\bFULL\s+(OUTER\s+)?JOIN\b|\bIS\s+(NOT\s+)?DISTINCT\s+FROM\b', re.I)


def test_sql_works_on_the_sqlite_linux_builds_carry():
    found = []
    for path in sorted((ROOT / 'cognitrix').rglob('*.py')):
        for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            code = line.split('#', 1)[0]
            if NEWER_SQL.search(code):
                found.append(f'{path.relative_to(ROOT)}:{number}: {line.strip()}')
    assert not found, 'SQL that SQLite 3.37 lacks:\n' + '\n'.join(found)


def test_an_older_history_table_loses_its_unixepoch_default(tmp_path):
    """Made by 0.7.25 on a newer SQLite: moved to the 3.37-safe default, receipts kept."""
    import sqlite3
    import time

    from cognitrix.devices import automation_budget as ab

    db = sqlite3.connect(str(tmp_path / 'old.db'))
    old_default = 'unix' + 'epoch()'  # spelled apart: the scan above checks this file too
    db.execute('CREATE TABLE automation_budget_group_history (group_id TEXT, owner_id TEXT, id TEXT, '
               'task_id TEXT, predecessor TEXT, issuer TEXT, successor TEXT, ready_at REAL, '
               f'received_at INTEGER DEFAULT ({old_default}), PRIMARY KEY(group_id,owner_id,id))')
    db.execute("INSERT INTO automation_budget_group_history VALUES ('g','o','h1','t','p','i','s',1.5,123)")

    def missing():
        raise sqlite3.OperationalError('no such function: unixepoch')

    # As on SQLite 3.37: calling it fails.
    db.create_function('unixepoch', 0, missing)
    with db:
        ab._history_without_unixepoch(db)
    sql = db.execute("SELECT sql FROM sqlite_master WHERE name='automation_budget_group_history'").fetchone()[0]
    assert 'unixepoch' not in sql.lower()
    assert db.execute('SELECT id, ready_at, received_at FROM automation_budget_group_history').fetchall() == [
        ('h1', 1.5, 123)]
    db.execute("INSERT INTO automation_budget_group_history (group_id, owner_id, id) VALUES ('g','o','h2')")
    received = db.execute("SELECT received_at, typeof(received_at) FROM automation_budget_group_history "
                          "WHERE id='h2'").fetchone()
    assert received[1] == 'integer' and abs(received[0] - time.time()) < 5
    with db:
        ab._history_without_unixepoch(db)  # once is enough


# -- review fixes: who answers what -----------------------------------------------------------


async def test_a_code_answers_only_requests_that_used_it(two):  # noqa: F811
    """`--yes` must never allow a device that used an older code (shown in Settings, say)."""
    from cognitrix.devices.service import DeviceError

    a, b, sa, sb = two
    first = await sa.make_code('user-a')
    await sb.start_join('user-b', f'127.0.0.1:{sa.port}', first['code'])
    request = (await _until(lambda: sa.pending_requests()))[0]
    assert request['invite'] == first['invite']
    second = await sa.make_code('user-a')
    assert second['invite'] != first['invite']
    with pytest.raises(DeviceError, match='another pairing code'):
        sa.decide(request['id'], True, second['invite'])
    # The command showing the second code leaves the first one's request alone.
    shown = asyncio.create_task(cli._show_code(cli.Local(sa, 'user-a'), yes=True))
    await asyncio.sleep(1.5)
    assert sa.pending_requests() and not shown.done()
    shown.cancel()
    with pytest.raises(asyncio.CancelledError):
        await shown
    sa.decide(request['id'], False, first['invite'])
    await _until(lambda: sb.join_status().get('state') == 'denied')


async def test_canceling_an_old_code_keeps_a_newer_one(two):  # noqa: F811
    a, b, sa, sb = two
    first = await sa.make_code('user-a')
    second = await sa.make_code('user-a')
    await sa.cancel_codes(first['invite'])
    assert second['code'] in sa.codes and sa.home.group()
    await sa.cancel_codes(second['invite'])
    assert not sa.codes and not sa.home.group()


class _Fake:
    remote = True

    def __init__(self, status=None, start=None):
        self._status = status or {}
        self._start = start or {}
        self.calls = []

    async def status(self):
        return self._status

    async def start_join(self, address, code, fresh):
        return self._start

    async def join_status(self):
        await asyncio.sleep(3600)

    async def cancel_join(self, join):
        self.calls.append(('cancel_join', join))

    async def leave(self, group):
        self.calls.append(('leave', group))
        return []


class _SlowCode(_Fake):
    """The running app made the code, and its answer is still on the way."""

    def __init__(self):
        super().__init__()
        self.made = asyncio.Event()
        self.answer = asyncio.Event()

    async def make_code(self):
        self.made.set()
        await self.answer.wait()
        return {'code': 'ABCD-2345', 'invite': 'i1', 'expires_in': 600, 'addresses': []}

    async def cancel_codes(self, invite):
        self.calls.append(('cancel_codes', invite))


async def test_stopping_while_the_code_is_made_still_lets_go_of_it():
    """What made test_stopping_the_command_lets_go_of_its_code fail now and then."""
    api = _SlowCode()
    job = asyncio.create_task(cli._show_code(api, yes=True))
    await api.made.wait()
    job.cancel()
    await asyncio.sleep(0)
    api.answer.set()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert api.calls == [('cancel_codes', 'i1')]


async def test_stopping_before_the_first_look_still_cancels_that_join():
    api = _Fake(start={'state': 'connecting', 'id': 'j1'})
    job = asyncio.create_task(cli._join(api, '127.0.0.1:1', 'ABCD-2345', True))
    await asyncio.sleep(0.05)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert api.calls == [('cancel_join', 'j1')]


async def test_canceling_a_finished_join_leaves_a_new_one(two):  # noqa: F811
    a, b, sa, sb = two
    made = await sa.make_code('user-a')
    started = await sb.start_join('user-b', f'127.0.0.1:{sa.port}', made['code'])
    sb.cancel_join('user-b', 'some-older-join')
    assert sb.join_status()['id'] == started['id']
    sb.cancel_join('user-b', started['id'])
    assert not sb.join_status()


async def test_forgetting_a_removed_group_asks_first(monkeypatch):
    api = _Fake(status={'mine': True, 'grouped': False, 'removed': True, 'group_id': 'g1'})

    async def no(question):
        return False

    monkeypatch.setattr(cli, '_ask', no)
    assert await cli._leave(api, yes=False) == 1 and api.calls == []
    assert await cli._leave(api, yes=True) == 0 and api.calls == [('leave', 'g1')]


async def test_leaving_is_for_the_group_that_was_shown(two):  # noqa: F811
    from test_device_sync import _pair

    from cognitrix.devices.service import DeviceError

    a, b, sa, sb = two
    await _pair(sa, sb)
    with pytest.raises(DeviceError, match='another device group'):
        await sb.leave('user-b', 'some-other-group')
    assert sb.home.group()
    api = _Fake(status={'mine': True, 'grouped': True, 'group_id': 'g1', 'unavailable': 'No database here.'})
    assert await cli._leave(api, yes=True) == 1 and api.calls == []


async def test_leaving_without_sync_running_keeps_the_group(two):  # noqa: F811
    """No database to record the departure: nothing is forgotten."""
    from test_device_sync import _pair

    from cognitrix.devices.identity import Home
    from cognitrix.devices.service import DeviceError, DeviceSync

    a, b, sa, sb = two
    await _pair(sa, sb)
    idle = DeviceSync(sb._db_path, host='127.0.0.1', port=0, home=Home(sb.home.folder()))
    with pytest.raises(DeviceError, match="couldn't hear"):
        await idle.leave('user-b')
    assert sb.home.group() and idle.keyring


async def test_the_app_answers_pair_only_once_started(tmp_path, template, monkeypatch):  # noqa: F811
    from test_device_sync import Device

    from cognitrix.devices.identity import Home
    from cognitrix.devices.service import DeviceSync

    a = Device(tmp_path, template, 'laptop', 'user-a')
    app = DeviceSync(str(a.path), host='127.0.0.1', port=0, home=Home(tmp_path / 'home'))
    app.serve_control = True
    seen = []
    real = app._start_sync

    async def start_sync():
        seen.append(control.read(app.home.folder()))
        await real()

    monkeypatch.setattr(app, '_start_sync', start_sync)
    await app.start()
    try:
        assert seen == [{}] and control.read(app.home.folder())
    finally:
        await app.stop()


async def test_status_never_takes_the_lock(two, monkeypatch, capsys):  # noqa: F811
    from types import SimpleNamespace

    from cognitrix.cli import core
    from cognitrix.cli import main_assistant as cli_agent
    from cognitrix.devices import service as service_module

    a, b, sa, sb = two
    await sb.stop()

    async def nothing():
        return None

    async def owner(email=''):
        return SimpleNamespace(id='user-b', email='vps@example.com')

    def no_lock():
        raise AssertionError('status took the lock')

    monkeypatch.setattr(core, 'run_configuration', nothing)
    monkeypatch.setattr(cli_agent, 'cli_owner', owner)
    monkeypatch.setattr(service_module, 'service', lambda: sb)
    monkeypatch.setattr(sb, 'claim', no_lock)
    args = SimpleNamespace(address='', code='', fresh=False, yes=False, status=True, leave=False, user='')
    assert await cli.run(args) == 0
    assert 'Not in a device group yet' in capsys.readouterr().out
