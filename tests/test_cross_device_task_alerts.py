# ruff: noqa: F811 - pytest injects the imported device/db fixtures by name.
"""Cross-device task failure alerts and synced last-run outcome metadata."""
from __future__ import annotations

import time
import uuid
from datetime import datetime
from types import SimpleNamespace

import pytest
from test_device_homes import _group
from test_device_sync import pair, sync, template  # noqa: F401 - fixtures

from cognitrix.assistant import signals
from cognitrix.devices import homes
from cognitrix.devices import service as service_module
from cognitrix.tasks.base import Task, TaskStatus
from cognitrix.tasks.completion import project_task_status, reconcile_terminal_task_statuses
from cognitrix.tasks.orchestrator import _set_task_status
from cognitrix.tasks.run import RUN_TIMESTAMP_FORMAT, TaskRun, TaskRunHead, TaskRunStatus


def _failed_run(task_id: str, run_id: str, at: str, error: str = 'Authentication required') -> TaskRun:
    return TaskRun(
        _id=run_id,
        task_id=task_id,
        status=TaskRunStatus.FAILED,
        queued_at=at,
        started_at=at,
        completed_at=at,
        error=error,
    )


def _mock_tasks_and_runs(monkeypatch, tasks: list[Task], runs_by_task: dict[str, list[TaskRun]]):
    async def find_tasks(_query):
        return tasks

    async def find_runs(query):
        return runs_by_task.get(str(query.get('task_id')), [])

    monkeypatch.setattr(Task, 'find', staticmethod(find_tasks))
    monkeypatch.setattr(TaskRun, 'find', staticmethod(find_runs))


@pytest.mark.asyncio
async def test_non_home_device_suppresses_stale_local_failures_when_home_is_online(monkeypatch):
    """Mixed-version safe: even before the home device syncs last_run_*, an online
    home device suppresses stale fallback failures on a non-home device."""
    _group(monkeypatch, 'pc', online=['vps'])
    task = Task(
        _id='t-1',
        owner_id='user',
        title="Assistant's own time (daily)",
        description='Run daily brief',
        home_device='vps',
        schedule_enabled=True,
    )
    runs = [
        _failed_run('t-1', 'r-1', '2026-12-23 04:05:00'),
        _failed_run('t-1', 'r-2', '2026-12-24 04:05:00'),
    ]
    _mock_tasks_and_runs(monkeypatch, [task], {'t-1': runs})

    items = await signals._tasks('user', datetime.now())
    assert not any(i.kind == 'failing' for i in items)


@pytest.mark.asyncio
async def test_non_home_device_suppresses_stale_failures_when_newer_synced_success_exists(monkeypatch):
    """Even if the home device is currently offline, a newer synced completion clears
    stale local fallback failures."""
    now = time.time()
    _group(monkeypatch, 'pc', seen={'vps': now - 3600})
    task = Task(
        _id='t-2',
        owner_id='user',
        title='Stock Watchlist Post-Close Recap',
        description='Recap watchlist',
        home_device='vps',
        schedule_enabled=True,
        last_run_status='completed',
        last_run_at='2026-12-26 21:05:00',
        last_run_device='vps',
    )
    runs = [
        _failed_run('t-2', 'r-1', '2026-12-23 21:05:00'),
        _failed_run('t-2', 'r-2', '2026-12-24 21:05:00'),
    ]
    _mock_tasks_and_runs(monkeypatch, [task], {'t-2': runs})

    items = await signals._tasks('user', datetime.now())
    assert not any(i.kind == 'failing' for i in items)


@pytest.mark.asyncio
async def test_non_home_device_alerts_when_home_is_offline_and_failures_are_newer(monkeypatch):
    """If the home device is offline and this device took over and failed AFTER the
    last synced success, the alert still surfaces until home returns or succeeds."""
    now = time.time()
    _group(monkeypatch, 'pc', seen={'vps': now - 3600})
    task = Task(
        _id='t-3',
        owner_id='user',
        title='Daily digest',
        description='Digest',
        home_device='vps',
        schedule_enabled=True,
        last_run_status='completed',
        last_run_at='2026-12-25 04:05:00',
        last_run_device='vps',
    )
    runs = [
        _failed_run('t-3', 'r-1', '2026-12-26 04:05:00'),
        _failed_run('t-3', 'r-2', '2026-12-27 04:05:00'),
    ]
    _mock_tasks_and_runs(monkeypatch, [task], {'t-3': runs})

    items = await signals._tasks('user', datetime.now())
    failing = [i for i in items if i.kind == 'failing']
    assert len(failing) == 1
    assert 'failed 2 times in a row' in failing[0].title


