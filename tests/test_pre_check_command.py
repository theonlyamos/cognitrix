"""Unit tests for scheduled task zero-token pre_check_command."""

from __future__ import annotations

import asyncio
import sys
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, HTTPException

from cognitrix import app_settings
from cognitrix.api.routes.automations import PreCheckBody, list_automations, save_pre_check
from cognitrix.api.routes.tasks import ScheduleToggle, save_task, toggle_schedule
from cognitrix.common.security import AuthContext
from cognitrix.models import User
from cognitrix.models.api_key import APIKey
from cognitrix.tasks.automation import TaskTrigger, TriggerEvent
from cognitrix.tasks.base import Task
from cognitrix.tasks.run import TaskRun, TaskRunHead
from cognitrix.tasks.scheduler import (
    ONE_SHOT_PRE_CHECK_BACKOFF_BASE_SECONDS,
    ONE_SHOT_PRE_CHECK_MAX_RETRIES,
    PRE_CHECK_DEFAULT_TIMEOUT,
    PRE_CHECK_MAX_CHARS,
    PRE_CHECK_MAX_CONCURRENCY,
    PRE_CHECK_MAX_OUTPUT_BYTES,
    PRE_CHECK_MAX_TIMEOUT,
    PRE_CHECK_MIN_TIMEOUT,
    SCHEDULE_FIELDS,
    PreCheckResult,
    normalize_pre_check_command,
    run_pre_check,
    tick,
    validate_pre_check,
    validate_schedule,
)
from cognitrix.tools.base import ToolManager
from cognitrix.tools.management import create_task, get_task, list_tasks, update_task
from cognitrix.tools.utils import (
    ToolExecutionContext,
    reset_execution_context,
    set_execution_context,
)

NOW = datetime(2030, 6, 1, 12, 0, 0)
NOW_STR = '2030-06-01 12:00:00'


def _jwt_ctx(user_id: str = 'u1') -> AuthContext:
    return AuthContext(user=SimpleNamespace(id=user_id), api_key=None)


def _key_ctx(scopes: list[str], user_id: str = 'u1', allowed_agents: tuple[str, ...] = ()) -> AuthContext:
    key = APIKey(
        name='k',
        user_id=user_id,
        key_hash='h',
        prefix='p',
        scopes=list(scopes),
        allowed_agents=list(allowed_agents),
        webhook_secret='s',
    )
    key.id = 'key1'
    return AuthContext(user=SimpleNamespace(id=user_id), api_key=key)


