# ruff: noqa: F811 - pytest injects the imported device fixtures by name.
"""Scheduler handoff across device restarts, disconnections and departures."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from test_device_sync import _pair, _until, template, two  # noqa: F401 - fixtures

from cognitrix.devices import homes
from cognitrix.devices import service as service_module

pytestmark = pytest.mark.sqlite_only


def arm(device, task_id='task', *, owner=None):
    device.run('INSERT INTO tasks (id, owner_id, title, description, schedule_enabled, next_run_at, '
               'wake_pending, wake_at) VALUES (?, ?, ?, ?, 1, ?, 1, ?)',
               task_id, owner or device.owner, 'Title', 'Description', '2026-01-01 00:00:00', '2026-01-01 00:00:00')


async def test_returning_home_applies_missed_claim_before_it_can_fire(two, monkeypatch):
    a, b, sa, sb = two
    await _pair(sa, sb)
    arm(a)
    await _until(lambda: b.one('SELECT schedule_enabled FROM tasks WHERE id=?', 'task'))
    peer = sa.home.identity().id
    settings = sb.home.settings()
    settings['peers'][peer]['seen_at'] = settings['peers'][peer]['synced_at'] = 1
    sb.home.save_settings(settings)
    await sa.stop()
    await _until(lambda: peer not in sb.channels)
    assert sb.home.settings()['peers'][peer]['seen_at'] >= int(time.time()) - 5
    b.run("UPDATE tasks SET schedule_enabled=0, next_run_at=NULL WHERE id='task'")
    # The fixture binds its listeners only to loopback. Remember that route,
    # as a production installation would remember a reachable LAN address.
    settings = sa.home.settings()
    settings.setdefault('routes', {})[sb.home.identity().id] = [f'127.0.0.1:{sb.port}']
    sa.home.save_settings(settings)
    # Restart with the same database and identity, as a new server process.
    restarted = service_module.DeviceSync(str(a.path), host='127.0.0.1', port=0, home=sa.home)
    monkeypatch.setattr(service_module, '_service', restarted)
    try:
        await restarted.start()
        task = SimpleNamespace(owner_id=a.owner, home_device=peer)
        assert not homes.runs_here(task)
        assert homes.jobs_here(owner='another-local-user')
        await _until(restarted.scheduling_ready)
        assert not a.one("SELECT schedule_enabled FROM tasks WHERE id='task'")[0]
        assert homes.runs_here(task)
    finally:
        await restarted.stop()


def test_an_unreachable_peer_cannot_block_startup_indefinitely():
    svc = service_module.DeviceSync()
    svc._catchup_peers = {'unreachable'}
    svc._catchup_deadline = time.monotonic() + 60
    assert not svc.scheduling_ready()
    svc._catchup_deadline = time.monotonic() - 1
    assert svc.scheduling_ready()


def test_worker_without_a_sync_service_checks_the_saved_task_home(tmp_path, monkeypatch):
    from cognitrix.devices import identity

    home = identity.Home(tmp_path / 'worker')
    home.save_group({'id': 'group', 'owner': 'local'})
    monkeypatch.setattr(identity, 'home', lambda: home)
    monkeypatch.setattr(service_module, '_service', None)
    assert not homes.is_home(SimpleNamespace(owner_id='local', home_device='remote'))
    assert homes.is_home(SimpleNamespace(owner_id='local', home_device=home.identity().id))
    assert homes.is_home(SimpleNamespace(owner_id='unpaired-user', home_device=None))


@pytest.mark.parametrize('removed', [False, True], ids=['leave', 'remove'])
async def test_departure_pauses_group_automation_only_on_departing_copy(two, removed):
    a, b, sa, sb = two
    await _pair(sa, sb)
    arm(a)
    a.run("INSERT INTO task_triggers (id, task_id, owner_id, kind, token_hash, enabled) "
          "VALUES ('feed', 'task', ?, 'feed', 'unused', 1)", a.owner)
    arm(b, 'private', owner='another-local-user')
    arm(b, 'key-bound')
    b.run("UPDATE tasks SET schedule_authority_kind='api_key', schedule_authority_id='local-key' "
          "WHERE id='key-bound'")
    await _until(lambda: a.one("SELECT id FROM tasks WHERE id='key-bound'"))
    await _until(lambda: b.one("SELECT id FROM task_triggers WHERE id='feed'"))
    if removed:
        await sa.remove(a.owner, sb.home.identity().id)
        await _until(lambda: sb.home.group().get('tasks_paused'))
    else:
        await sb.leave(b.owner)
    assert tuple(b.one("SELECT schedule_enabled, wake_pending, home_device FROM tasks WHERE id='task'")) == (0, 0, None)
    assert not b.one("SELECT enabled FROM task_triggers WHERE id='feed'")[0]
    assert b.one("SELECT schedule_enabled FROM tasks WHERE id='private'")[0]
    assert b.one("SELECT schedule_enabled FROM tasks WHERE id='key-bound'")[0]
    assert a.one("SELECT schedule_enabled FROM tasks WHERE id='task'")[0]
    assert a.one("SELECT enabled FROM task_triggers WHERE id='feed'")[0]


async def test_leaving_a_group_with_no_other_members_preserves_schedule(two):
    a, _, sa, _ = two
    await sa.make_code(a.owner)
    arm(a)
    await _until(lambda: a.one("SELECT home_device FROM tasks WHERE id='task'")[0])
    await sa.leave(a.owner)
    assert tuple(a.one("SELECT schedule_enabled, wake_pending, home_device FROM tasks WHERE id='task'")) == (1, 1, None)


async def test_restart_finishes_notifying_an_interrupted_departure(two):
    a, b, sa, sb = two
    await _pair(sa, sb)
    arm(a)
    await _until(lambda: b.one("SELECT id FROM tasks WHERE id='task'"))
    departing = sb.home.identity().id
    await sb.stop()
    sb.home.save_group({**sb.home.group(), 'leaving': True})
    restarted = service_module.DeviceSync(str(b.path), host='127.0.0.1', port=0, home=sb.home)
    try:
        await restarted.start()
        assert not restarted.home.group()
        assert not b.one("SELECT schedule_enabled FROM tasks WHERE id='task'")[0]
        assert next(d for d in sa.engine.devices() if d['id'] == departing)['removed_at']
    finally:
        await restarted.stop()


async def test_merge_rejoin_preserves_live_schedule_and_detached_user_edits(two):
    a, b, sa, sb = two
    await _pair(sa, sb)
    arm(a)
    await _until(lambda: b.one("SELECT id FROM tasks WHERE id='task'"))
    await sb.leave(b.owner)
    b.run("UPDATE tasks SET title='Edited on detached copy' WHERE id='task'")
    a.run("UPDATE tasks SET next_run_at='2027-01-01 00:00:00' WHERE id='task'")
    await _pair(sa, sb)
    await _until(lambda: a.one("SELECT title FROM tasks WHERE id='task'")[0] == 'Edited on detached copy')
    await _until(lambda: b.one("SELECT next_run_at FROM tasks WHERE id='task'")[0] == '2027-01-01 00:00:00')
    for device in (a, b):
        assert tuple(device.one("SELECT home_device, schedule_enabled, wake_pending FROM tasks WHERE id='task'")) == (
            sa.home.identity().id, 1, 1)