@pytest.mark.asyncio
async def test_genuine_repeated_failures_on_home_device_still_alert(monkeypatch):
    _group(monkeypatch, 'vps', online=['pc'])
    task = Task(
        _id='t-home',
        owner_id='user',
        title='Morning brief',
        description='Brief',
        home_device='vps',
        schedule_enabled=True,
        last_run_status='failed',
        last_run_at='2026-12-27 04:05:00',
        last_run_device='vps',
    )
    runs = [
        _failed_run('t-home', 'r-1', '2026-12-26 04:05:00', error='Timeout'),
        _failed_run('t-home', 'r-2', '2026-12-27 04:05:00', error='Timeout'),
    ]
    _mock_tasks_and_runs(monkeypatch, [task], {'t-home': runs})

    items = await signals._tasks('user', datetime.now())
    failing = [i for i in items if i.kind == 'failing']
    assert len(failing) == 1
    assert failing[0].key == 'failing:t-home:r-2'
    assert failing[0].detail == 'Timeout'


@pytest.mark.asyncio
async def test_single_device_install_still_alerts_on_repeated_failures(monkeypatch):
    monkeypatch.setattr(service_module, '_service', None)
    task = Task(
        _id='t-solo',
        owner_id='user',
        title='Backup job',
        description='Run backup',
        schedule_enabled=True,
    )
    runs = [
        _failed_run('t-solo', 'r-1', '2026-12-26 02:00:00', error='Disk full'),
        _failed_run('t-solo', 'r-2', '2026-12-27 02:00:00', error='Disk full'),
    ]
    _mock_tasks_and_runs(monkeypatch, [task], {'t-solo': runs})

    items = await signals._tasks('user', datetime.now())
    failing = [i for i in items if i.kind == 'failing']
    assert len(failing) == 1
    assert 'Backup job' in failing[0].title


@pytest.mark.asyncio
async def test_task_projection_uses_newer_synced_outcome_over_stale_local_failure(monkeypatch):
    import cognitrix.api.routes.tasks as routes

    async def no_head(_task_id):
        return None

    monkeypatch.setattr(TaskRunHead, 'get', staticmethod(no_head))

    stale_fail = _failed_run('t-sync', 'r-old', '2026-12-24 04:05:00')
    task = Task(
        _id='t-sync',
        title='Synced task',
        description='Work',
        status=TaskStatus.FAILED,
        last_run_status='completed',
        last_run_at='2026-12-26 04:05:00',
        last_run_device='vps',
    )

    async def find_runs(_query):
        return [stale_fail]

    monkeypatch.setattr(TaskRun, 'find', staticmethod(find_runs))

    projected = await routes._task_projection(task)
    assert projected['status'] == TaskStatus.COMPLETED
    assert projected['run_status'] == TaskRunStatus.COMPLETED
    assert projected['run_completed_at'] == '2026-12-26 04:05:00'
    assert projected['run_id'] is None

    # A locally active run still takes precedence over synced terminal metadata.
    active = TaskRun(
        _id='r-active',
        task_id='t-sync',
        status=TaskRunStatus.RUNNING,
        started_at='2026-12-27 05:00:00',
    )

    async def find_active(_query):
        return [stale_fail, active]

    monkeypatch.setattr(TaskRun, 'find', staticmethod(find_active))
    projected_active = await routes._task_projection(task)
    assert projected_active['status'] == TaskStatus.IN_PROGRESS
    assert projected_active['run_id'] == 'r-active'


@pytest.mark.asyncio
async def test_reconcile_and_project_do_not_overwrite_newer_synced_outcome(monkeypatch):
    head = TaskRunHead(_id='t-rec', task_id='t-rec', latest_run_id='r-stale')
    stale_run = _failed_run('t-rec', 'r-stale', '2026-12-24 04:05:00')
    task = Task(
        _id='t-rec',
        title='Synced task',
        description='Work',
        status=TaskStatus.COMPLETED,
        last_run_status='completed',
        last_run_at='2026-12-26 04:05:00',
        last_run_device='vps',
    )
    writes = []

    async def all_heads():
        return [head]

    async def get_task(_task_id):
        return task

    async def update_task(query, values):
        writes.append((query, values))
        return 1

    monkeypatch.setattr(TaskRunHead, 'all', staticmethod(all_heads))
    monkeypatch.setattr(Task, 'get', staticmethod(get_task))
    monkeypatch.setattr(Task, 'update_one', staticmethod(update_task))

    class Repo:
        async def latest_run(self, _task_id):
            return stale_run

    repaired = await reconcile_terminal_task_statuses(repository=Repo())
    assert repaired == []
    assert writes == []

    status = await project_task_status('t-rec', repository=Repo())
    assert status == TaskStatus.COMPLETED
    assert writes == []