@pytest.fixture
async def db(tmp_path, monkeypatch):
    from odbms import DBMS

    db_file = str(tmp_path / 'pre-check-test.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    for model in (User, Task, TaskRun, TaskRunHead, TaskTrigger, TriggerEvent):
        await model.create_table_async()

    user = User(id='u1', name='Alice', email='alice@example.com', password='x')
    await user.save()
    disabled_user = User(id='u_disabled', name='Disabled', email='dis@example.com', password='x', disabled=True)
    await disabled_user.save()

    # Keep pre-check cwd isolated inside tmp_path.
    from cognitrix.config import settings
    from cognitrix.tasks import scheduler as scheduler_mod

    scheduler_mod._ONE_SHOT_PRE_CHECK_RETRIES.clear()
    monkeypatch.setattr(settings, 'tools_root', str(tmp_path))
    yield tmp_path
    scheduler_mod._ONE_SHOT_PRE_CHECK_RETRIES.clear()
    for bg in list(scheduler_mod._PRE_CHECK_TASKS):
        if not bg.done():
            bg.cancel()
    if scheduler_mod._PRE_CHECK_TASKS:
        await asyncio.gather(*list(scheduler_mod._PRE_CHECK_TASKS), return_exceptions=True)


@pytest.fixture
def desktop_shell(monkeypatch):
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    monkeypatch.delenv('COGNITRIX_SANDBOX_SHELL', raising=False)
    monkeypatch.delenv('COGNITRIX_SHELL_MODE', raising=False)
    app_settings.override('COGNITRIX_SANDBOX_SHELL', '')
    app_settings.override('COGNITRIX_SHELL_MODE', 'ask')
    yield
    app_settings.override('COGNITRIX_SANDBOX_SHELL', None)
    app_settings.override('COGNITRIX_SHELL_MODE', None)


@pytest.fixture
def enqueue(monkeypatch):
    import cognitrix.api.routes.tasks as task_routes

    calls: list[Task] = []

    async def fake_enqueue(task, resume=False, **kwargs):
        calls.append(task)
        return task

    monkeypatch.setattr(task_routes, '_enqueue_task_start', fake_enqueue)
    fake_enqueue.calls = calls
    return fake_enqueue


async def _mk_scheduled(
    *,
    pre_check_command: str | None = None,
    pre_check_timeout: int | None = None,
    authority_kind: str | None = 'jwt',
    authority_id: str | None = 'u1',
    requested_by: str | None = 'u1',
    owner_id: str | None = 'u1',
    schedule_interval: int | None = 300,
    schedule_at: str | None = None,
    next_run_at: str | None = '2030-06-01 11:59:00',
) -> Task:
    task = Task(
        title='checked task',
        description='desc',
        owner_id=owner_id,
        assigned_agents=['agent-1'],
        schedule_interval=schedule_interval,
        schedule_at=schedule_at,
        next_run_at=next_run_at,
        schedule_enabled=True,
        schedule_authority_kind=authority_kind,
        schedule_authority_id=authority_id,
        schedule_requested_by=requested_by,
        pre_check_command=pre_check_command,
        pre_check_timeout=pre_check_timeout,
    )
    await task.save()
    return task


# --- validation & normalization ----------------------------------------------


def test_schedule_fields_include_pre_check():
    assert 'pre_check_command' in SCHEDULE_FIELDS
    assert 'pre_check_timeout' in SCHEDULE_FIELDS


def test_task_pre_check_defaults():
    t = Task(title='t', description='d')
    assert t.pre_check_command is None
    assert t.pre_check_timeout is None
    assert t.pre_check_last_skipped_at is None
    assert t.pre_check_last_status is None


def test_validate_schedule_normalizes_whitespace_only_to_none():
    t = Task(title='t', description='d', schedule_interval=300, pre_check_command='   \t\n  ')
    assert validate_schedule(t, respecified=True) is None
    assert t.pre_check_command is None


def test_validate_schedule_trims_command_and_checks_length():
    t = Task(title='t', description='d', schedule_interval=300, pre_check_command='  echo ok  ')
    assert validate_schedule(t, respecified=True) is None
    assert t.pre_check_command == 'echo ok'

    exact = Task(title='t', description='d', schedule_interval=300, pre_check_command='a' * PRE_CHECK_MAX_CHARS)
    assert validate_schedule(exact, respecified=True) is None

    too_long = Task(title='t', description='d', schedule_interval=300, pre_check_command='a' * (PRE_CHECK_MAX_CHARS + 1))
    assert 'at most' in validate_schedule(too_long, respecified=True)


def test_validate_pre_check_rejects_null_bytes_and_bad_timeouts():
    assert 'null bytes' in validate_pre_check('echo \x00 hi', 10)
    assert 'between' in validate_pre_check('echo ok', PRE_CHECK_MIN_TIMEOUT - 1)
    assert 'between' in validate_pre_check('echo ok', -5)
    assert 'between' in validate_pre_check('echo ok', PRE_CHECK_MAX_TIMEOUT + 1)
    assert 'integer' in validate_pre_check('echo ok', True)  # type: ignore[arg-type]
    assert 'integer' in validate_pre_check('echo ok', '10')  # type: ignore[arg-type]
    assert validate_pre_check('echo ok', PRE_CHECK_MIN_TIMEOUT) is None
    assert validate_pre_check('echo ok', PRE_CHECK_DEFAULT_TIMEOUT) is None
    assert validate_pre_check('echo ok', PRE_CHECK_MAX_TIMEOUT) is None
    assert normalize_pre_check_command('   ') is None


# --- scheduler tick execution ------------------------------------------------


async def test_tick_pre_check_exit_zero_enqueues_run(db, desktop_shell, enqueue):
    t = await _mk_scheduled(pre_check_command=f'{sys.executable} -c "import sys; sys.exit(0)"')
    fired = await tick(NOW)
    assert fired == 1
    assert [c.id for c in enqueue.calls] == [t.id]
    fresh = await Task.get(t.id)
    assert fresh.next_run_at == '2030-06-01 12:05:00'
    assert fresh.pre_check_last_status == 'passed'
    assert fresh.pre_check_last_skipped_at is None


async def test_tick_pre_check_nonzero_skips_with_zero_runs(db, desktop_shell, enqueue):
    t = await _mk_scheduled(pre_check_command=f'{sys.executable} -c "import sys; sys.exit(1)"')
    fired = await tick(NOW)
    assert fired == 0
    assert enqueue.calls == []
    fresh = await Task.get(t.id)
    # Schedule still advanced (occurrence skipped cleanly, zero LLM tokens spent).
    assert fresh.next_run_at == '2030-06-01 12:05:00'
    assert fresh.pre_check_last_status == 'skipped'
    assert fresh.pre_check_last_skipped_at == NOW_STR


async def test_tick_pre_check_oneshot_nonzero_disables_and_skips(db, desktop_shell, enqueue):
    t = await _mk_scheduled(
        schedule_interval=None,
        schedule_at='2030-06-01 11:00:00',
        next_run_at='2030-06-01 11:00:00',
        pre_check_command=f'{sys.executable} -c "import sys; sys.exit(2)"',
    )
    assert await tick(NOW) == 0
    assert enqueue.calls == []
    fresh = await Task.get(t.id)
    assert fresh.schedule_enabled is False
    assert fresh.next_run_at is None
    assert fresh.pre_check_last_status == 'skipped'
    assert fresh.pre_check_last_skipped_at == NOW_STR


async def test_pre_check_caps_large_stdout_and_stderr(db, desktop_shell):
    cmd = (
        f'{sys.executable} -c '
        '"import sys; sys.stdout.write(\'O\' * 30000); sys.stderr.write(\'E\' * 30000)"'
    )
    t = await _mk_scheduled(pre_check_command=cmd)
    res = await run_pre_check(t)
    assert res.should_run is True
    assert res.status == 'passed'
    assert len(res.stdout) == PRE_CHECK_MAX_OUTPUT_BYTES
    assert len(res.stderr) == PRE_CHECK_MAX_OUTPUT_BYTES


async def test_tick_pre_check_timeout_kills_subprocess_and_skips_cleanly(db, desktop_shell, enqueue):
    # Child sleeps 30s; timeout is 1s so it must be killed promptly and skipped cleanly.
    t = await _mk_scheduled(
        pre_check_command=f'{sys.executable} -c "import time; time.sleep(30)"',
        pre_check_timeout=1,
    )
    started = time.monotonic()
    fired = await tick(NOW)
    elapsed = time.monotonic() - started

    assert fired == 0
    assert enqueue.calls == []
    assert elapsed < 8.0
    fresh = await Task.get(t.id)
    assert fresh.next_run_at == '2030-06-01 12:05:00'
    assert fresh.pre_check_last_status == 'timeout'
    assert fresh.pre_check_last_skipped_at == NOW_STR


async def test_tick_pre_check_spawn_error_does_not_crash_other_tasks(db, desktop_shell, enqueue, monkeypatch):
    bad = await _mk_scheduled(pre_check_command='echo broken')
    good = await _mk_scheduled(pre_check_command=None)

    async def fail_spawn(*args, **kwargs):
        raise OSError('spawn failed')

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', fail_spawn)

    fired = await tick(NOW)
    assert fired == 1
    assert [c.id for c in enqueue.calls] == [good.id]
    fresh_bad = await Task.get(bad.id)
    assert fresh_bad.pre_check_last_status == 'error'
    assert fresh_bad.pre_check_last_skipped_at == NOW_STR


# --- authority & security policy ---------------------------------------------


@pytest.mark.parametrize(
    'authority_kind,authority_id,requested_by,owner_id',
    [
        ('api_key', 'key1', 'u1', 'u1'),
        (None, None, None, 'u1'),
        ('system', None, None, 'u1'),
        ('scheduler', None, None, 'u1'),
        ('jwt', 'missing-user', 'missing-user', 'missing-user'),
        ('jwt', 'u_disabled', 'u_disabled', 'u_disabled'),
        ('jwt', 'u1', 'u1', 'other-owner'),
    ],
)
async def test_tick_pre_check_denies_untrusted_or_invalid_authority(
    db, desktop_shell, enqueue, monkeypatch, authority_kind, authority_id, requested_by, owner_id
):
    spawned = []

    async def trap_spawn(*args, **kwargs):
        spawned.append(args)
        raise AssertionError('subprocess must not spawn when authority is denied')

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', trap_spawn)

    t = await _mk_scheduled(
        pre_check_command='echo should-not-run',
        authority_kind=authority_kind,
        authority_id=authority_id,
        requested_by=requested_by,
        owner_id=owner_id,
    )
    fired = await tick(NOW)
    assert fired == 0
    assert enqueue.calls == []
    assert spawned == []
    fresh = await Task.get(t.id)
    assert fresh.pre_check_last_status == 'denied'
    assert fresh.pre_check_last_skipped_at == NOW_STR


async def test_tick_pre_check_denies_when_host_shell_disabled(db, enqueue, monkeypatch):
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    monkeypatch.delenv('COGNITRIX_SANDBOX_SHELL', raising=False)
    app_settings.override('COGNITRIX_SANDBOX_SHELL', '')

    spawned = []

    async def trap_spawn(*args, **kwargs):
        spawned.append(args)
        raise AssertionError('subprocess must not spawn when host shell is disabled')

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', trap_spawn)

    t = await _mk_scheduled(pre_check_command='echo blocked-on-shared-server')
    try:
        fired = await tick(NOW)
        assert fired == 0
        assert enqueue.calls == []
        assert spawned == []
        fresh = await Task.get(t.id)
        assert fresh.pre_check_last_status == 'denied'
    finally:
        app_settings.override('COGNITRIX_SANDBOX_SHELL', None)


async def test_tick_pre_check_denies_sandbox_shell_when_host_process_mode_denied(db, enqueue, monkeypatch):
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    app_settings.override('COGNITRIX_SANDBOX_SHELL', '1')

    spawned = []

    async def trap_spawn(*args, **kwargs):
        spawned.append(args)
        raise AssertionError('subprocess must not spawn when host_process_mode is DENY')

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', trap_spawn)

    try:
        t = await _mk_scheduled(pre_check_command=f'{sys.executable} -c "import sys; sys.exit(0)"')
        assert await tick(NOW) == 0
        assert enqueue.calls == []
        assert spawned == []
        fresh = await Task.get(t.id)
        assert fresh.pre_check_last_status == 'denied'
    finally:
        app_settings.override('COGNITRIX_SANDBOX_SHELL', None)


async def test_pre_check_respects_allowlist_shell_mode(db, desktop_shell):
    app_settings.override('COGNITRIX_SHELL_MODE', 'allowlist')
    app_settings.override('COGNITRIX_SANDBOX_SHELL', '1')
    try:
        denied_task = await _mk_scheduled(pre_check_command='echo hi > out.txt')
        denied = await run_pre_check(denied_task)
        assert denied.should_run is False
        assert denied.status == 'denied'

        ok_task = await _mk_scheduled(pre_check_command='echo hello')
        ok = await run_pre_check(ok_task)
        assert ok.should_run is True
        assert ok.status == 'passed'
    finally:
        app_settings.override('COGNITRIX_SHELL_MODE', None)
        app_settings.override('COGNITRIX_SANDBOX_SHELL', None)


async def test_run_pre_check_revalidates_null_byte_and_overlong_command(db, desktop_shell, enqueue, monkeypatch):
    spawned = []

    async def trap_spawn(*args, **kwargs):
        spawned.append(args)
        raise AssertionError('subprocess must not spawn for invalid synced pre_check_command')

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', trap_spawn)

    # Keep the NUL-byte task in memory: PostgreSQL UTF-8 text columns reject literal 0x00 on INSERT.
    null_task = Task(
        title='checked task',
        description='desc',
        owner_id='u1',
        assigned_agents=['agent-1'],
        schedule_interval=None,
        schedule_at='2030-06-01 11:00:00',
        next_run_at='2030-06-01 11:00:00',
        schedule_enabled=True,
        schedule_authority_kind='jwt',
        schedule_authority_id='u1',
        schedule_requested_by='u1',
        pre_check_command='echo \x00 evil',
    )
    res_null = await run_pre_check(null_task)
    assert res_null.should_run is False
    assert res_null.status == 'denied'
    assert 'null bytes' in res_null.reason
    assert spawned == []

    long_task = await _mk_scheduled(
        schedule_interval=None,
        schedule_at='2030-06-01 11:00:00',
        next_run_at='2030-06-01 11:00:00',
        pre_check_command='a' * (PRE_CHECK_MAX_CHARS + 1),
    )
    res_long = await run_pre_check(long_task)
    assert res_long.should_run is False
    assert res_long.status == 'denied'
    assert 'at most' in res_long.reason
    assert spawned == []

    # Invalid synced one-shot task is denied and consumes the claim (no infinite retry loop).
    fired = await tick(NOW)
    assert fired == 0
    assert enqueue.calls == []
    assert spawned == []
    fresh_long = await Task.get(long_task.id)
    assert fresh_long.pre_check_last_status == 'denied'
    assert fresh_long.schedule_enabled is False
    assert fresh_long.next_run_at is None


async def test_tick_oneshot_pre_check_error_and_timeout_reverts_claim_while_denied_consumes(
    db, desktop_shell, enqueue, monkeypatch
):
    # 1. Transient spawn error on a one-shot task reverts the claim so a subsequent tick can fire.
    err_task = await _mk_scheduled(
        schedule_interval=None,
        schedule_at='2030-06-01 11:00:00',
        next_run_at='2030-06-01 11:00:00',
        pre_check_command=f'{sys.executable} -c "import sys; sys.exit(0)"',
    )
    real_spawn = asyncio.create_subprocess_exec

    async def fail_spawn(*args, **kwargs):
        raise OSError('transient fork failure')

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', fail_spawn)
    assert await tick(NOW) == 0
    assert enqueue.calls == []
    fresh = await Task.get(err_task.id)
    assert fresh.pre_check_last_status == 'error'
    assert fresh.pre_check_last_skipped_at == NOW_STR
    assert fresh.schedule_enabled is True
    assert fresh.next_run_at == '2030-06-01 12:00:30'

    # Not yet due before backoff elapses; once due and error clears, it runs and consumes the claim.
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', real_spawn)
    assert await tick(NOW) == 0
    assert await tick(NOW + timedelta(seconds=30)) == 1
    assert [c.id for c in enqueue.calls] == [err_task.id]
    fresh = await Task.get(err_task.id)
    assert fresh.pre_check_last_status == 'passed'
    assert fresh.schedule_enabled is False
    assert fresh.next_run_at is None
    enqueue.calls.clear()

    # 2. Timeout on a one-shot task reverts the claim with backoff so it retries instead of being silently dropped.
    timeout_task = await _mk_scheduled(
        schedule_interval=None,
        schedule_at='2030-06-01 11:00:00',
        next_run_at='2030-06-01 11:00:00',
        pre_check_command=f'{sys.executable} -c "import time; time.sleep(30)"',
        pre_check_timeout=1,
    )
    assert await tick(NOW) == 0
    assert enqueue.calls == []
    fresh_timeout = await Task.get(timeout_task.id)
    assert fresh_timeout.pre_check_last_status == 'timeout'
    assert fresh_timeout.pre_check_last_skipped_at == NOW_STR
    assert fresh_timeout.schedule_enabled is True
    assert fresh_timeout.next_run_at == '2030-06-01 12:00:30'

    # Disable timeout_task before checking denied one-shot task.
    await Task.update_one({'id': timeout_task.id}, {'schedule_enabled': False, 'next_run_at': None})

    # 3. Policy/authority denial on a one-shot task keeps the claim consumed.
    denied_task = await _mk_scheduled(
        schedule_interval=None,
        schedule_at='2030-06-01 11:00:00',
        next_run_at='2030-06-01 11:00:00',
        authority_kind='api_key',
        authority_id='key1',
        requested_by='u1',
        pre_check_command='echo should-not-run',
    )
    assert await tick(NOW) == 0
    assert enqueue.calls == []
    fresh_denied = await Task.get(denied_task.id)
    assert fresh_denied.pre_check_last_status == 'denied'
    assert fresh_denied.schedule_enabled is False
    assert fresh_denied.next_run_at is None


async def test_tick_runs_due_pre_checks_concurrently_with_bounded_semaphore(
    db, desktop_shell, enqueue, monkeypatch
):
    import cognitrix.tasks.scheduler as scheduler_mod

    tasks = [await _mk_scheduled(pre_check_command=f'echo task-{i}') for i in range(6)]
    crashing_id = tasks[0].id

    in_flight = 0
    max_in_flight = 0

    async def fake_pre_check(task, *, command=None):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.12)
            if task.id == crashing_id:
                raise RuntimeError('simulated crash')
            return PreCheckResult(should_run=True, status='passed', exit_code=0)
        finally:
            in_flight -= 1

    monkeypatch.setattr(scheduler_mod, 'run_pre_check', fake_pre_check)
    fired = await tick(NOW)

    assert fired == 5
    assert max_in_flight == PRE_CHECK_MAX_CONCURRENCY
    assert {c.id for c in enqueue.calls} == {t.id for t in tasks[1:]}
    crashed = await Task.get(crashing_id)
    assert crashed.pre_check_last_status == 'error'


