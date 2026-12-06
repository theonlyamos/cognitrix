# ruff: noqa: F811 - pytest injects the imported device fixtures by name.
"""Fresh joins preserve active local runs until their reservation is released."""
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, HTTPException
from odbms import DBMS
from test_device_sync import Device, _until, pair, template, two  # noqa: F401 - fixtures

from cognitrix.api.routes import tasks as routes
from cognitrix.common.security import AuthContext
from cognitrix.devices import fresh_join
from cognitrix.devices.identity import Home
from cognitrix.devices.service import DeviceError, DeviceSync
from cognitrix.tasks.base import Task
from cognitrix.tasks.repository import FreshJoinInProgress, RunRepository

pytestmark = pytest.mark.sqlite_only


def _task(device, task_id, owner=None):
    device.run("INSERT INTO tasks (id, owner_id, title, description, status) VALUES (?, ?, ?, ?, 'pending')",
               task_id, owner or device.owner, task_id, 'desc')


async def test_fresh_join_rejects_existing_runs_before_enrollment(two):
    _, device, inviter, joiner = two
    _task(device, 'active')
    await DBMS.initialize_async('sqlite', database=str(device.path))
    run = await RunRepository().create_queued(task_id='active')
    code = await inviter.make_code('user-a')
    with pytest.raises(DeviceError, match='Finish or cancel') as exc:
        await joiner.start_join(device.owner, f'127.0.0.1:{inviter.port}', code['code'], fresh=True)
    assert exc.value.status == 409
    assert not joiner.home.group()
    assert (await Task.get('active')).owner_id == device.owner
    await RunRepository().request_cancel(run.id)


async def test_run_started_during_approval_drains_without_losing_its_work(two):
    _, device, inviter, joiner = two
    _task(device, 'active')
    _task(device, 'next')
    _task(device, 'other-task', 'other-account')
    agent = device.add_agent('Keep until the run finishes')
    await DBMS.initialize_async('sqlite', database=str(device.path))
    repo = RunRepository()
    code = await inviter.make_code('user-a')
    await joiner.start_join(device.owner, f'127.0.0.1:{inviter.port}', code['code'], fresh=True)
    request = await _until(inviter.pending_requests)
    run = await repo.create_queued(task_id='active')
    inviter.decide(request[0]['id'], True)
    await _until(lambda: joiner.join_status().get('waiting_for_runs'))

    with pytest.raises(FreshJoinInProgress):
        await repo.create_queued(task_id='next')
    assert device.one('SELECT id FROM agents WHERE id=?', agent)
    assert (await Task.get('active')).id == 'active'
    await repo.create_queued(task_id='other-task')
    await repo.request_cancel(run.id)
    await _until(lambda: joiner.join_status().get('state') == 'joined')
    assert not await Task.get('active')
    assert await Task.get('other-task')
    assert (await routes._task_for_history('active')).owner_id == device.owner


async def test_restart_with_pending_join_keeps_api_available_until_run_finishes(tmp_path, template):
    d = Device(tmp_path, template, 'server', 'person')
    _task(d, 'task')
    await DBMS.initialize_async('sqlite', database=str(d.path))
    repo = RunRepository()
    run = await repo.create_queued(task_id='task')
    home = Home(tmp_path / 'home')
    group = {'id': 'g', 'owner': d.owner, 'joined_at': 1, 'fresh_pending': True, 'fresh_operation': 'op'}
    home.save_group(group)
    svc = DeviceSync(str(d.path), port=0, host='127.0.0.1', home=home)
    await svc.start()
    try:
        assert svc.join_status()['waiting_for_runs']
        assert not svc.engine
        await repo.request_cancel(run.id)
        await _until(lambda: not home.group().get('fresh_pending'))
    finally:
        await svc.stop()

    # A crash between committing the DB replacement and updating the group file
    # must not repeat it and remove a new task created after the commit.
    _task(d, 'created-after-commit')
    home.save_group(group)
    svc = DeviceSync(str(d.path), port=0, host='127.0.0.1', home=home)
    await svc.start()
    try:
        assert (await Task.get('created-after-commit')).id == 'created-after-commit'
        assert not home.group().get('fresh_pending')
    finally:
        await svc.stop()


async def test_archived_task_id_cannot_be_reclaimed_through_crud_or_a_racing_write(pair):
    d, _ = pair
    _task(d, 'old')
    d.run("INSERT INTO task_runs (id,task_id,status) VALUES ('old-run','old','completed')")
    d.engine.drop_owned()
    await DBMS.initialize_async('sqlite', database=str(d.path))
    for user in ('another-owner', d.owner):
        ctx = AuthContext(user=SimpleNamespace(id=user))
        with pytest.raises(HTTPException) as exc:
            await routes.save_task(None, Task(id='old', title='duplicate', description='duplicate'), BackgroundTasks(), ctx)
        assert exc.value.status_code == 409
    with pytest.raises(sqlite3.IntegrityError, match=fresh_join.ARCHIVED):
        _task(d, 'old', 'another-owner')
    assert (await routes._task_for_history('old')).owner_id == d.owner
