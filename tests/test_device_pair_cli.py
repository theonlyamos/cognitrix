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


@pytest.fixture
async def answering(two, monkeypatch):  # noqa: F811
    """Both devices answer `pair` from a terminal, as the running app does."""
    monkeypatch.setattr(cli, 'FIRST_SYNC_S', 3.0)
    monkeypatch.setattr(cli, 'ADMIT_WAIT_S', 10.0)
    a, b, sa, sb = two
    servers = [control.ControlServer(sa), control.ControlServer(sb)]
    for server in servers:
        await server.start()
    yield a, b, sa, sb
    for server in servers:
        await server.stop()


async def test_joining_from_a_terminal_while_cognitrix_runs_and_leaving_again(answering):
    a, b, sa, sb = answering
    made = await sa.make_code('user-a')
    vps = cli._remote(sb, 'user-b')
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
    laptop = cli._remote(sa, 'user-a')
    job = asyncio.create_task(cli._show_code(laptop, yes=True))
    code = await _until(lambda: next(iter(sa.codes), ''))
    await sb.start_join('user-b', f'127.0.0.1:{sa.port}', code)
    assert await job == 0
    await _until(lambda: sb.join_status().get('state') == 'joined')
    assert not sa.codes  # used up


async def test_stopping_the_command_lets_go_of_its_code(answering):
    a, b, sa, sb = answering
    laptop = cli._remote(sa, 'user-a')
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
    wrong = control.ControlClient({**info, 'token': 'nope'}, 'user-a')
    with pytest.raises(DeviceError, match='Not allowed'):
        await wrong.call('make_code')
    # Another person's group isn't theirs to pair.
    await sa.make_code('user-a')
    other = control.ControlClient(info, 'someone-else')
    with pytest.raises(DeviceError, match='another person'):
        await other.call('make_code')


async def test_no_file_means_no_running_app_to_ask(two):  # noqa: F811
    a, b, sa, sb = two
    assert control.read(sa.home.folder()) == {}
    assert cli._remote(sa, 'user-a') is None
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


def test_received_at_default_still_counts_seconds(tmp_path):
    import sqlite3
    import time

    from cognitrix.devices import automation_budget

    source = Path(automation_budget.__file__).read_text(encoding='utf-8')
    default = re.search(r"received_at INTEGER DEFAULT (\(CAST\(strftime\('%s','now'\) AS INTEGER\)\))", source)
    assert default
    db = sqlite3.connect(str(tmp_path / 'x.db'))
    db.execute(f'CREATE TABLE t (a, received_at INTEGER DEFAULT {default.group(1)})')
    db.execute('INSERT INTO t (a) VALUES (1)')
    value = db.execute('SELECT received_at, typeof(received_at) FROM t').fetchone()
    assert value[1] == 'integer' and abs(value[0] - time.time()) < 5