async def test_tick_runs_real_pre_check_subprocesses_concurrently(db, desktop_shell, enqueue):
    # Two subprocesses each touch their own marker file and wait for the peer's
    # marker file: sequential execution would time out; concurrent execution passes quickly.
    script = db / 'barrier.py'
    script.write_text(
        'import pathlib, sys, time\n'
        'mine, peer = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])\n'
        'mine.write_text("ok")\n'
        'deadline = time.monotonic() + 3.0\n'
        'while time.monotonic() < deadline:\n'
        '    if peer.exists():\n'
        '        sys.exit(0)\n'
        '    time.sleep(0.02)\n'
        'sys.exit(1)\n'
    )
    marker_a = db / 'peer_a.ready'
    marker_b = db / 'peer_b.ready'
    t_a = await _mk_scheduled(
        pre_check_command=f'{sys.executable} "{script}" "{marker_a}" "{marker_b}"',
        pre_check_timeout=5,
    )
    t_b = await _mk_scheduled(
        pre_check_command=f'{sys.executable} "{script}" "{marker_b}" "{marker_a}"',
        pre_check_timeout=5,
    )

    fired = await tick(NOW)
    assert fired == 2
    assert {c.id for c in enqueue.calls} == {t_a.id, t_b.id}


async def test_tick_background_pre_checks_do_not_block_tick(db, desktop_shell, enqueue, monkeypatch):
    """Low finding: tick(wait_for_pre_checks=False) returns promptly while slow
    pre-checks execute and enqueue in the background on the shared semaphore."""
    import cognitrix.tasks.scheduler as scheduler_mod

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_pre_check(task, *, command=None):
        started.set()
        await release.wait()
        return PreCheckResult(should_run=True, status='passed', exit_code=0)

    monkeypatch.setattr(scheduler_mod, 'run_pre_check', slow_pre_check)

    slow_task = await _mk_scheduled(pre_check_command='echo slow')
    immediate_task = await _mk_scheduled(pre_check_command=None)

    t0 = time.monotonic()
    fired = await tick(NOW, wait_for_pre_checks=False)
    elapsed = time.monotonic() - t0

    # Immediate (no pre-check) task enqueued synchronously; tick did not wait on slow_pre_check.
    assert fired == 1
    assert elapsed < 0.5
    assert [c.id for c in enqueue.calls] == [immediate_task.id]
    assert len(scheduler_mod._PRE_CHECK_TASKS) == 1

    await asyncio.wait_for(started.wait(), timeout=2.0)
    release.set()
    await asyncio.gather(*list(scheduler_mod._PRE_CHECK_TASKS))

    assert len(scheduler_mod._PRE_CHECK_TASKS) == 0
    assert [c.id for c in enqueue.calls] == [immediate_task.id, slow_task.id]
    fresh_slow = await Task.get(slow_task.id)
    assert fresh_slow.pre_check_last_status == 'passed'


