"""Unit tests for scheduled task zero-token pre_check_command."""

from __future__ import annotations

import asyncio
import sys
import time
from datetime import datetime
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
    PRE_CHECK_DEFAULT_TIMEOUT,
    PRE_CHECK_MAX_CHARS,
    PRE_CHECK_MAX_OUTPUT_BYTES,
    PRE_CHECK_MAX_TIMEOUT,
    PRE_CHECK_MIN_TIMEOUT,
    SCHEDULE_FIELDS,
    normalize_pre_check_command,
    run_pre_check,
    tick,
    validate_pre_check,
    validate_schedule,
)
from cognitrix.tools.base import ToolManager
from cognitrix.tools.management import create_task, get_task, update_task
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
    monkeypatch.setattr(settings, 'tools_root', str(tmp_path))
    return tmp_path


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


async def test_tick_pre_check_allows_sandbox_shell_environment(db, enqueue, monkeypatch):
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    app_settings.override('COGNITRIX_SANDBOX_SHELL', '1')
    try:
        t = await _mk_scheduled(pre_check_command=f'{sys.executable} -c "import sys; sys.exit(0)"')
        assert await tick(NOW) == 1
        assert [c.id for c in enqueue.calls] == [t.id]
    finally:
        app_settings.override('COGNITRIX_SANDBOX_SHELL', None)


async def test_pre_check_respects_allowlist_shell_mode(db, desktop_shell):
    app_settings.override('COGNITRIX_SHELL_MODE', 'allowlist')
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


# --- management tools round-trip ---------------------------------------------


def test_management_tool_schemas_include_pre_check():
    create_tool = ToolManager.get_by_name('create_task')
    update_tool = ToolManager.get_by_name('update_task')
    assert create_tool and update_tool
    create_props = create_tool.to_dict_format()['function']['parameters']['properties']
    update_props = update_tool.to_dict_format()['function']['parameters']['properties']
    assert create_props['pre_check_command']['type'] == 'string'
    assert create_props['pre_check_timeout']['type'] == 'integer'
    assert update_props['pre_check_command']['type'] == 'string'
    assert update_props['pre_check_timeout']['type'] == 'integer'


async def test_management_tools_pre_check_roundtrip_and_authority(db):
    me = SimpleNamespace(id='agent-me', name='Assistant')

    # API key cannot configure pre_check_command through Create Task.
    key_token = set_execution_context(ToolExecutionContext(user_id='u1', api_key_id='key1'))
    try:
        denied = await create_task.run(
            'Blocked',
            'desc',
            schedule_interval_seconds=300,
            pre_check_command='echo nope',
            parent=me,
        )
        assert denied.outcome.status == 'denied'
        assert denied.outcome.error.code == 'authorization_denied'
    finally:
        reset_execution_context(key_token)

    # Signed-in user creates, inspects, updates, and clears pre_check_command.
    jwt_token = set_execution_context(ToolExecutionContext(user_id='u1'))
    try:
        bad_timeout = await create_task.run(
            'Bad timeout',
            'desc',
            schedule_interval_seconds=300,
            pre_check_command='echo hi',
            pre_check_timeout=500,
            parent=me,
        )
        assert bad_timeout.outcome.status == 'error'
        assert bad_timeout.outcome.error.code == 'invalid_schedule'

        created = await create_task.run(
            'Repo watch',
            'Summarize changes when dirty',
            schedule_interval_seconds=300,
            pre_check_command='  git status --porcelain | grep -q .  ',
            pre_check_timeout=20,
            parent=me,
        )
        assert created.outcome.status == 'success', created.outcome
        task_id = created.outcome.entities[0].id
        stored = await Task.get(task_id)
        assert stored.pre_check_command == 'git status --porcelain | grep -q .'
        assert stored.pre_check_timeout == 20

        shown = await get_task.run(task_id)
        assert shown.outcome.status == 'success'
        assert 'Pre-check: git status --porcelain | grep -q . (timeout 20s)' in shown.outcome.text

        updated = await update_task.run(task_id, pre_check_command='test -f trigger.txt', pre_check_timeout=45)
        assert updated.outcome.status == 'success', updated.outcome
        stored = await Task.get(task_id)
        assert stored.pre_check_command == 'test -f trigger.txt'
        assert stored.pre_check_timeout == 45

        # API key cannot update an enabled scheduled task that has pre_check_command.
        key_token2 = set_execution_context(ToolExecutionContext(user_id='u1', api_key_id='key1'))
        try:
            denied_edit = await update_task.run(task_id, title='Hijacked')
            assert denied_edit.outcome.status == 'denied'
        finally:
            reset_execution_context(key_token2)

        # Empty string removes pre_check_command.
        cleared = await update_task.run(task_id, pre_check_command='')
        assert cleared.outcome.status == 'success', cleared.outcome
        stored = await Task.get(task_id)
        assert stored.pre_check_command is None
        assert stored.pre_check_timeout is None
    finally:
        reset_execution_context(jwt_token)
