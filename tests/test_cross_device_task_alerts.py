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


def _failed_run(
    task_id: str,
    run_id: str,
    at: str,
    error: str = 'Authentication required',
    *,
    trigger_kind: str | None = None,
    actor_key: str | None = None,
    trigger_event_id: str | None = None,
) -> TaskRun:
    return TaskRun(
        _id=run_id,
        task_id=task_id,
        status=TaskRunStatus.FAILED,
        queued_at=at,
        started_at=at,
        completed_at=at,
        error=error,
        trigger_kind=trigger_kind,
        actor_key=actor_key,
        trigger_event_id=trigger_event_id,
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
        last_run_status='failed',
        last_run_at='2026-12-24 04:05:00',
        last_run_device='pc',
    )
    runs = [
        _failed_run('t-1', 'r-1', '2026-12-23 04:05:00', trigger_kind='schedule', actor_key='scheduler'),
        _failed_run('t-1', 'r-2', '2026-12-24 04:05:00', trigger_kind='schedule', actor_key='scheduler'),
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


# --- Codex + Audit regression tests ------------------------------------------

@pytest.mark.asyncio
async def test_set_task_status_uses_completed_at_and_respects_newer_synced_outcome(monkeypatch):
    """Codex P2 + High #3: _set_task_status stamps run_rec.completed_at (not utc_now)
    and refuses to overwrite a newer synced outcome."""
    _group(monkeypatch, 'pc', online=['vps'])
    writes = []

    async def update_one(query, values):
        writes.append((query, values))
        return 1

    task = Task(_id='t-comp', owner_id='user', title='Job', description='Work')

    async def get_same(_tid):
        return task

    monkeypatch.setattr(Task, 'update_one', staticmethod(update_one))
    monkeypatch.setattr(Task, 'get', staticmethod(get_same))

    await _set_task_status(task, TaskStatus.COMPLETED, completed_at='2026-12-26 12:34:56')
    assert len(writes) == 1
    assert writes[0][1]['last_run_at'] == '2026-12-26 12:34:56'
    assert writes[0][1]['last_run_status'] == 'completed'
    assert writes[0][1]['last_run_device'] == 'pc'

    # If the DB row already has a newer synced completion from vps, an older local
    # failure must not clobber last_run_* or regress status to failed.
    writes.clear()
    fresh = Task(
        _id='t-comp',
        owner_id='user',
        title='Job',
        description='Work',
        status=TaskStatus.IN_PROGRESS,
        last_run_status='completed',
        last_run_at='2026-12-26 15:00:00',
        last_run_device='vps',
    )

    async def get_fresh(_tid):
        return fresh

    monkeypatch.setattr(Task, 'get', staticmethod(get_fresh))
    await _set_task_status(task, TaskStatus.FAILED, completed_at='2026-12-26 14:59:55')
    assert len(writes) == 1
    assert writes[0][1] == {'status': 'completed'}


@pytest.mark.asyncio
async def test_routes_ignore_synced_override_for_same_device_local_run(monkeypatch):
    """Codex P2 + High #3: _synced_run_projection, _automation_summary, and
    agent_overview keep the local run (preserving run_id/result/trigger_kind) when
    last_run_device matches this device and a local run exists."""
    import cognitrix.api.routes.agents as agents_routes
    import cognitrix.api.routes.automations as auto_routes
    import cognitrix.api.routes.tasks as task_routes
    from cognitrix.tasks.automation import TriggerEvent
    from cognitrix.tasks.repository import RunRepository
    from cognitrix.tasks.run import run_acl_snapshot

    _group(monkeypatch, 'pc', online=['vps'])
    local_run = TaskRun(
        _id='run-local-1',
        task_id='t-same',
        status=TaskRunStatus.COMPLETED,
        trigger_kind='schedule',
        queued_at='2026-12-26 10:00:00',
        started_at='2026-12-26 10:00:01',
        completed_at='2026-12-26 10:00:05',
        result='Local run output',
        requested_by='user',
        **run_acl_snapshot(team_id=None, agent_ids=['ag-1']),
    )
    # Suppose last_run_at is 1 second later than completed_at on the same device.
    task = Task(
        _id='t-same',
        owner_id='user',
        title='Local task',
        description='Work',
        assigned_agents=['ag-1'],
        status=TaskStatus.COMPLETED,
        last_run_status='completed',
        last_run_at='2026-12-26 10:00:06',
        last_run_device='pc',
    )

    # 1) _synced_run_projection
    assert task_routes._synced_run_projection(task, local_run, {}) is None

    # 2) _automation_summary
    async def latest_run(_self, _tid):
        return local_run

    async def no_events(_q):
        return []

    async def not_admin(_user):
        return False

    monkeypatch.setattr(RunRepository, 'latest_run', latest_run)
    monkeypatch.setattr(TriggerEvent, 'find', staticmethod(no_events))
    monkeypatch.setattr('cognitrix.agents.access.is_admin', not_admin)
    ctx = SimpleNamespace(
        user=SimpleNamespace(id='user'),
        api_key=None,
        team_allowed=lambda _id: True,
        agent_allowed=lambda _id: True,
    )
    summary = await auto_routes._automation_summary(task, [], ctx)
    assert summary['last_run']['id'] == 'run-local-1'
    assert summary['last_run']['trigger_kind'] == 'schedule'
    assert summary['last_run']['result'] == 'Local run output'

    # 3) agent_overview
    from cognitrix.sessions.base import Session
    from cognitrix.tasks import approvals
    from cognitrix.teams.base import Team

    async def fake_visible_agent(_aid, _ctx):
        return SimpleNamespace(id='ag-1', name='Bot')

    async def fake_all_tasks():
        return [task]

    async def fake_find_runs(_q):
        return [local_run]

    async def fake_empty(*_a, **_kw):
        return []

    monkeypatch.setattr(agents_routes, '_visible_agent_or_404', fake_visible_agent)
    monkeypatch.setattr(Session, 'find', staticmethod(fake_empty))
    monkeypatch.setattr(Task, 'all', staticmethod(fake_all_tasks))
    monkeypatch.setattr(TaskRun, 'find', staticmethod(fake_find_runs))
    monkeypatch.setattr(approvals.TaskApproval, 'find', staticmethod(fake_empty))
    monkeypatch.setattr(Team, 'all', staticmethod(fake_empty))
    monkeypatch.setattr('cognitrix.agents.access.visible_agents', fake_empty)

    overview = await agents_routes.agent_overview('ag-1', ctx)
    assert overview['tasks'][0]['last_run_at'] == '2026-12-26 10:00:05'
    assert overview['tasks'][0]['last_run_status'] == 'completed'


def test_signals_utc_at_preserves_iso_offsets_and_local_created_at_converts_to_utc(monkeypatch):
    """High #5: signals._utc_at() converts explicit ISO timezone offsets to UTC
    instead of slicing [:19], and run_utc_timestamp converts naive-local created_at."""
    from datetime import UTC
    from cognitrix.tasks.run import run_utc_timestamp

    assert signals._utc_at('2026-12-27T12:00:00+02:00') == datetime(2026, 12, 27, 10, 0, 0, tzinfo=UTC)
    assert signals._utc_at('2026-12-27T05:00:00-05:00') == datetime(2026, 12, 27, 10, 0, 0, tzinfo=UTC)
    assert signals._utc_at('2026-12-27T10:00:00Z') == datetime(2026, 12, 27, 10, 0, 0, tzinfo=UTC)

    # Synced completion at 12:00+05:00 (= 07:00 UTC) is OLDER than local failure at 09:00 UTC,
    # so it must NOT suppress the alert!
    now = time.time()
    _group(monkeypatch, 'pc', seen={'vps': now - 3600})
    task = Task(
        _id='t-tz',
        owner_id='user',
        title='TZ task',
        description='Work',
        home_device='vps',
        schedule_enabled=True,
        last_run_status='completed',
        last_run_at='2026-12-27T12:00:00+05:00',
        last_run_device='vps',
    )
    local_fail = _failed_run('t-tz', 'r-tz', '2026-12-27 09:00:00')
    assert signals._stale_local_failure(task, local_fail) is False

    # run_utc_timestamp prefers completed_at/started_at/queued_at and converts aware/naive created_at.
    run_with_offset = SimpleNamespace(
        completed_at=None, started_at=None, queued_at=None, created_at='2026-12-27T14:30:00+02:00',
    )
    assert run_utc_timestamp(run_with_offset) == '2026-12-27 12:30:00'
    run_with_completed = SimpleNamespace(
        completed_at='2026-12-27 11:00:00', started_at=None, queued_at=None, created_at='2026-12-27 23:00:00',
    )
    assert run_utc_timestamp(run_with_completed) == '2026-12-27 11:00:00'


@pytest.mark.asyncio
async def test_stale_local_failure_does_not_suppress_local_authority_or_fresh_local_failure(monkeypatch):
    """High #6: home_online(task) only suppresses local failures when the task
    delegates scheduled execution to its remote home AND the latest synced outcome
    is not a fresh local failure."""
    _group(monkeypatch, 'pc', online=['vps'])
    runs = [
        _failed_run('t-auth', 'r-1', '2026-12-26 04:05:00', error='Key error'),
        _failed_run('t-auth', 'r-2', '2026-12-27 04:05:00', error='Key error'),
    ]

    # 1) Local API-key schedule runs on pc (per homes.py), so must alert even when vps is online.
    local_key_task = Task(
        _id='t-auth',
        owner_id='user',
        title='API-key scheduled task',
        description='Work',
        home_device='vps',
        schedule_enabled=True,
        schedule_authority_kind='api_key',
        schedule_authority_id='local-key-1',
    )
    _mock_tasks_and_runs(monkeypatch, [local_key_task], {'t-auth': runs})
    items = await signals._tasks('user', datetime.now())
    assert len([i for i in items if i.kind == 'failing']) == 1

    # 2) Foreign API-key schedule runs on vps, so IS suppressed when vps is online.
    foreign_key_task = Task(
        _id='t-auth',
        owner_id='user',
        title='Foreign API-key scheduled task',
        description='Work',
        home_device='vps',
        schedule_enabled=True,
        schedule_authority_kind='api_key',
        schedule_authority_id='@device:vps:key-1',
    )
    _mock_tasks_and_runs(monkeypatch, [foreign_key_task], {'t-auth': runs})
    items = await signals._tasks('user', datetime.now())
    assert not any(i.kind == 'failing' for i in items)

    # 3) Local non-owner JWT schedule runs on pc -> must alert.
    local_jwt_task = Task(
        _id='t-auth',
        owner_id='user',
        title='Other-user JWT task',
        description='Work',
        home_device='vps',
        schedule_enabled=True,
        schedule_authority_kind='jwt',
        schedule_requested_by='other-local-user',
    )
    _mock_tasks_and_runs(monkeypatch, [local_jwt_task], {'t-auth': runs})
    items = await signals._tasks('user', datetime.now())
    assert len([i for i in items if i.kind == 'failing']) == 1

    # 4) Explicit local manual run failure on a scheduled task -> must alert even when vps is online!
    fresh_local_fail_task = Task(
        _id='t-auth',
        owner_id='user',
        title='Fresh local manual failure task',
        description='Work',
        home_device='vps',
        schedule_enabled=True,
        last_run_status='failed',
        last_run_at='2026-12-27 04:05:00',
        last_run_device='pc',
    )
    manual_runs = [
        _failed_run('t-auth', 'r-m1', '2026-12-26 04:05:00', error='Key error', trigger_kind='manual'),
        _failed_run('t-auth', 'r-m2', '2026-12-27 04:05:00', error='Key error', trigger_kind='manual'),
    ]
    _mock_tasks_and_runs(monkeypatch, [fresh_local_fail_task], {'t-auth': manual_runs})
    items = await signals._tasks('user', datetime.now())
    assert len([i for i in items if i.kind == 'failing']) == 1

    # 5) Unscheduled manual task failing locally -> must alert even when vps is online.
    manual_task = Task(
        _id='t-auth',
        owner_id='user',
        title='Manual task',
        description='Work',
        home_device='vps',
        schedule_enabled=False,
    )
    _mock_tasks_and_runs(monkeypatch, [manual_task], {'t-auth': runs})
    items = await signals._tasks('user', datetime.now())
    assert len([i for i in items if i.kind == 'failing']) == 1


@pytest.mark.asyncio
async def test_completion_clears_stuck_in_progress_when_synced_outcome_supersedes(monkeypatch):
    """Medium #7: Under clock skew, when a newer synced outcome supersedes an older
    local terminal run while Task.status is still in_progress, completion writes
    only {'status': synced_status} without touching last_run_*."""
    head = TaskRunHead(_id='t-skew', task_id='t-skew', latest_run_id='r-skew')
    local_run = _failed_run('t-skew', 'r-skew', '2026-12-26 10:00:00')
    task = Task(
        _id='t-skew',
        title='Skewed task',
        description='Work',
        status=TaskStatus.IN_PROGRESS,
        last_run_status='completed',
        last_run_at='2026-12-26 10:00:05',
        last_run_device='vps',
    )
    writes = []

    async def all_heads():
        return [head]

    async def get_task(_tid):
        return task

    async def update_task(query, values):
        writes.append((query, values))
        if 'status' in values:
            task.status = TaskStatus(values['status'])
        return 1

    monkeypatch.setattr(TaskRunHead, 'all', staticmethod(all_heads))
    monkeypatch.setattr(Task, 'get', staticmethod(get_task))
    monkeypatch.setattr(Task, 'update_one', staticmethod(update_task))

    class Repo:
        async def latest_run(self, _tid):
            return local_run

    repaired = await reconcile_terminal_task_statuses(repository=Repo())
    assert repaired == ['t-skew']
    assert writes == [({'id': 't-skew'}, {'status': 'completed'})]
    assert task.last_run_at == '2026-12-26 10:00:05'
    assert task.last_run_device == 'vps'


@pytest.mark.sqlite_only
def test_sync_drops_older_or_empty_last_run_despite_higher_hlc(pair):
    """Medium #8: An incoming sync entry with a higher HLC but an older (or empty)
    last_run_at must not regress existing last_run_* or task status."""
    a, b = pair
    task_id = str(uuid.uuid4())
    a.run(
        "INSERT INTO tasks (id, title, description, owner_id, status, last_run_status, last_run_at, last_run_device) "
        "VALUES (?, 'Skew sync', 'Desc', ?, 'completed', 'completed', '2026-12-27 10:00:00', 'aaaa')",
        task_id, a.owner,
    )
    sync(a, b)

    # Peer B writes an OLDER timestamp later (so it gets a strictly higher HLC stamp).
    b.run(
        "UPDATE tasks SET status='failed', last_run_status='failed', "
        "last_run_at='2026-12-26 10:00:00', last_run_device='bbbb' WHERE id=?",
        task_id,
    )
    sync(b, a)
    assert a.one('SELECT status, last_run_status, last_run_at, last_run_device FROM tasks WHERE id=?', task_id)[:] == (
        'completed', 'completed', '2026-12-27 10:00:00', 'aaaa',
    )

    # Peer B writes an empty last_run_at with a higher HLC stamp -> also rejected on A.
    b.run(
        "UPDATE tasks SET last_run_status='failed', last_run_at='', last_run_device='bbbb' WHERE id=?",
        task_id,
    )
    sync(b, a)
    assert a.one('SELECT status, last_run_status, last_run_at, last_run_device FROM tasks WHERE id=?', task_id)[:] == (
        'completed', 'completed', '2026-12-27 10:00:00', 'aaaa',
    )

    # Peer B writes an ISO-offset timestamp that is earlier in UTC (11:00+02:00 == 09:00 UTC < 10:00 UTC).
    b.run(
        "UPDATE tasks SET last_run_status='failed', last_run_at='2026-12-27T11:00:00+02:00', "
        "last_run_device='bbbb' WHERE id=?",
        task_id,
    )
    sync(b, a)
    assert a.one('SELECT status, last_run_status, last_run_at, last_run_device FROM tasks WHERE id=?', task_id)[:] == (
        'completed', 'completed', '2026-12-27 10:00:00', 'aaaa',
    )


@pytest.mark.asyncio
async def test_shared_task_and_acl_hidden_runs_do_not_leak_via_last_run_fallback(monkeypatch):
    """Medium #9: On shared tasks (owner_id is None), non-admins must not see
    task.last_run_* fallback; and when local runs exist but are hidden by ACL,
    synced last_run_* must not be projected either."""
    import cognitrix.api.routes.agents as agents_routes
    import cognitrix.api.routes.automations as auto_routes
    from cognitrix.sessions.base import Session
    from cognitrix.tasks import approvals
    from cognitrix.tasks.automation import TriggerEvent
    from cognitrix.tasks.repository import RunRepository
    from cognitrix.tasks.run import run_acl_snapshot
    from cognitrix.teams.base import Team

    shared_task = Task(
        _id='t-shared',
        owner_id=None,
        title='Shared automation',
        description='Work',
        assigned_agents=['ag-1'],
        status=TaskStatus.COMPLETED,
        last_run_status='completed',
        last_run_at='2026-12-26 10:00:00',
        last_run_device='vps',
    )
    hidden_run = TaskRun(
        _id='r-other',
        task_id='t-shared',
        status=TaskRunStatus.COMPLETED,
        completed_at='2026-12-26 10:00:00',
        requested_by='other-user',
        **run_acl_snapshot(team_id=None, agent_ids=['ag-1']),
    )

    async def no_events(_q):
        return []

    async def fake_visible_agent(_aid, _ctx):
        return SimpleNamespace(id='ag-1', name='Bot')

    async def fake_empty(*_a, **_kw):
        return []

    monkeypatch.setattr(TriggerEvent, 'find', staticmethod(no_events))
    monkeypatch.setattr(agents_routes, '_visible_agent_or_404', fake_visible_agent)
    monkeypatch.setattr(Session, 'find', staticmethod(fake_empty))
    monkeypatch.setattr(approvals.TaskApproval, 'find', staticmethod(fake_empty))
    monkeypatch.setattr(Team, 'all', staticmethod(fake_empty))
    monkeypatch.setattr('cognitrix.agents.access.visible_agents', fake_empty)

    # 1) Shared task with NO local runs: non-admin does NOT get last_run_* projection; admin DOES.
    async def no_latest(_self, _tid):
        return None

    async def all_shared():
        return [shared_task]

    monkeypatch.setattr(RunRepository, 'latest_run', no_latest)
    monkeypatch.setattr(Task, 'all', staticmethod(all_shared))
    monkeypatch.setattr(TaskRun, 'find', staticmethod(fake_empty))

    user_ctx = SimpleNamespace(
        user=SimpleNamespace(id='user-b'),
        api_key=None,
        team_allowed=lambda _id: True,
        agent_allowed=lambda _id: True,
    )

    async def is_not_admin(_u):
        return False

    monkeypatch.setattr('cognitrix.agents.access.is_admin', is_not_admin)
    monkeypatch.setattr('cognitrix.api.routes.tasks.is_admin', is_not_admin)
    auto_non_admin = await auto_routes._automation_summary(shared_task, [], user_ctx)
    assert auto_non_admin['last_run'] is None
    ov_non_admin = await agents_routes.agent_overview('ag-1', user_ctx)
    assert ov_non_admin['tasks'][0]['last_run_at'] is None
    assert ov_non_admin['tasks'][0]['last_run_status'] is None

    async def is_yes_admin(_u):
        return True

    monkeypatch.setattr('cognitrix.agents.access.is_admin', is_yes_admin)
    monkeypatch.setattr('cognitrix.api.routes.tasks.is_admin', is_yes_admin)
    auto_admin = await auto_routes._automation_summary(shared_task, [], user_ctx)
    assert auto_admin['last_run']['status'] == 'completed'
    ov_admin = await agents_routes.agent_overview('ag-1', user_ctx)
    assert ov_admin['tasks'][0]['last_run_status'] == 'completed'

    # 2) Owned task where a local run exists but is hidden by ACL (e.g. restricted API key) -> no fallback!
    owned_task = Task(
        _id='t-owned-acl',
        owner_id='user-b',
        title='Owned task',
        description='Work',
        assigned_agents=['ag-1'],
        status=TaskStatus.COMPLETED,
        last_run_status='completed',
        last_run_at='2026-12-26 10:00:00',
        last_run_device='vps',
    )
    restricted_ctx = SimpleNamespace(
        user=SimpleNamespace(id='user-b'),
        api_key=SimpleNamespace(id='k1'),
        team_allowed=lambda _id: True,
        agent_allowed=lambda _id: False,
    )

    async def hidden_latest(_self, _tid):
        return hidden_run

    async def all_owned():
        return [owned_task]

    async def find_hidden(_q):
        return [hidden_run]

    monkeypatch.setattr('cognitrix.agents.access.is_admin', is_not_admin)
    monkeypatch.setattr('cognitrix.api.routes.tasks.is_admin', is_not_admin)
    monkeypatch.setattr(RunRepository, 'latest_run', hidden_latest)
    monkeypatch.setattr(Task, 'all', staticmethod(all_owned))
    monkeypatch.setattr(TaskRun, 'find', staticmethod(find_hidden))

    auto_hidden = await auto_routes._automation_summary(owned_task, [], restricted_ctx)
    assert auto_hidden['last_run'] is None
    ov_hidden = await agents_routes.agent_overview('ag-1', restricted_ctx)
    assert ov_hidden['tasks'][0]['last_run_at'] is None
    assert ov_hidden['tasks'][0]['last_run_status'] is None


# --- PR #384 re-audit regression tests ---------------------------------------

@pytest.mark.asyncio
async def test_delegated_fallback_failures_suppressed_with_local_last_run_stamp_while_explicit_local_runs_alert(
    monkeypatch,
):
    """Re-audit Finding #1: When pc took over a scheduled/wake run while vps was
    offline and stamped last_run_device='pc', coming back online (even on a
    mixed-version vps or before vps's next scheduled run) must suppress delegated
    ('schedule', 'wake', legacy) failures while still alerting on explicit
    non-scheduled/manual/event/webhook local runs."""
    _group(monkeypatch, 'pc', online=['vps'])
    task = Task(
        _id='t-reaudit-1',
        owner_id='user',
        title='Daily brief',
        description='Run brief',
        home_device='vps',
        schedule_enabled=True,
        last_run_status='failed',
        last_run_at='2026-12-27 04:05:00',
        last_run_device='pc',
    )

    # Delegated scheduled, wake, and legacy scheduler rows are suppressed once vps is online.
    for kwargs in (
        {'trigger_kind': 'schedule', 'actor_key': 'scheduler'},
        {'trigger_kind': 'wake', 'actor_key': 'scheduler'},
        {'trigger_kind': None, 'actor_key': 'scheduler'},
        {'trigger_kind': None, 'actor_key': None},
    ):
        runs = [
            _failed_run('t-reaudit-1', 'r-1', '2026-12-26 04:05:00', **kwargs),
            _failed_run('t-reaudit-1', 'r-2', '2026-12-27 04:05:00', **kwargs),
        ]
        _mock_tasks_and_runs(monkeypatch, [task], {'t-reaudit-1': runs})
        items = await signals._tasks('user', datetime.now())
        assert not any(i.kind == 'failing' for i in items), f'should suppress {kwargs}'

    # Explicit non-scheduled local runs (manual, webhook, agent, brief, UI/API start, trigger event)
    # still alert even while vps is online.
    for kwargs in (
        {'trigger_kind': 'manual', 'actor_key': 'jwt:user1'},
        {'trigger_kind': 'webhook', 'actor_key': 'scheduler'},
        {'trigger_kind': 'email', 'actor_key': 'scheduler'},
        {'trigger_kind': 'agent', 'actor_key': 'jwt:user1'},
        {'trigger_kind': 'brief', 'actor_key': 'jwt:user1'},
        {'trigger_kind': None, 'actor_key': 'jwt:user1'},
        {'trigger_kind': None, 'actor_key': 'api_key:key1'},
        {'trigger_kind': None, 'actor_key': 'scheduler', 'trigger_event_id': 'ev-1'},
    ):
        runs = [
            _failed_run('t-reaudit-1', 'r-1', '2026-12-26 04:05:00', **kwargs),
            _failed_run('t-reaudit-1', 'r-2', '2026-12-27 04:05:00', **kwargs),
        ]
        _mock_tasks_and_runs(monkeypatch, [task], {'t-reaudit-1': runs})
        items = await signals._tasks('user', datetime.now())
        failing = [i for i in items if i.kind == 'failing']
        assert len(failing) == 1, f'should alert for {kwargs}'


@pytest.mark.sqlite_only
def test_dropped_stale_or_empty_last_run_does_not_poison_syncstate_hlc(pair):
    """Re-audit Finding #3: Dropping a stale or empty LAST_RUN entry with a higher
    HLC (t3) must restore prior syncstate HLC (t1) so a genuinely newer entry at
    intermediate HLC (t2, t1 < t2 < t3) is still accepted and capture() does not
    spurious-dirty re-emit."""
    import json

    a, _b = pair
    task_id = str(uuid.uuid4())
    a.run(
        "INSERT INTO tasks (id, title, description, owner_id, status, last_run_status, last_run_at, last_run_device) "
        "VALUES (?, 'HLC guard', 'Desc', ?, 'completed', 'completed', '2026-12-27 10:00:00', 'aaaa')",
        task_id, a.owner,
    )
    initial_entries = a.engine.capture()
    assert initial_entries
    t1 = initial_entries[0]['h']
    # Build higher HLCs using engine's 13-digit ms + 5-digit counter + origin format: t1 < t2 < t3 < t4.
    ms = int(t1[:13])
    t2 = f'{ms + 1000:013d}00000cccc'
    t3 = f'{ms + 2000:013d}00000bbbb'
    t4 = f'{ms + 3000:013d}00000bbbb'

    def _state_fields():
        raw = a.one("SELECT fields FROM syncstate WHERE tbl='tasks' AND row_id=?", task_id)[0]
        return json.loads(raw)

    assert _state_fields()['last_run_at'][1] == t1

    # 1) Apply stale LAST_RUN from Device B at higher HLC t3 -> dropped, HLC stays t1, no dirty re-emit.
    stale_b = {
        'v': 1,
        'o': 'bbbb',
        's': 1,
        'h': t3,
        't': 'tasks',
        'r': task_id,
        'b': {
            'last_run_status': {'v': 'failed'},
            'last_run_at': {'v': '2026-12-26 10:00:00'},
            'last_run_device': {'v': 'bbbb'},
        },
    }
    a.engine.apply([stale_b])
    assert a.one('SELECT status, last_run_status, last_run_at, last_run_device FROM tasks WHERE id=?', task_id)[:] == (
        'completed', 'completed', '2026-12-27 10:00:00', 'aaaa',
    )
    assert _state_fields()['last_run_at'][1] == t1
    assert _state_fields()['last_run_status'][1] == t1
    assert _state_fields()['last_run_device'][1] == t1
    assert a.engine.capture() == []

    # 2) Apply genuinely newer LAST_RUN from Device C at intermediate HLC t2 (t1 < t2 < t3) -> ACCEPTED!
    newer_c = {
        'v': 1,
        'o': 'cccc',
        's': 1,
        'h': t2,
        't': 'tasks',
        'r': task_id,
        'b': {
            'last_run_status': {'v': 'failed'},
            'last_run_at': {'v': '2026-12-27 12:00:00'},
            'last_run_device': {'v': 'cccc'},
        },
    }
    a.engine.apply([newer_c])
    assert a.one('SELECT status, last_run_status, last_run_at, last_run_device FROM tasks WHERE id=?', task_id)[:] == (
        'failed', 'failed', '2026-12-27 12:00:00', 'cccc',
    )
    assert _state_fields()['last_run_at'][1] == t2
    assert a.engine.capture() == []

    # 3) Apply empty last_run_at at even higher HLC t4 -> dropped, HLC stays t2, no dirty re-emit.
    empty_b = {
        'v': 1,
        'o': 'bbbb',
        's': 2,
        'h': t4,
        't': 'tasks',
        'r': task_id,
        'b': {
            'last_run_status': {'v': 'completed'},
            'last_run_at': {'v': ''},
            'last_run_device': {'v': 'bbbb'},
        },
    }
    a.engine.apply([empty_b])
    assert a.one('SELECT status, last_run_status, last_run_at, last_run_device FROM tasks WHERE id=?', task_id)[:] == (
        'failed', 'failed', '2026-12-27 12:00:00', 'cccc',
    )
    assert _state_fields()['last_run_at'][1] == t2
    assert a.engine.capture() == []


@pytest.mark.asyncio
async def test_api_key_fails_closed_for_synced_last_run_with_no_local_runs(monkeypatch):
    """Re-audit Finding #4: When an owned task has 0 local TaskRun rows and only
    synced task.last_run_* metadata (which has no immutable ACL snapshot), API keys
    must fail closed across automations, agents, and tasks routes."""
    import cognitrix.api.routes.agents as agents_routes
    import cognitrix.api.routes.automations as auto_routes
    import cognitrix.api.routes.tasks as task_routes
    from cognitrix.sessions.base import Session
    from cognitrix.tasks import approvals
    from cognitrix.tasks.automation import TriggerEvent
    from cognitrix.tasks.repository import RunRepository
    from cognitrix.teams.base import Team

    owned_task = Task(
        _id='t-api-synced',
        owner_id='user-b',
        team_id='team-secret',
        title='Synced owned task',
        description='Work',
        assigned_agents=['ag-1'],
        status=TaskStatus.COMPLETED,
        last_run_status='completed',
        last_run_at='2026-12-26 10:00:00',
        last_run_device='vps',
    )

    async def no_latest(_self, _tid):
        return None

    async def no_rows(*_a, **_kw):
        return []

    async def all_owned():
        return [owned_task]

    async def fake_visible_agent(_aid, _ctx):
        return SimpleNamespace(id='ag-1', name='Bot')

    async def is_not_admin(_u):
        return False

    monkeypatch.setattr(RunRepository, 'latest_run', no_latest)
    monkeypatch.setattr(TriggerEvent, 'find', staticmethod(no_rows))
    monkeypatch.setattr(agents_routes, '_visible_agent_or_404', fake_visible_agent)
    monkeypatch.setattr(Session, 'find', staticmethod(no_rows))
    monkeypatch.setattr(Task, 'all', staticmethod(all_owned))
    monkeypatch.setattr(TaskRun, 'find', staticmethod(no_rows))
    monkeypatch.setattr(approvals.TaskApproval, 'find', staticmethod(no_rows))
    monkeypatch.setattr(Team, 'all', staticmethod(no_rows))
    monkeypatch.setattr('cognitrix.agents.access.visible_agents', no_rows)
    monkeypatch.setattr('cognitrix.agents.access.is_admin', is_not_admin)
    monkeypatch.setattr('cognitrix.api.routes.tasks.is_admin', is_not_admin)

    restricted_key_ctx = SimpleNamespace(
        user=SimpleNamespace(id='user-b'),
        api_key=SimpleNamespace(id='k-restricted'),
        team_allowed=lambda _id: False,
        agent_allowed=lambda _id: False,
    )
    broad_key_ctx = SimpleNamespace(
        user=SimpleNamespace(id='user-b'),
        api_key=SimpleNamespace(id='k-broad'),
        team_allowed=lambda _id: True,
        agent_allowed=lambda _id: True,
    )
    jwt_owner_ctx = SimpleNamespace(
        user=SimpleNamespace(id='user-b'),
        api_key=None,
        team_allowed=lambda _id: True,
        agent_allowed=lambda _id: True,
    )

    # Both restricted and broad API keys fail closed (no immutable ACL snapshot on last_run_*).
    for key_ctx in (restricted_key_ctx, broad_key_ctx):
        auto_out = await auto_routes._automation_summary(owned_task, [], key_ctx)
        assert auto_out['last_run'] is None

        ov_out = await agents_routes.agent_overview('ag-1', key_ctx)
        assert ov_out['tasks'][0]['last_run_at'] is None
        assert ov_out['tasks'][0]['last_run_status'] is None

        proj_out = await task_routes._task_projection(owned_task, key_ctx)
        assert proj_out['run_id'] is None
        assert proj_out['run_status'] is None
        assert proj_out['run_completed_at'] is None
        assert 'last_run_status' not in proj_out
        assert 'last_run_at' not in proj_out
        assert 'last_run_device' not in proj_out

    # JWT owner still gets the synced cross-device outcome across all three routes.
    auto_jwt = await auto_routes._automation_summary(owned_task, [], jwt_owner_ctx)
    assert auto_jwt['last_run']['status'] == 'completed'
    assert auto_jwt['last_run']['completed_at'] == '2026-12-26 10:00:00'

    ov_jwt = await agents_routes.agent_overview('ag-1', jwt_owner_ctx)
    assert ov_jwt['tasks'][0]['last_run_status'] == 'completed'
    assert ov_jwt['tasks'][0]['last_run_at'] == '2026-12-26 10:00:00'

    proj_jwt = await task_routes._task_projection(owned_task, jwt_owner_ctx)
    assert proj_jwt['run_status'] == TaskRunStatus.COMPLETED
    assert proj_jwt['run_completed_at'] == '2026-12-26 10:00:00'


@pytest.mark.sqlite_only
@pytest.mark.parametrize('delivery_order', ['a_then_b', 'b_then_a'])
def test_disconnected_last_run_converges_regardless_of_hlc_and_delivery_order(
    tmp_path, template, delivery_order,
):
    """Codex P2 (PR #384): When disconnected devices capture completions out of
    timestamp order (A: 12:01 at lower HLC; B: 12:00 at higher HLC), both peers
    must converge on A's newer completion in either delivery order while
    non-LAST_RUN columns keep pure HLC ordering."""
    import json
    from test_device_sync import Device

    work = tmp_path / delivery_order
    work.mkdir()
    a = Device(work, template, 'aaaa', 'user-a')
    b = Device(work, template, 'bbbb', 'user-b')

    task_id = str(uuid.uuid4())
    a.run(
        "INSERT INTO tasks (id, title, description, owner_id, status) VALUES (?, 'Initial', 'Desc', ?, 'pending')",
        task_id, a.owner,
    )
    sync(a, b)

    # Disconnected: A captures a newer completion (12:01) first (lower HLC).
    a.run(
        "UPDATE tasks SET title='Title A', status='completed', last_run_status='completed', "
        "last_run_at='2026-12-27 12:01:00', last_run_device='aaaa' WHERE id=?",
        task_id,
    )
    a_entries = a.engine.capture()
    assert len(a_entries) == 1

    # B captures an older delayed failure (12:00) later with a strictly higher HLC.
    time.sleep(0.005)
    b.run(
        "UPDATE tasks SET title='Title B', status='failed', last_run_status='failed', "
        "last_run_at='2026-12-27 12:00:00', last_run_device='bbbb' WHERE id=?",
        task_id,
    )
    b_entries = b.engine.capture()
    assert len(b_entries) == 1
    assert b_entries[0]['h'] > a_entries[0]['h']

    if delivery_order == 'a_then_b':
        a.engine.apply(b_entries)
        b.engine.apply(a_entries)
    else:
        b.engine.apply(a_entries)
        a.engine.apply(b_entries)

    expected = ('Title B', 'completed', 'completed', '2026-12-27 12:01:00', 'aaaa')
    for dev in (a, b):
        row = dev.one(
            'SELECT title, status, last_run_status, last_run_at, last_run_device FROM tasks WHERE id=?',
            task_id,
        )
        assert row[:] == expected
        fields = json.loads(
            dev.one("SELECT fields FROM syncstate WHERE tbl='tasks' AND row_id=?", task_id)[0]
        )
        for col in ('last_run_status', 'last_run_at', 'last_run_device'):
            assert fields[col][1] == a_entries[0]['h']
        assert dev.engine.capture() == []

    # Same-second tie breaks consistently by higher HLC on both devices.
    a.run(
        "UPDATE tasks SET status='completed', last_run_status='completed', "
        "last_run_at='2026-12-27 12:02:00', last_run_device='aaaa' WHERE id=?",
        task_id,
    )
    tie_a = a.engine.capture()
    time.sleep(0.005)
    b.run(
        "UPDATE tasks SET status='failed', last_run_status='failed', "
        "last_run_at='2026-12-27 12:02:00', last_run_device='bbbb' WHERE id=?",
        task_id,
    )
    tie_b = b.engine.capture()
    assert tie_b[0]['h'] > tie_a[0]['h']

    if delivery_order == 'a_then_b':
        a.engine.apply(tie_b)
        b.engine.apply(tie_a)
    else:
        b.engine.apply(tie_a)
        a.engine.apply(tie_b)

    for dev in (a, b):
        row = dev.one(
            'SELECT status, last_run_status, last_run_at, last_run_device FROM tasks WHERE id=?',
            task_id,
        )
        assert row[:] == ('failed', 'failed', '2026-12-27 12:02:00', 'bbbb')
        assert dev.engine.capture() == []


@pytest.mark.sqlite_only
def test_synclog_prune_and_compact_keep_winning_last_run_entry_with_lower_hlc(tmp_path, template):
    """Codex P2 (PR #384): _prune() and compact() must not drop an older-HLC
    LAST_RUN entry whose last_run_at is newer than an incoming higher-HLC entry,
    so a relay still delivers the winning completion to third peers; a truly
    newer completion prunes the superseded entry."""
    import json
    from test_device_sync import Device

    a = Device(tmp_path, template, 'aaaa', 'user-a')
    b = Device(tmp_path, template, 'bbbb', 'user-b')
    relay = Device(tmp_path, template, 'rrrr', 'user-r')
    late = Device(tmp_path, template, 'cccc', 'user-c')

    task_id = str(uuid.uuid4())
    a.run(
        "INSERT INTO tasks (id, title, description, owner_id, status) VALUES (?, 'Relayed', 'Desc', ?, 'pending')",
        task_id, a.owner,
    )
    sync(a, relay, b)

    # Disconnected: A completes at 12:01 (lower HLC), B captures delayed 12:00 failure (higher HLC).
    a.run(
        "UPDATE tasks SET status='completed', last_run_status='completed', "
        "last_run_at='2026-12-27 12:01:00', last_run_device='aaaa' WHERE id=?",
        task_id,
    )
    a_entries = a.engine.capture()
    assert len(a_entries) == 1

    time.sleep(0.005)
    b.run(
        "UPDATE tasks SET status='failed', last_run_status='failed', "
        "last_run_at='2026-12-27 12:00:00', last_run_device='bbbb' WHERE id=?",
        task_id,
    )
    b_entries = b.engine.capture()
    assert len(b_entries) == 1
    assert b_entries[0]['h'] > a_entries[0]['h']

    # Relay receives A's winning entry first, then B's higher-HLC losing entry.
    relay.engine.apply(a_entries)
    relay.engine.apply(b_entries)

    kept_a = relay.one(
        'SELECT body FROM synclog WHERE origin=? AND seq=?',
        a_entries[0]['o'], a_entries[0]['s'],
    )
    assert kept_a is not None
    kept_body = json.loads(kept_a[0])
    assert kept_body['last_run_status'] == {'v': 'completed'}
    assert kept_body['last_run_at'] == {'v': '2026-12-27 12:01:00'}
    assert kept_body['last_run_device'] == {'v': 'aaaa'}

    # Periodic compaction also preserves A's winning entry.
    relay.engine.compact()
    assert relay.one(
        'SELECT 1 FROM synclog WHERE origin=? AND seq=?',
        a_entries[0]['o'], a_entries[0]['s'],
    ) is not None

    # A late-joining peer syncing solely from relay converges to A's 12:01 success.
    sync(relay, late)
    assert late.one(
        'SELECT status, last_run_status, last_run_at, last_run_device FROM tasks WHERE id=?',
        task_id,
    )[:] == ('completed', 'completed', '2026-12-27 12:01:00', 'aaaa')

    # Once a genuinely newer completion arrives (12:05, higher HLC), _prune drops A's superseded entry.
    time.sleep(0.005)
    b.run(
        "UPDATE tasks SET status='completed', last_run_status='completed', "
        "last_run_at='2026-12-27 12:05:00', last_run_device='bbbb' WHERE id=?",
        task_id,
    )
    b_newer = b.engine.capture()
    assert len(b_newer) == 1
    relay.engine.apply(b_newer)
    assert relay.one(
        'SELECT 1 FROM synclog WHERE origin=? AND seq=?',
        a_entries[0]['o'], a_entries[0]['s'],
    ) is None


@pytest.mark.asyncio
async def test_same_second_remote_synced_winner_is_preserved_by_reconcile_and_project(monkeypatch):
    """A same-second HLC-winning outcome synced from another device must not be
    overwritten or republished by local recovery/projection."""
    _group(monkeypatch, 'pc', online=['vps'])
    same_ts = '2026-12-27 12:02:00'
    head = TaskRunHead(_id='t-tie-remote', task_id='t-tie-remote', latest_run_id='r-local-ok')
    local_run = TaskRun(
        _id='r-local-ok',
        task_id='t-tie-remote',
        status=TaskRunStatus.COMPLETED,
        queued_at=same_ts,
        started_at=same_ts,
        completed_at=same_ts,
    )
    task = Task(
        _id='t-tie-remote',
        owner_id='user',
        title='Same-second tie',
        description='Work',
        status=TaskStatus.IN_PROGRESS,
        last_run_status='failed',
        last_run_at=same_ts,
        last_run_device='vps',
    )
    writes: list[tuple[dict, dict]] = []

    async def all_heads():
        return [head]

    async def get_task(_tid):
        return task

    async def update_task(query, values):
        writes.append((query, dict(values)))
        if 'status' in values:
            task.status = TaskStatus(values['status'])
        if 'last_run_status' in values:
            task.last_run_status = values['last_run_status']
        if 'last_run_at' in values:
            task.last_run_at = values['last_run_at']
        if 'last_run_device' in values:
            task.last_run_device = values['last_run_device']
        return 1

    monkeypatch.setattr(TaskRunHead, 'all', staticmethod(all_heads))
    monkeypatch.setattr(Task, 'get', staticmethod(get_task))
    monkeypatch.setattr(Task, 'update_one', staticmethod(update_task))

    class Repo:
        async def latest_run(self, _tid):
            return local_run

    repaired = await reconcile_terminal_task_statuses(repository=Repo())
    assert repaired == ['t-tie-remote']
    assert writes == [({'id': 't-tie-remote'}, {'status': 'failed'})]
    assert task.status == TaskStatus.FAILED
    assert task.last_run_status == 'failed'
    assert task.last_run_at == same_ts
    assert task.last_run_device == 'vps'

    # Subsequent recovery and direct projection are no-ops (no oscillation/republish).
    writes.clear()
    assert await reconcile_terminal_task_statuses(repository=Repo()) == []
    assert await project_task_status('t-tie-remote', repository=Repo()) == TaskStatus.FAILED
    assert writes == []


@pytest.mark.asyncio
async def test_same_second_same_device_rerun_still_projects_local_outcome(monkeypatch):
    """A rerun finishing on the same device within the same second still projects
    its new terminal outcome (both in a device group and standalone)."""
    same_ts = '2026-12-27 12:02:00'

    # Paired same-device case: last_run_device matches current_device_id ('pc').
    _group(monkeypatch, 'pc', online=['vps'])
    head = TaskRunHead(_id='t-tie-local', task_id='t-tie-local', latest_run_id='r-local-rerun')
    local_rerun = TaskRun(
        _id='r-local-rerun',
        task_id='t-tie-local',
        status=TaskRunStatus.COMPLETED,
        queued_at=same_ts,
        started_at=same_ts,
        completed_at=same_ts,
    )
    task = Task(
        _id='t-tie-local',
        owner_id='user',
        title='Same-device rerun',
        description='Work',
        status=TaskStatus.FAILED,
        last_run_status='failed',
        last_run_at=same_ts,
        last_run_device='pc',
    )
    writes: list[tuple[dict, dict]] = []

    async def all_heads():
        return [head]

    async def get_task(_tid):
        return task

    async def update_task(query, values):
        writes.append((query, dict(values)))
        if 'status' in values:
            task.status = TaskStatus(values['status'])
        if 'last_run_status' in values:
            task.last_run_status = values['last_run_status']
        if 'last_run_at' in values:
            task.last_run_at = values['last_run_at']
        if 'last_run_device' in values:
            task.last_run_device = values['last_run_device']
        return 1

    monkeypatch.setattr(TaskRunHead, 'all', staticmethod(all_heads))
    monkeypatch.setattr(Task, 'get', staticmethod(get_task))
    monkeypatch.setattr(Task, 'update_one', staticmethod(update_task))

    class Repo:
        async def latest_run(self, _tid):
            return local_rerun

    repaired = await reconcile_terminal_task_statuses(repository=Repo())
    assert repaired == ['t-tie-local']
    assert writes == [
        (
            {'id': 't-tie-local'},
            {
                'status': 'completed',
                'last_run_status': 'completed',
                'last_run_at': same_ts,
                'last_run_device': 'pc',
            },
        ),
    ]
    assert task.status == TaskStatus.COMPLETED
    assert task.last_run_status == 'completed'
    assert task.last_run_device == 'pc'

    # Standalone (unpaired) same-second rerun also projects cleanly.
    monkeypatch.setattr(homes, 'current_device_id', lambda _owner=None: None)
    task.status = TaskStatus.FAILED
    task.last_run_status = 'failed'
    task.last_run_device = None
    writes.clear()

    status = await project_task_status('t-tie-local', repository=Repo())
    assert status == TaskStatus.COMPLETED
    assert writes == [
        (
            {'id': 't-tie-local'},
            {
                'status': 'completed',
                'last_run_status': 'completed',
                'last_run_at': same_ts,
                'last_run_device': None,
            },
        ),
    ]


def _setup_api_projection_mocks(monkeypatch, task: Task, local_run: TaskRun):
    """Wire minimal mocks for _task_projection, _automation_summary, and agent_overview."""
    import cognitrix.api.routes.agents as agents_routes
    from cognitrix.sessions.base import Session
    from cognitrix.tasks import approvals
    from cognitrix.tasks.automation import TriggerEvent
    from cognitrix.tasks.repository import RunRepository
    from cognitrix.teams.base import Team

    async def latest_run(_self, _tid):
        return local_run

    async def find_runs(_q):
        return [local_run]

    async def all_tasks():
        return [task]

    async def fake_visible_agent(_aid, _ctx):
        return SimpleNamespace(id='ag-1', name='Bot')

    async def fake_empty(*_a, **_kw):
        return []

    async def is_not_admin(_u):
        return False

    monkeypatch.setattr(RunRepository, 'latest_run', latest_run)
    monkeypatch.setattr(TaskRun, 'find', staticmethod(find_runs))
    monkeypatch.setattr(Task, 'all', staticmethod(all_tasks))
    monkeypatch.setattr(TriggerEvent, 'find', staticmethod(fake_empty))
    monkeypatch.setattr(agents_routes, '_visible_agent_or_404', fake_visible_agent)
    monkeypatch.setattr(Session, 'find', staticmethod(fake_empty))
    monkeypatch.setattr(approvals.TaskApproval, 'find', staticmethod(fake_empty))
    monkeypatch.setattr(Team, 'all', staticmethod(fake_empty))
    monkeypatch.setattr('cognitrix.agents.access.visible_agents', fake_empty)
    monkeypatch.setattr('cognitrix.agents.access.is_admin', is_not_admin)
    monkeypatch.setattr('cognitrix.api.routes.tasks.is_admin', is_not_admin)
    return SimpleNamespace(
        user=SimpleNamespace(id='user'),
        api_key=None,
        team_allowed=lambda _id: True,
        agent_allowed=lambda _id: True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('projection', ['task_projection', 'automation_summary', 'agent_overview'])
async def test_api_projections_surface_same_second_remote_synced_winner(monkeypatch, projection):
    """Codex P2 (PR #384): When a remote device wins a same-second tie by HLC
    (e.g. remote failure vs local success at the exact same second), all three
    API projections (_task_projection, _automation_summary, agent_overview)
    surface the winning remote outcome instead of the losing local run."""
    import cognitrix.api.routes.agents as agents_routes
    import cognitrix.api.routes.automations as auto_routes
    import cognitrix.api.routes.tasks as task_routes
    from cognitrix.tasks.run import run_acl_snapshot

    _group(monkeypatch, 'pc', online=['vps'])
    same_ts = '2026-12-27 12:02:00'
    local_run = TaskRun(
        _id='r-local-win-lost',
        task_id='t-api-tie-remote',
        status=TaskRunStatus.COMPLETED,
        trigger_kind='schedule',
        queued_at=same_ts,
        started_at=same_ts,
        completed_at=same_ts,
        result='Stale local success',
        requested_by='user',
        **run_acl_snapshot(team_id=None, agent_ids=['ag-1']),
    )
    task = Task(
        _id='t-api-tie-remote',
        owner_id='user',
        title='Same-second remote winner',
        description='Work',
        assigned_agents=['ag-1'],
        status=TaskStatus.FAILED,
        last_run_status='failed',
        last_run_at=same_ts,
        last_run_device='vps',
    )
    ctx = _setup_api_projection_mocks(monkeypatch, task, local_run)

    if projection == 'task_projection':
        proj = await task_routes._task_projection(task, ctx)
        assert proj['status'] == TaskStatus.FAILED
        assert proj['run_status'] == TaskRunStatus.FAILED
        assert proj['run_id'] is None
        assert proj['run_started_at'] is None
        assert proj['run_completed_at'] == same_ts
    elif projection == 'automation_summary':
        summary = await auto_routes._automation_summary(task, [], ctx)
        assert summary['last_run'] == {
            'id': None,
            'status': 'failed',
            'trigger_kind': None,
            'completed_at': same_ts,
            'result': '',
        }
    else:
        overview = await agents_routes.agent_overview('ag-1', ctx)
        assert overview['tasks'][0]['status'] == 'failed'
        assert overview['tasks'][0]['last_run_status'] == 'failed'
        assert overview['tasks'][0]['last_run_at'] == same_ts

    # A locally active run in the same second still takes precedence over synced outcome.
    active_run = TaskRun(
        _id='r-local-active',
        task_id='t-api-tie-remote',
        status=TaskRunStatus.RUNNING,
        trigger_kind='manual',
        queued_at=same_ts,
        started_at=same_ts,
        requested_by='user',
        **run_acl_snapshot(team_id=None, agent_ids=['ag-1']),
    )
    _setup_api_projection_mocks(monkeypatch, task, active_run)

    if projection == 'task_projection':
        proj_active = await task_routes._task_projection(task, ctx)
        assert proj_active['status'] == TaskStatus.IN_PROGRESS
        assert proj_active['run_status'] == TaskRunStatus.RUNNING
        assert proj_active['run_id'] == 'r-local-active'
    elif projection == 'automation_summary':
        summary_active = await auto_routes._automation_summary(task, [], ctx)
        assert summary_active['last_run']['id'] == 'r-local-active'
        assert summary_active['last_run']['status'] == 'running'
    else:
        overview_active = await agents_routes.agent_overview('ag-1', ctx)
        assert overview_active['tasks'][0]['last_run_status'] == 'running'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('paired', 'last_run_device'),
    [
        (True, 'pc'),
        (True, None),
        (True, ''),
        (False, None),
        (False, ''),
    ],
)
async def test_api_projections_keep_local_run_on_same_device_or_standalone_tie(
    monkeypatch, paired, last_run_device,
):
    """On a same-second tie, same-device reruns (last_run_device == current_device_id)
    and standalone/unattributed rows (empty last_run_device) must keep showing
    the local run across _task_projection, _automation_summary, and agent_overview."""
    import cognitrix.api.routes.agents as agents_routes
    import cognitrix.api.routes.automations as auto_routes
    import cognitrix.api.routes.tasks as task_routes
    from cognitrix.tasks.run import run_acl_snapshot

    if paired:
        _group(monkeypatch, 'pc', online=['vps'])
    else:
        monkeypatch.setattr(homes, 'current_device_id', lambda _owner=None: None)

    same_ts = '2026-12-27 12:02:00'
    local_run = TaskRun(
        _id='r-local-tie',
        task_id='t-api-tie-local',
        status=TaskRunStatus.COMPLETED,
        trigger_kind='schedule',
        queued_at=same_ts,
        started_at=same_ts,
        completed_at=same_ts,
        result='Local tie result',
        requested_by='user',
        **run_acl_snapshot(team_id=None, agent_ids=['ag-1']),
    )
    task = Task(
        _id='t-api-tie-local',
        owner_id='user',
        title='Same-second local tie',
        description='Work',
        assigned_agents=['ag-1'],
        status=TaskStatus.COMPLETED,
        last_run_status='failed',
        last_run_at=same_ts,
        last_run_device=last_run_device,
    )
    ctx = _setup_api_projection_mocks(monkeypatch, task, local_run)

    # 1) _task_projection keeps the local run and its metadata.
    proj = await task_routes._task_projection(task, ctx)
    assert proj['status'] == TaskStatus.COMPLETED
    assert proj['run_status'] == TaskRunStatus.COMPLETED
    assert proj['run_id'] == 'r-local-tie'
    assert proj['run_started_at'] == same_ts
    assert proj['run_completed_at'] == same_ts

    # 2) _automation_summary keeps the local run and its metadata.
    summary = await auto_routes._automation_summary(task, [], ctx)
    assert summary['last_run'] == {
        'id': 'r-local-tie',
        'status': 'completed',
        'trigger_kind': 'schedule',
        'completed_at': same_ts,
        'result': 'Local tie result',
    }

    # 3) agent_overview keeps the local run status and timestamp.
    overview = await agents_routes.agent_overview('ag-1', ctx)
    assert overview['tasks'][0]['status'] == 'completed'
    assert overview['tasks'][0]['last_run_status'] == 'completed'
    assert overview['tasks'][0]['last_run_at'] == same_ts