async def test_oneshot_pre_check_retries_backoff_and_cap_after_max_retries(
    db, desktop_shell, enqueue, monkeypatch
):
    """Low finding: Transient one-shot pre-check failures back off (30s, 60s,
    120s) for 3 retries and leave the claim consumed on attempt 4."""
    import cognitrix.tasks.scheduler as scheduler_mod

    assert ONE_SHOT_PRE_CHECK_MAX_RETRIES == 3
    assert ONE_SHOT_PRE_CHECK_BACKOFF_BASE_SECONDS == 30

    async def fail_pre_check(task, *, command=None):
        return PreCheckResult(should_run=False, status='error', reason='transient error')

    monkeypatch.setattr(scheduler_mod, 'run_pre_check', fail_pre_check)

    t = await _mk_scheduled(
        schedule_interval=None,
        schedule_at='2030-06-01 11:00:00',
        next_run_at='2030-06-01 11:00:00',
        pre_check_command='echo flaky',
    )

    cur = NOW
    expected_delays = [30, 60, 120]
    for idx, delay in enumerate(expected_delays, start=1):
        assert await tick(cur) == 0
        assert enqueue.calls == []
        fresh = await Task.get(t.id)
        assert fresh.schedule_enabled is True
        expected_next = (cur + timedelta(seconds=delay)).strftime('%Y-%m-%d %H:%M:%S')
        assert fresh.next_run_at == expected_next
        assert scheduler_mod._ONE_SHOT_PRE_CHECK_RETRIES[str(t.id)] == ('2030-06-01 11:00:00', idx)

        # Still deferred 1 second before retry window opens.
        assert await tick(cur + timedelta(seconds=delay - 1)) == 0
        still_waiting = await Task.get(t.id)
        assert still_waiting.next_run_at == expected_next
        cur = cur + timedelta(seconds=delay)

    # Attempt 4 (after 3 retries exhausted): claim remains consumed and counter is cleared.
    assert await tick(cur) == 0
    assert enqueue.calls == []
    exhausted = await Task.get(t.id)
    assert exhausted.schedule_enabled is False
    assert exhausted.next_run_at is None
    assert str(t.id) not in scheduler_mod._ONE_SHOT_PRE_CHECK_RETRIES

    # Subsequent ticks never retry the exhausted one-shot task.
    assert await tick(cur + timedelta(seconds=600)) == 0
    assert enqueue.calls == []


