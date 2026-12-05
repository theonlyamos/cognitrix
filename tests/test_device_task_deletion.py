# ruff: noqa: F811 - pytest injects the imported device fixtures by name.
"""Remote deletion and local run admission share a single durable fence."""
import pytest
from test_device_sync import pair, sync, template  # noqa: F401 - fixtures

from cognitrix.tasks.base import Task
from cognitrix.tasks.repository import ActiveRunExists, RunRepository, TaskDeleted
from cognitrix.tasks.run import TaskRunHead

pytestmark = pytest.mark.sqlite_only


async def test_remote_deletion_waits_for_the_local_run_and_blocks_new_admissions(pair):
    from odbms import DBMS

    home, peer = pair
    home.run("INSERT INTO tasks (id, title, description, owner_id, status) VALUES (?, ?, ?, ?, ?)",
             't', 'Scheduled task', 'Check mail', home.owner, 'pending')
    sync(home, peer)
    await DBMS.initialize_async('sqlite', database=str(peer.path))
    repo = RunRepository()
    active = await repo.create_queued(task_id='t', requested_by=peer.owner)
    deleted_at = '2030-01-01 00:00:00'
    home.run('UPDATE tasks SET deleted_at = ? WHERE id = ?', deleted_at, 't')
    sync(home, peer)

    assert not (await Task.get('t')).deleted_at
    assert (await TaskRunHead.get('t')).deleted_at == deleted_at
    assert home.one('SELECT deleted_at FROM tasks WHERE id = ?', 't')[0] == deleted_at
    with pytest.raises(TaskDeleted):
        await repo.create_queued(task_id='t', requested_by=peer.owner)

    with pytest.raises(ActiveRunExists):
        await repo.tombstone_task('t', deleted_at=deleted_at)
    await repo.request_cancel(active.id)
    assert (await Task.get('t')).deleted_at == deleted_at
    sync(home, peer)
    assert home.one('SELECT deleted_at FROM tasks WHERE id = ?', 't')[0] == deleted_at


async def test_remote_delete_preserves_a_preinsert_reservation_even_after_sync_stops(pair):
    from odbms import DBMS

    home, peer = pair
    home.run("INSERT INTO tasks (id, title, description, owner_id, status) VALUES (?, ?, ?, ?, ?)",
             'reserved', 'Watch task', 'Check a feed', home.owner, 'pending')
    sync(home, peer)
    await DBMS.initialize_async('sqlite', database=str(peer.path))
    repo = RunRepository()
    await repo._reserve_head('reserved', 'unpublished')
    deleted_at = '2030-01-01 08:00:00'
    home.run('UPDATE tasks SET deleted_at = ? WHERE id = ?', deleted_at, 'reserved')
    sync(home, peer)

    assert (await TaskRunHead.get('reserved')).active_run_id == 'unpublished'
    assert not (await Task.get('reserved')).deleted_at
    peer.engine.teardown()
    await repo._restore_head_after_failed_create('reserved', 'unpublished', None)
    assert (await Task.get('reserved')).deleted_at == deleted_at