@pytest.mark.asyncio
async def test_set_task_status_writes_formatted_last_run_fields(monkeypatch):
    _group(monkeypatch, 'vps', online=['pc'])
    task = Task(_id='t-upd', owner_id='user', title='Job', description='Work')
    writes = []

    async def update_one(query, values):
        writes.append((query, values))
        return 1

    monkeypatch.setattr(Task, 'update_one', staticmethod(update_one))

    await _set_task_status(task, TaskStatus.COMPLETED)
    assert len(writes) == 1
    query, values = writes[0]
    assert query == {'id': 't-upd'}
    assert values['status'] == 'completed'
    assert values['last_run_status'] == 'completed'
    assert values['last_run_device'] == 'vps'
    # Formatted strictly as '%Y-%m-%d %H:%M:%S' for odbms/SQLite compatibility.
    datetime.strptime(values['last_run_at'], RUN_TIMESTAMP_FORMAT)


@pytest.mark.sqlite_only
def test_last_run_outcome_syncs_atomically_and_clears_stale_local_failed_status(pair):
    a, b = pair
    task_id = str(uuid.uuid4())
    a.run(
        'INSERT INTO tasks (id, title, description, owner_id, status) VALUES (?, ?, ?, ?, ?)',
        task_id, 'Daily recap', 'Recap', a.owner, 'pending',
    )
    sync(a, b)

    # Simulate peer B failing locally during a fallback run.
    b.run(
        "UPDATE tasks SET status='failed', last_run_status='failed', "
        "last_run_at='2026-12-24 21:05:00', last_run_device='bbbb' WHERE id=?",
        task_id,
    )
    sync(b, a)
    assert a.one('SELECT last_run_status FROM tasks WHERE id=?', task_id)[0] == 'failed'

    # Home device A runs cleanly later and syncs back to peer B.
    a.run(
        "UPDATE tasks SET status='completed', last_run_status='completed', "
        "last_run_at='2026-12-26 21:05:00', last_run_device='aaaa' WHERE id=?",
        task_id,
    )
    sync(a, b)
    row_b = b.one('SELECT status, last_run_status, last_run_at, last_run_device FROM tasks WHERE id=?', task_id)
    assert row_b[:] == ('completed', 'completed', '2026-12-26 21:05:00', 'aaaa')

    # Local in_progress status on peer B is never clobbered by an incoming terminal update.
    b.run("UPDATE tasks SET status='in_progress' WHERE id=?", task_id)
    a.run(
        "UPDATE tasks SET last_run_status='completed', last_run_at='2026-12-27 21:05:00', "
        "last_run_device='aaaa' WHERE id=?",
        task_id,
    )
    sync(a, b)
    assert b.one('SELECT status, last_run_at FROM tasks WHERE id=?', task_id)[:] == (
        'in_progress', '2026-12-27 21:05:00',
    )


@pytest.mark.sqlite_only
def test_mixed_version_peer_without_last_run_columns_ignores_new_fields(pair):
    """An older peer (v0.7.36/v0.7.37) without last_run_* columns still applies
    sync entries containing last_run_* cleanly without raising."""
    a, b = pair
    # Simulate an older peer DB on B that does not yet have last_run_* columns.
    b_cols = [r[1] for r in b.db.execute('PRAGMA table_info(tasks)')]
    for col in ('last_run_status', 'last_run_at', 'last_run_device'):
        if col in b_cols:
            b.db.execute(f'ALTER TABLE tasks DROP COLUMN {col}')
    b.db.commit()
    b.engine._columns.pop('tasks', None)

    task_id = str(uuid.uuid4())
    a.run(
        "INSERT INTO tasks (id, title, description, owner_id, last_run_status, last_run_at, last_run_device) "
        "VALUES (?, 'Legacy safe', 'Desc', ?, 'completed', '2026-12-26 10:00:00', 'aaaa')",
        task_id, a.owner,
    )
    sync(a, b)
    assert b.one('SELECT title, status FROM tasks WHERE id=?', task_id)[:] == ('Legacy safe', 'pending')


def test_home_online_helper_edge_cases(monkeypatch):
    monkeypatch.setattr(service_module, '_service', None)
    assert homes.home_online(SimpleNamespace(home_device='vps', owner_id='user')) is False

    now = time.time()
    _group(monkeypatch, 'pc', online=['vps'])
    assert homes.home_online(SimpleNamespace(home_device='vps', owner_id='user'), now=now) is True
    assert homes.home_online(SimpleNamespace(home_device='pc', owner_id='user'), now=now) is False
    assert homes.home_online(SimpleNamespace(home_device='departed', owner_id='user'), now=now) is False
    assert homes.home_online(SimpleNamespace(home_device='vps', owner_id='other-user'), now=now) is False