# --- API routes round-trip ---------------------------------------------------


async def test_api_save_task_and_automations_pre_check_roundtrip(db):
    created = await save_task(
        None,
        Task(
            title='Watch repo',
            description='Summarize changes',
            schedule_interval=300,
            pre_check_command='  git status --porcelain | grep -q .  ',
            pre_check_timeout=15,
            # Forged server-owned status must be ignored on create.
            pre_check_last_status='passed',
            pre_check_last_skipped_at='2030-01-01 00:00:00',
        ),
        BackgroundTasks(),
        _jwt_ctx(),
    )
    assert created['pre_check_command'] == 'git status --porcelain | grep -q .'
    assert created['pre_check_timeout'] == 15
    assert created['pre_check_last_status'] is None
    assert created['pre_check_last_skipped_at'] is None

    # Simulate scheduler recording a skip, then do an unrelated title edit:
    # pre_check_command, timeout, and last status must survive.
    await Task.update_one(
        {'id': created['id']},
        {'pre_check_last_status': 'skipped', 'pre_check_last_skipped_at': NOW_STR},
    )
    edited = await save_task(
        None,
        Task(id=created['id'], title='Watch repo renamed', description='Summarize changes'),
        BackgroundTasks(),
        _jwt_ctx(),
    )
    assert edited['pre_check_command'] == 'git status --porcelain | grep -q .'
    assert edited['pre_check_timeout'] == 15
    assert edited['pre_check_last_status'] == 'skipped'
    assert edited['pre_check_last_skipped_at'] == NOW_STR

    # /automations projection exposes pre-check fields.
    autos = await list_automations(_jwt_ctx())
    match = next(row for row in autos if row['id'] == created['id'])
    assert match['pre_check_command'] == 'git status --porcelain | grep -q .'
    assert match['pre_check_timeout'] == 15
    assert match['pre_check_last_status'] == 'skipped'
    assert match['pre_check_last_skipped_at'] == NOW_STR

    # Changing pre_check_command via PUT /tasks/{id}/pre-check updates it and resets last status.
    updated = await save_pre_check(
        created['id'],
        PreCheckBody(pre_check_command='  test -f ready.flag  ', pre_check_timeout=45),
        _jwt_ctx(),
    )
    assert updated == {
        'pre_check_command': 'test -f ready.flag',
        'pre_check_timeout': 45,
        'pre_check_last_status': None,
        'pre_check_last_skipped_at': None,
    }

    # Invalid timeout rejected with 422.
    with pytest.raises(HTTPException) as exc:
        await save_pre_check(created['id'], PreCheckBody(pre_check_command='echo hi', pre_check_timeout=999), _jwt_ctx())
    assert exc.value.status_code == 422

    # Whitespace clears command and timeout cleanly.
    cleared = await save_pre_check(created['id'], PreCheckBody(pre_check_command='   '), _jwt_ctx())
    assert cleared['pre_check_command'] is None
    assert cleared['pre_check_timeout'] is None


async def test_api_key_cannot_configure_or_arm_pre_check_command(db):
    # API key cannot create a task with pre_check_command.
    with pytest.raises(HTTPException) as exc:
        await save_task(
            None,
            Task(
                title='Key task',
                description='desc',
                schedule_interval=300,
                pre_check_command='echo pwn',
            ),
            BackgroundTasks(),
            _key_ctx(['write', 'run']),
        )
    assert exc.value.status_code == 403

    # Signed-in user creates a paused scheduled task with pre_check_command.
    created = await save_task(
        None,
        Task(
            title='User task',
            description='desc',
            schedule_interval=300,
            schedule_enabled=False,
            pre_check_command='echo ok',
        ),
        BackgroundTasks(),
        _jwt_ctx(),
    )

    # API key cannot enable its schedule via toggle_schedule.
    with pytest.raises(HTTPException) as exc:
        await toggle_schedule(created['id'], ScheduleToggle(enabled=True), _key_ctx(['write', 'run']))
    assert exc.value.status_code == 403

    # Signed-in user enables it; API key cannot modify the enabled task either.
    await toggle_schedule(created['id'], ScheduleToggle(enabled=True), _jwt_ctx())
    with pytest.raises(HTTPException) as exc:
        await save_task(
            None,
            Task(id=created['id'], title='Key edit', description='desc'),
            BackgroundTasks(),
            _key_ctx(['write', 'run']),
        )
    assert exc.value.status_code == 403

    # API key cannot configure pre_check_command via PUT /tasks/{id}/pre-check either.
    with pytest.raises(HTTPException) as exc:
        await save_pre_check(
            created['id'],
            PreCheckBody(pre_check_command='echo pwn'),
            _key_ctx(['write', 'run']),
        )
    assert exc.value.status_code == 403


async def test_api_write_paths_validate_pre_check_and_honor_allowlist(db, monkeypatch):
    app_settings.override('COGNITRIX_SHELL_MODE', 'allowlist')
    try:
        # save_task rejects disallowed commands under allowlist mode.
        with pytest.raises(HTTPException) as exc:
            await save_task(
                None,
                Task(
                    title='Disallowed',
                    description='desc',
                    schedule_interval=300,
                    pre_check_command='echo hi > out.txt',
                ),
                BackgroundTasks(),
                _jwt_ctx(),
            )
        assert exc.value.status_code == 422
        assert 'allowlist' in exc.value.detail

        # save_task accepts allowlisted commands.
        created = await save_task(
            None,
            Task(
                title='Allowed',
                description='desc',
                schedule_interval=300,
                schedule_enabled=False,
                pre_check_command='echo hello',
            ),
            BackgroundTasks(),
            _jwt_ctx(),
        )
        assert created['pre_check_command'] == 'echo hello'

        # PUT /tasks/{id}/pre-check rejects disallowed commands under allowlist mode.
        with pytest.raises(HTTPException) as exc:
            await save_pre_check(
                created['id'],
                PreCheckBody(pre_check_command='echo hi > out.txt'),
                _jwt_ctx(),
            )
        assert exc.value.status_code == 422
        assert 'allowlist' in exc.value.detail

        # toggle_schedule(enabled=True) re-validates stored pre_check_command (allowlist, length, null byte).
        await Task.update_one({'id': created['id']}, {'pre_check_command': 'echo hi > out.txt'})
        with pytest.raises(HTTPException) as exc:
            await toggle_schedule(created['id'], ScheduleToggle(enabled=True), _jwt_ctx())
        assert exc.value.status_code == 422
        assert 'allowlist' in exc.value.detail

        # PUT /tasks/{id}/pre-check rejects NUL bytes before any DB write.
        with pytest.raises(HTTPException) as exc:
            await save_pre_check(
                created['id'],
                PreCheckBody(pre_check_command='echo \x00 bad'),
                _jwt_ctx(),
            )
        assert exc.value.status_code == 422
        assert 'null bytes' in exc.value.detail

        # Real DB row holding an overlong command (valid UTF-8 across all DBs) is rejected on re-enable.
        await Task.update_one({'id': created['id']}, {'pre_check_command': 'a' * (PRE_CHECK_MAX_CHARS + 1)})
        with pytest.raises(HTTPException) as exc:
            await toggle_schedule(created['id'], ScheduleToggle(enabled=True), _jwt_ctx())
        assert exc.value.status_code == 422
        assert 'at most' in exc.value.detail

        # Simulate a stored NUL-byte command without writing literal 0x00 into PostgreSQL UTF-8 text columns.
        stored = await Task.get(created['id'])
        assert stored is not None

        async def _get_with_null_byte(task_id: str) -> Task | None:
            if task_id == created['id']:
                return stored.model_copy(update={'pre_check_command': 'echo \x00 bad'})
            return None

        with monkeypatch.context() as mp:
            mp.setattr(Task, 'get', staticmethod(_get_with_null_byte))
            with pytest.raises(HTTPException) as exc:
                await toggle_schedule(created['id'], ScheduleToggle(enabled=True), _jwt_ctx())
            assert exc.value.status_code == 422
            assert 'null bytes' in exc.value.detail

        # Pausing remains allowed even if stored command is invalid/disallowed.
        paused = await toggle_schedule(created['id'], ScheduleToggle(enabled=False), _jwt_ctx())
        assert paused['schedule_enabled'] is False
    finally:
        app_settings.override('COGNITRIX_SHELL_MODE', None)


# --- management tools restrictions & read-only visibility --------------------


def test_management_tool_schemas_exclude_pre_check():
    create_tool = ToolManager.get_by_name('create_task')
    update_tool = ToolManager.get_by_name('update_task')
    assert create_tool and update_tool
    create_props = create_tool.to_dict_format()['function']['parameters']['properties']
    update_props = update_tool.to_dict_format()['function']['parameters']['properties']
    assert 'pre_check_command' not in create_props
    assert 'pre_check_timeout' not in create_props
    assert 'pre_check_command' not in update_props
    assert 'pre_check_timeout' not in update_props

    with pytest.raises(ValueError, match='Unknown parameter'):
        create_tool.validate_parameters({'title': 't', 'description': 'd', 'pre_check_command': 'echo hi'})
    with pytest.raises(ValueError, match='Unknown parameter'):
        create_tool.validate_parameters({'title': 't', 'description': 'd', 'pre_check_timeout': 10})
    with pytest.raises(ValueError, match='Unknown parameter'):
        update_tool.validate_parameters({'task_ref': 't1', 'pre_check_command': 'echo hi'})
    with pytest.raises(ValueError, match='Unknown parameter'):
        update_tool.validate_parameters({'task_ref': 't1', 'pre_check_timeout': 10})


async def test_management_tools_cannot_set_or_change_pre_check_but_can_read(db):
    me = SimpleNamespace(id='agent-me', name='Assistant')

    # Signed-in JWT REST API creates the task with pre_check_command.
    created = await save_task(
        None,
        Task(
            title='Repo watch',
            description='Summarize changes when dirty',
            assigned_agents=['agent-me'],
            schedule_interval=300,
            schedule_enabled=True,
            pre_check_command='  git status --porcelain | grep -q .  ',
            pre_check_timeout=20,
        ),
        BackgroundTasks(),
        _jwt_ctx(),
    )
    task_id = created['id']

    jwt_token = set_execution_context(ToolExecutionContext(user_id='u1'))
    try:
        # Agent tools cannot set pre_check_command or pre_check_timeout on create_task.
        with pytest.raises(TypeError):
            await create_task.run(
                'Injected',
                'desc',
                schedule_interval_seconds=300,
                pre_check_command='bash -c "id"',
                parent=me,
            )
        with pytest.raises(TypeError):
            await create_task.run(
                'Injected timeout',
                'desc',
                schedule_interval_seconds=300,
                pre_check_timeout=15,
                parent=me,
            )

        # Agent tools cannot set, change, or clear pre_check_command/pre_check_timeout via update_task.
        with pytest.raises(TypeError):
            await update_task.run(task_id, pre_check_command='test -f trigger.txt')
        with pytest.raises(TypeError):
            await update_task.run(task_id, pre_check_timeout=45)

        # Read-only visibility is preserved on get_task and list_tasks.
        shown = await get_task.run(task_id)
        assert shown.outcome.status == 'success'
        assert 'Pre-check: git status --porcelain | grep -q . (timeout 20s)' in shown.outcome.text

        listed = await list_tasks.run()
        assert listed.outcome.status == 'success'
        assert 'Repo watch' in listed.outcome.text
        assert 'pre-check configured' in listed.outcome.text

        # Non-pre-check edits via update_task preserve the UI-configured pre-check intact.
        renamed = await update_task.run(task_id, title='Repo watch renamed')
        assert renamed.outcome.status == 'success', renamed.outcome
        stored = await Task.get(task_id)
        assert stored.title == 'Repo watch renamed'
        assert stored.pre_check_command == 'git status --porcelain | grep -q .'
        assert stored.pre_check_timeout == 20

        # API key cannot update an enabled scheduled task that has pre_check_command.
        key_token = set_execution_context(ToolExecutionContext(user_id='u1', api_key_id='key1'))
        try:
            denied_edit = await update_task.run(task_id, title='Hijacked')
            assert denied_edit.outcome.status == 'denied'
        finally:
            reset_execution_context(key_token)
    finally:
        reset_execution_context(jwt_token)
