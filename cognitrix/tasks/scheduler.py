"""Task schedule engine.

One asyncio loop (started by the FastAPI lifespan — never by the Celery
worker) ticks every TICK_SECONDS, claims due tasks by compare-and-set on
next_run_at, and enqueues them through the normal Celery start path. The
claim advances the schedule BEFORE enqueueing, so a crash mid-fire loses at
most one occurrence instead of double-firing.

Timezone contract: everything stored is naive UTC '%Y-%m-%d %H:%M:%S'
(the sqlite adapter's *_at format). Cron expressions are the exception in
spirit: they're evaluated on the server's wall clock ("0 9 * * *" = 9am
server time) and the resulting instant is converted back to naive UTC.
"""

import asyncio
import logging
import os
import signal
import time
import weakref
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from croniter import croniter

from cognitrix.db.sqlite_tuning import (
    SCHEDULER_LOCK_RETRY_ATTEMPTS,
    SCHEDULER_LOCK_RETRY_BUDGET_SECONDS,
    SQLITE_WAL_CHECKPOINT_INTERVAL_SECONDS,
    checkpoint_sqlite_wal,
    is_sqlite_locked_error,
    retry_sqlite_locked,
)
from cognitrix.models.api_key import normalize_expiry
from cognitrix.tasks.base import Task

logger = logging.getLogger('cognitrix.log')

FMT = '%Y-%m-%d %H:%M:%S'
MIN_INTERVAL = 60
TICK_SECONDS = 20
PRE_CHECK_DEFAULT_TIMEOUT = 30
PRE_CHECK_MIN_TIMEOUT = 1
PRE_CHECK_MAX_TIMEOUT = 120
PRE_CHECK_MAX_CHARS = 2000
PRE_CHECK_MAX_OUTPUT_BYTES = 4096
PRE_CHECK_MAX_CONCURRENCY = 4
ONE_SHOT_PRE_CHECK_MAX_RETRIES = 3
ONE_SHOT_PRE_CHECK_BACKOFF_BASE_SECONDS = 30
BLOB_PRUNE_INTERVAL_SECONDS = 3600.0

# Shared per-loop bounded semaphore and live background tasks for pre-checks
# so slow pre-checks never delay scheduler_loop() / automation_tick().
_PRE_CHECK_SEMAPHORES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)
_PRE_CHECK_TASKS: set[asyncio.Task] = set()
# Transient one-shot pre-check retry tracker: task_id -> (schedule_at, attempts).
_ONE_SHOT_PRE_CHECK_RETRIES: dict[str, tuple[str, int]] = {}
# Observable in-process counters for skipped standing check-ins (reason -> count).
_CHECKIN_SKIP_METRICS: dict[str, int] = {}


def checkin_skip_metrics() -> dict[str, int]:
    """Snapshot of skipped standing check-in counters keyed by reason."""
    return dict(_CHECKIN_SKIP_METRICS)


def _record_checkin_skip(
    task: Task,
    reason_key: str,
    *,
    detail: str = '',
    warn: bool = False,
) -> int:
    count = _CHECKIN_SKIP_METRICS.get(reason_key, 0) + 1
    _CHECKIN_SKIP_METRICS[reason_key] = count
    recurring = not bool(getattr(task, 'schedule_at', None))
    owner_id = str(getattr(task, 'owner_id', '') or '')
    extra = {
        'event': 'checkin_skipped',
        'task_id': str(getattr(task, 'id', '') or ''),
        'owner_id': owner_id,
        'recurring': recurring,
        'reason': reason_key,
        'next_run_at': getattr(task, 'next_run_at', None),
        'skip_count': count,
    }
    if warn:
        logger.warning(
            'checkin_skipped task_id=%s owner_id=%s recurring=%s reason=%s next_run_at=%s skip_count=%d detail=%s',
            extra['task_id'],
            owner_id,
            recurring,
            reason_key,
            extra['next_run_at'],
            count,
            detail,
            extra=extra,
        )
    else:
        logger.debug(
            'checkin_skipped task_id=%s owner_id=%s recurring=%s reason=%s skip_count=%d detail=%s',
            extra['task_id'],
            owner_id,
            recurring,
            reason_key,
            count,
            detail,
            extra=extra,
        )
    return count


async def _scheduler_db_write(fn):
    return await retry_sqlite_locked(
        fn,
        attempts=SCHEDULER_LOCK_RETRY_ATTEMPTS,
        max_total_seconds=SCHEDULER_LOCK_RETRY_BUDGET_SECONDS,
    )


def _pre_check_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _PRE_CHECK_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(PRE_CHECK_MAX_CONCURRENCY)
        _PRE_CHECK_SEMAPHORES[loop] = sem
    return sem


def _task_has_pre_check(task: Task) -> bool:
    raw_pre_check = getattr(task, 'pre_check_command', None)
    return raw_pre_check is not None and (
        not isinstance(raw_pre_check, str) or bool(raw_pre_check.strip())
    )

SCHEDULE_FIELDS = ('schedule_at', 'schedule_interval', 'schedule_cron', 'schedule_tz',
                   'next_run_at', 'schedule_enabled', 'schedule_requested_by',
                   'schedule_authority_kind', 'schedule_authority_id',
                   'pre_check_command', 'pre_check_timeout')


def normalize_pre_check_command(value: str | None) -> str | None:
    """Strip surrounding whitespace and turn empty/whitespace-only values into None."""
    if value is None:
        return None
    if not isinstance(value, str):
        return value  # type: ignore[return-value]  # validated and rejected by validate_pre_check
    cleaned = value.strip()
    return cleaned or None


def validate_pre_check(command: str | None, timeout: int | None = None) -> str | None:
    """Rejection reason for pre_check_command / pre_check_timeout, or None when valid."""
    if command is not None:
        if not isinstance(command, str):
            return 'pre_check_command must be a string'
        cleaned = command.strip()
        if cleaned:
            if '\x00' in cleaned:
                return 'pre_check_command must not contain null bytes'
            if len(cleaned) > PRE_CHECK_MAX_CHARS:
                return f'pre_check_command must be at most {PRE_CHECK_MAX_CHARS} characters'
    if timeout is not None:
        if isinstance(timeout, bool) or not isinstance(timeout, int):
            return 'pre_check_timeout must be an integer'
        if not (PRE_CHECK_MIN_TIMEOUT <= timeout <= PRE_CHECK_MAX_TIMEOUT):
            return (
                f'pre_check_timeout must be between {PRE_CHECK_MIN_TIMEOUT} '
                f'and {PRE_CHECK_MAX_TIMEOUT} seconds'
            )
    return None


def normalize_schedule_at(value: str | None) -> str | None:
    """Normalize a scheduled datetime without relying on an import re-export."""
    return normalize_expiry(value)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def validate_schedule(task: Task, *, respecified: bool, now: datetime | None = None) -> str | None:
    """Rejection reason, or None when the schedule is acceptable.

    The past-time check only applies when the schedule was just (re)specified:
    a carried-over, already-fired schedule_at must not block unrelated edits.
    """
    set_types = [f for f in ('schedule_at', 'schedule_interval', 'schedule_cron')
                 if getattr(task, f)]
    if len(set_types) > 1:
        return 'set at most one of schedule_at, schedule_interval, schedule_cron'
    if task.schedule_interval is not None and task.schedule_interval < MIN_INTERVAL:
        return f'schedule_interval must be at least {MIN_INTERVAL} seconds'
    if (getattr(task, 'schedule_tz', None) or '').strip() and schedule_zone(task) is None:
        return 'schedule_tz is not a known time zone'
    if task.schedule_cron:
        try:
            # get_next (not bare construction) also rejects well-formed but
            # unsatisfiable expressions like "0 0 30 2 *" (Feb 30) — croniter
            # raises CroniterBadDateError there, a ValueError subclass. Without
            # this, such a cron passes validation and 500s later in compute.
            croniter(task.schedule_cron, now or _utcnow()).get_next(datetime)
        except (ValueError, KeyError) as exc:
            return f'invalid cron expression: {exc}'
    if task.schedule_at:
        try:
            at = datetime.fromisoformat(task.schedule_at)
        except ValueError:
            return 'schedule_at is not a valid datetime'
        if respecified and at <= (now or _utcnow()):
            return 'schedule_at is in the past'
    raw_pre_check = getattr(task, 'pre_check_command', None)
    if isinstance(raw_pre_check, str):
        normalized_pre_check = normalize_pre_check_command(raw_pre_check)
        task.pre_check_command = normalized_pre_check
    else:
        normalized_pre_check = raw_pre_check
    pre_check_error = validate_pre_check(
        normalized_pre_check,
        getattr(task, 'pre_check_timeout', None),
    )
    if pre_check_error:
        return pre_check_error
    return None


@dataclass(frozen=True)
class PreCheckResult:
    """Outcome of running a scheduled task's zero-token pre_check_command."""

    should_run: bool
    status: str  # 'passed' | 'skipped' | 'timeout' | 'error' | 'denied'
    exit_code: int | None = None
    stdout: str = ''
    stderr: str = ''
    reason: str = ''


async def validate_pre_check_policy(
    task: Task,
    command: str | None,
    timeout: int | None = None,
) -> str | None:
    """Validate pre_check_command / pre_check_timeout and enforce allowlist shell mode."""
    reason = validate_pre_check(command, timeout)
    if reason:
        return reason
    cmd = normalize_pre_check_command(command)
    if not cmd:
        return None
    from cognitrix.common.shell import plan_call, shell_mode

    if shell_mode() == 'allowlist':
        cwd = await _pre_check_cwd(task)
        plan = plan_call(cmd, cwd)
        if plan.kind != 'allowlisted':
            return f'pre_check_command refused under allowlist shell mode: {plan.reason}'
    return None


async def authorize_pre_check(task: Task) -> tuple[bool, str]:
    """Verify that the task's schedule authority and host policy allow running
    a local pre_check_command. Fails closed for API keys, missing/invalid users,
    and environments where host shell execution is disabled.
    """
    from cognitrix.common.process_security import HostProcessAccessError, require_host_process_authority
    from cognitrix.models import User
    from cognitrix.tools.utils import signed_in_host_process_mode

    kind = getattr(task, 'schedule_authority_kind', None)
    if kind == 'api_key':
        return False, 'API-key scheduled authority is not permitted to run pre_check_command'
    if kind != 'jwt':
        return False, f'schedule authority {kind!r} is not permitted to run pre_check_command'

    requested_by = getattr(task, 'schedule_requested_by', None)
    authority_id = getattr(task, 'schedule_authority_id', None)
    user_id = str(authority_id or requested_by or '')
    if not user_id or (requested_by and user_id != str(requested_by)):
        return False, 'schedule user authority binding is invalid'
    if getattr(task, 'owner_id', None) and str(task.owner_id) != user_id:
        return False, 'schedule authority does not match task owner'

    try:
        user = await User.get(user_id)
    except Exception:
        logger.debug('Could not verify schedule user %s for pre_check_command', user_id, exc_info=True)
        return False, 'schedule user authority could not be verified'
    if user is None or getattr(user, 'disabled', False):
        return False, 'schedule user authority is no longer valid'

    try:
        require_host_process_authority(signed_in_host_process_mode())
    except HostProcessAccessError:
        return False, 'host shell execution is disabled in this environment'

    return True, ''


async def _pre_check_cwd(task: Task) -> Path:
    """Resolve a safe local working directory for pre_check_command.

    Prefers the task's project primary folder when valid and accessible on this
    host; otherwise falls back to ``settings.tools_root`` (or current cwd).
    """
    from cognitrix.config import settings

    project_id = getattr(task, 'project_id', None)
    owner_id = getattr(task, 'owner_id', None)
    if project_id and owner_id:
        try:
            from cognitrix.common.folders import validate_folder
            from cognitrix.projects.store import project_of

            project = await project_of(owner_id, project_id)
            if project is not None and not getattr(project, 'archived', False):
                folders = [f for f in (project.folders or []) if isinstance(f, dict) and f.get('path')]
                primary = next((f for f in folders if f.get('primary')), folders[0] if folders else None)
                if primary:
                    validated = validate_folder(str(primary['path']))
                    candidate = Path(validated.path)
                    if candidate.is_dir():
                        return candidate
        except Exception:
            logger.debug('Falling back from project folder for task %s pre-check', getattr(task, 'id', '?'), exc_info=True)

    root = Path(settings.tools_root).expanduser().resolve()
    if root.is_dir():
        return root
    return Path.cwd().resolve()


async def _read_capped(stream: asyncio.StreamReader | None, limit: int = PRE_CHECK_MAX_OUTPUT_BYTES) -> bytes:
    """Drain an async subprocess pipe while retaining at most ``limit`` bytes."""
    if stream is None:
        return b''
    buf = bytearray()
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        remaining = limit - len(buf)
        if remaining > 0:
            buf.extend(chunk[:remaining])
    return bytes(buf)


async def _terminate_subprocess(proc: asyncio.subprocess.Process) -> None:
    """Kill a timed-out pre-check subprocess (and its POSIX process group) and reap it."""
    if proc.returncode is None:
        if os.name != 'nt' and proc.pid:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except (TimeoutError, OSError):
        pass


def _pre_check_shell_argv(command: str) -> list[str]:
    from cognitrix.common.shell import detect_shell

    path, flavor = detect_shell()
    if flavor == 'powershell':
        return [path, '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', command]
    if flavor == 'cmd':
        return [path, '/d', '/s', '/c', command]
    return [path, '-c', command]


async def run_pre_check(task: Task, *, command: str | None = None) -> PreCheckResult:
    """Run a scheduled task's pre_check_command before spending any LLM tokens.

    Exit code 0 allows the scheduled run to enqueue; non-zero exit codes,
    timeouts, spawn errors, and authority/policy denials all skip this
    occurrence cleanly without crashing the scheduler loop.
    """
    from cognitrix.common.encoding import decode_output
    from cognitrix.common.shell import (
        child_env,
        plan_call,
        run_allowlisted,
        shell_mode,
    )

    raw_cmd = command if command is not None else getattr(task, 'pre_check_command', None)
    if raw_cmd is None or (isinstance(raw_cmd, str) and not raw_cmd.strip()):
        return PreCheckResult(should_run=True, status='passed', exit_code=0)

    raw_timeout = getattr(task, 'pre_check_timeout', None)
    try:
        validation_error = validate_pre_check(raw_cmd, raw_timeout)
    except ValueError as exc:
        validation_error = str(exc)
    if validation_error:
        return PreCheckResult(
            should_run=False,
            status='denied',
            reason=f'invalid pre_check_command: {validation_error}',
        )

    cmd = normalize_pre_check_command(raw_cmd)
    if not cmd:
        return PreCheckResult(should_run=True, status='passed', exit_code=0)

    if isinstance(raw_timeout, int) and not isinstance(raw_timeout, bool):
        timeout_s = max(PRE_CHECK_MIN_TIMEOUT, min(raw_timeout, PRE_CHECK_MAX_TIMEOUT))
    else:
        timeout_s = PRE_CHECK_DEFAULT_TIMEOUT

    allowed, deny_reason = await authorize_pre_check(task)
    if not allowed:
        return PreCheckResult(should_run=False, status='denied', reason=deny_reason)

    cwd = await _pre_check_cwd(task)

    if shell_mode() == 'allowlist':
        plan = plan_call(cmd, cwd)
        if plan.kind != 'allowlisted':
            return PreCheckResult(
                should_run=False,
                status='denied',
                reason=f'pre_check_command refused under allowlist shell mode: {plan.reason}',
            )
        try:
            res = await asyncio.to_thread(run_allowlisted, plan, cwd, cwd, timeout_s)
        except Exception as exc:
            return PreCheckResult(
                should_run=False,
                status='error',
                reason=f'pre_check_command failed to run: {exc}',
            )
        output = (res.output or '')[:PRE_CHECK_MAX_OUTPUT_BYTES]
        if res.timed_out:
            return PreCheckResult(
                should_run=False,
                status='timeout',
                stdout=output,
                reason=f'pre_check_command timed out after {timeout_s}s',
            )
        if res.exit_code == 0:
            return PreCheckResult(should_run=True, status='passed', exit_code=0, stdout=output)
        return PreCheckResult(
            should_run=False,
            status='skipped',
            exit_code=res.exit_code,
            stdout=output,
            reason=f'pre_check_command exited with code {res.exit_code}',
        )

    argv = _pre_check_shell_argv(cmd)
    proc_kwargs: dict = {'start_new_session': True} if os.name != 'nt' else {}
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(cwd),
            env=child_env(),
            **proc_kwargs,
        )
    except (OSError, ValueError) as exc:
        return PreCheckResult(
            should_run=False,
            status='error',
            reason=f'could not spawn pre_check_command: {exc}',
        )

    async def _collect() -> tuple[bytes, bytes, int]:
        out_b, err_b, code = await asyncio.gather(
            _read_capped(proc.stdout, PRE_CHECK_MAX_OUTPUT_BYTES),
            _read_capped(proc.stderr, PRE_CHECK_MAX_OUTPUT_BYTES),
            proc.wait(),
        )
        return out_b, err_b, code

    try:
        out_bytes, err_bytes, exit_code = await asyncio.wait_for(_collect(), timeout=timeout_s)
    except TimeoutError:
        await _terminate_subprocess(proc)
        return PreCheckResult(
            should_run=False,
            status='timeout',
            reason=f'pre_check_command timed out after {timeout_s}s',
        )
    except asyncio.CancelledError:
        await _terminate_subprocess(proc)
        raise

    stdout = decode_output(out_bytes).strip()
    stderr = decode_output(err_bytes).strip()
    if exit_code == 0:
        return PreCheckResult(
            should_run=True,
            status='passed',
            exit_code=0,
            stdout=stdout,
            stderr=stderr,
        )
    return PreCheckResult(
        should_run=False,
        status='skipped',
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        reason=f'pre_check_command exited with code {exit_code}',
    )


async def _record_pre_check_result(task: Task, result: PreCheckResult, now: datetime) -> None:
    updates: dict[str, str | None] = {'pre_check_last_status': result.status}
    if not result.should_run:
        updates['pre_check_last_skipped_at'] = now.strftime(FMT)
    try:
        await _scheduler_db_write(lambda: Task.update_one({'id': task.id}, dict(updates)))
    except Exception:
        logger.debug('Could not record pre-check status for task %s', task.id, exc_info=True)
    for key, value in updates.items():
        setattr(task, key, value)


def schedule_zone(task: Task):
    """The zone a task's cron line is read in, or None for the server's own."""
    name = (getattr(task, 'schedule_tz', None) or '').strip()
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:
        return None


def compute_next_run(task: Task, now: datetime | None = None) -> str | None:
    """Next occurrence as a naive-UTC string, or None when unscheduled."""
    now = now or _utcnow()
    if task.schedule_at:
        return task.schedule_at
    if task.schedule_interval:
        return (now + timedelta(seconds=task.schedule_interval)).strftime(FMT)
    if task.schedule_cron:
        local_tz = schedule_zone(task) or datetime.now().astimezone().tzinfo
        local_now = now.replace(tzinfo=timezone.utc).astimezone(local_tz)
        nxt = croniter(task.schedule_cron, local_now).get_next(datetime)
        return nxt.astimezone(timezone.utc).replace(tzinfo=None).strftime(FMT)
    return None


async def _dispatch_claimed_task(
    task: Task,
    prev: dict[str, object],
    claim_cond: dict[str, object],
    now: datetime,
    pre_check_sem: asyncio.Semaphore,
) -> int:
    """Finish one CAS-claimed due task: optional gates, pre-check, and enqueue."""
    try:
        if getattr(task, 'standing_agent_id', None):
            # A standing assistant's check-in: the free change check and
            # the person's proactivity guards decide whether a model runs.
            from cognitrix.assistant.checkins import gate_checkin
            try:
                allowed, reason = await gate_checkin(task, now.replace(tzinfo=UTC))
            except Exception as exc:
                if is_sqlite_locked_error(exc):
                    _record_checkin_skip(
                        task,
                        'sqlite_locked',
                        detail=str(exc),
                        warn=True,
                    )
                    if task.schedule_at:
                        try:
                            await _scheduler_db_write(lambda: Task.update_one(dict(claim_cond), dict(prev)))
                        except Exception:
                            logger.debug(
                                'Could not revert one-shot claim for task %s after lock error',
                                task.id,
                                exc_info=True,
                            )
                    return 0
                logger.exception('Check-in gate failed for task %s; running it', task.id)
                allowed, reason = True, ''
            if not allowed:
                _record_checkin_skip(task, reason or 'gated', detail=reason or '', warn=False)
                return 0

        task_key = str(task.id)
        if _task_has_pre_check(task):
            raw_pre_check = getattr(task, 'pre_check_command', None)
            try:
                async with pre_check_sem:
                    pre_result = await run_pre_check(task, command=raw_pre_check)
            except Exception as exc:
                logger.exception('Scheduler pre-check crashed for task %s; skipping occurrence', task.id)
                pre_result = PreCheckResult(
                    should_run=False,
                    status='error',
                    reason=f'unexpected pre-check error: {exc}',
                )
            await _record_pre_check_result(task, pre_result, now)
            if not pre_result.should_run:
                if task.schedule_at and pre_result.status in ('error', 'timeout'):
                    # Transient pre-check failure on a one-shot task: back off
                    # exponentially up to ONE_SHOT_PRE_CHECK_MAX_RETRIES, then
                    # leave the claim consumed.
                    schedule_key = str(task.schedule_at)
                    prev_schedule, prev_attempts = _ONE_SHOT_PRE_CHECK_RETRIES.get(task_key, ('', 0))
                    attempts = (prev_attempts + 1) if prev_schedule == schedule_key else 1
                    if attempts <= ONE_SHOT_PRE_CHECK_MAX_RETRIES:
                        delay_s = ONE_SHOT_PRE_CHECK_BACKOFF_BASE_SECONDS * (2 ** (attempts - 1))
                        retry_at = (now + timedelta(seconds=delay_s)).strftime(FMT)
                        retry_update: dict[str, object] = {
                            'next_run_at': retry_at,
                            'schedule_enabled': True,
                        }
                        reverted = await _scheduler_db_write(
                            lambda: Task.update_one(dict(claim_cond), dict(retry_update))
                        )
                        if reverted == 1:
                            _ONE_SHOT_PRE_CHECK_RETRIES[task_key] = (schedule_key, attempts)
                            for key, value in retry_update.items():
                                setattr(task, key, value)
                        else:
                            _ONE_SHOT_PRE_CHECK_RETRIES.pop(task_key, None)
                        logger.warning(
                            'Scheduler pre-check %s for one-shot task %s (%s); '
                            'reverted claim for retry %d/%d at %s',
                            pre_result.status, task.id, pre_result.reason,
                            attempts, ONE_SHOT_PRE_CHECK_MAX_RETRIES, retry_at,
                        )
                    else:
                        _ONE_SHOT_PRE_CHECK_RETRIES.pop(task_key, None)
                        logger.warning(
                            'Scheduler pre-check %s for one-shot task %s (%s); '
                            'exhausted %d retries, leaving claim consumed',
                            pre_result.status, task.id, pre_result.reason,
                            ONE_SHOT_PRE_CHECK_MAX_RETRIES,
                        )
                elif pre_result.status == 'skipped':
                    _ONE_SHOT_PRE_CHECK_RETRIES.pop(task_key, None)
                    logger.info(
                        'Scheduler skipped task %s: pre_check_command exited %s (0 tokens spent)',
                        task.id, pre_result.exit_code,
                    )
                else:
                    _ONE_SHOT_PRE_CHECK_RETRIES.pop(task_key, None)
                    logger.warning(
                        'Scheduler skipped task %s (%s): %s',
                        task.id, pre_result.status, pre_result.reason,
                    )
                return 0
            _ONE_SHOT_PRE_CHECK_RETRIES.pop(task_key, None)
            logger.debug('Scheduler pre-check passed for task %s (exit 0)', task.id)

        from cognitrix.api.routes.tasks import _enqueue_task_start
        try:
            await _enqueue_task_start(
                task,
                actor_key='scheduler',
                requested_by=task.schedule_requested_by,
                authority_kind=task.schedule_authority_kind,
                authority_id=task.schedule_authority_id,
                trigger_kind='schedule',
            )
            return 1
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if status == 422:
                # Not a start that can ever work as armed (a browser task under an
                # API key's authority): this occurrence is dropped, not retried.
                logger.warning('Scheduler dropped a run of task %s: %s', task.id, getattr(exc, 'detail', exc))
            elif status == 409 and not task.schedule_at:
                # Recurring overlap: drop this occurrence, schedule already
                # advanced to the next one.
                logger.debug('Scheduler skipped task %s: run already active', task.id)
            else:
                # One-shot blocked by an active run, broker down, or an
                # unexpected failure: put the claim back so it retries next
                # tick instead of silently never firing. CAS the revert on
                # our own claim values (broker probes make this window
                # seconds-long) so a concurrent pause/edit isn't clobbered.
                await _scheduler_db_write(lambda: Task.update_one(dict(claim_cond), dict(prev)))
                logger.warning('Scheduler could not start task %s (%s); will retry',
                               task.id, exc)
            return 0
    except Exception:
        logger.exception('Scheduler skipped task %s', getattr(task, 'id', '?'))
        return 0


async def tick(now: datetime | None = None, *, wait_for_pre_checks: bool = True) -> int:
    """One scheduler pass. Returns the number of runs enqueued synchronously."""
    now = now or _utcnow()
    tasks = await Task.find({'schedule_enabled': True})
    claimed_items: list[tuple[Task, dict[str, object], dict[str, object]]] = []
    for task in tasks or []:
        try:
            if task.deleted_at:
                continue
            if not task.next_run_at:
                continue
            if datetime.fromisoformat(task.next_run_at) > now:
                continue
            # In a device group, the task's home device runs it (devices/homes.py).
            from cognitrix.devices import homes
            if not homes.runs_here(task, task.next_run_at, now.replace(tzinfo=UTC).timestamp(),
                                  authority_kind=task.schedule_authority_kind,
                                  authority_id=task.schedule_authority_id, requested_by=task.schedule_requested_by):
                continue

            prev: dict[str, object] = {'next_run_at': task.next_run_at, 'schedule_enabled': True}
            if task.schedule_at:  # one-shot: fire once, then off
                claim: dict[str, object] = {'next_run_at': None, 'schedule_enabled': False}
            else:
                claim = {'next_run_at': compute_next_run(task, now)}
            # Non-null claim values that uniquely pin our claim for this id, for
            # a CAS revert later. Kept as its own dict: Model.update_one mutates
            # the data dict it's handed (injects updated_at), so `claim` is not
            # reusable as a WHERE clause afterwards.
            claim_cond: dict[str, object] = {'id': task.id, **{k: v for k, v in claim.items() if v is not None}}
            # CAS on the exact stored string — rowcount 0 means another writer
            # (a concurrent tick or an edit) got there first.
            claimed = await _scheduler_db_write(
                lambda tid=task.id, expected=task.next_run_at, patch=dict(claim): Task.update_one(
                    {'id': tid, 'next_run_at': expected}, dict(patch)
                )
            )
            if claimed != 1:
                continue
            for key, value in claim.items():
                setattr(task, key, value)
            claimed_items.append((task, prev, claim_cond))
        except Exception:
            logger.exception('Scheduler skipped task %s', getattr(task, 'id', '?'))

    if not claimed_items:
        return 0

    pre_check_sem = _pre_check_semaphore()
    if wait_for_pre_checks:
        immediate_items = claimed_items
        background_items: list[tuple[Task, dict[str, object], dict[str, object]]] = []
    else:
        immediate_items = [item for item in claimed_items if not _task_has_pre_check(item[0])]
        background_items = [item for item in claimed_items if _task_has_pre_check(item[0])]

    if background_items:
        loop = asyncio.get_running_loop()
        for task, prev, claim_cond in background_items:
            bg = loop.create_task(_dispatch_claimed_task(task, prev, claim_cond, now, pre_check_sem))
            _PRE_CHECK_TASKS.add(bg)
            bg.add_done_callback(_PRE_CHECK_TASKS.discard)

    if not immediate_items:
        return 0

    results = await asyncio.gather(
        *(_dispatch_claimed_task(task, prev, claim_cond, now, pre_check_sem)
          for task, prev, claim_cond in immediate_items),
        return_exceptions=True,
    )
    fired = 0
    for (task, _prev, _claim_cond), outcome in zip(immediate_items, results, strict=True):
        if isinstance(outcome, BaseException):
            if isinstance(outcome, asyncio.CancelledError):
                raise outcome
            logger.error('Scheduler dispatch failed for task %s: %s', getattr(task, 'id', '?'), outcome)
        else:
            fired += int(outcome)
    return fired


async def scheduler_loop() -> None:
    # ponytail: per-process — single uvicorn worker assumed; distributed lock
    # (or moving to celery beat) if this ever runs multi-instance.
    logger.info('Task scheduler started (tick every %ss)', TICK_SECONDS)
    last_wal_checkpoint = time.monotonic()
    last_blob_prune = time.monotonic()
    while True:
        try:
            await tick(wait_for_pre_checks=False)
        except Exception:
            logger.exception('Scheduler tick failed')
        try:
            await automation_tick()
        except Exception:
            logger.exception('Automation tick failed')
        if time.monotonic() - last_wal_checkpoint >= SQLITE_WAL_CHECKPOINT_INTERVAL_SECONDS:
            last_wal_checkpoint = time.monotonic()
            try:
                await checkpoint_sqlite_wal(mode='PASSIVE')
            except Exception:
                logger.debug('Periodic SQLite WAL checkpoint failed', exc_info=True)
        if time.monotonic() - last_blob_prune >= BLOB_PRUNE_INTERVAL_SECONDS:
            last_blob_prune = time.monotonic()
            try:
                from cognitrix.sessions.blobs import prune_unreferenced_chat_blobs
                from cognitrix.tasks.step import prune_unreferenced_runtime_blobs

                await prune_unreferenced_chat_blobs()
                await prune_unreferenced_runtime_blobs()
            except Exception:
                logger.debug('Periodic blob cleanup failed', exc_info=True)
        await asyncio.sleep(TICK_SECONDS)


_health_run: asyncio.Task | None = None


def _start_nightly_health() -> None:
    """The nightly health checks, on their own: they call outside services
    for every person who asked, and a slow one must not hold up calendar
    watches, due tasks and everything else this tick does."""
    global _health_run
    if _health_run is not None and not _health_run.done():
        return

    async def run() -> None:
        try:
            from cognitrix import health

            await health.nightly_tick()
        except Exception:
            logger.exception('Nightly health check failed')

    _health_run = asyncio.get_running_loop().create_task(run())


async def automation_tick(now: datetime | None = None) -> int:
    """Agent wake-ups, new-mail, pull request and calendar-call checks, unanswered board questions, and queued trigger events (see tasks/automation.py)."""
    from cognitrix.tasks.automation import dispatch_trigger_events, fire_due_wakes

    given = now
    now = now or _utcnow()
    try:
        from cognitrix.tasks.mail_triggers import poll_mail_triggers

        await poll_mail_triggers(now)
    except Exception:
        logger.exception('Could not check for new mail')
    _start_nightly_health()
    try:
        from cognitrix.tasks.watch_triggers import poll_watch_triggers

        # The time as it is now, not as it was before the mail check: an
        # event about to start is judged against the real clock.
        await poll_watch_triggers(given)
    except Exception:
        logger.exception('Could not check watched pages, feeds, folders and calendars')
    try:
        from cognitrix.tasks.pr_watch import poll_pr_watches

        await poll_pr_watches(now)
    except Exception:
        logger.exception('Could not check watched pull requests')
    try:
        from cognitrix.meetings.calendar_calls import poll as poll_calendar_calls

        await poll_calendar_calls(now)
    except Exception:
        logger.exception('Could not check calendars for calls')
    try:
        from cognitrix.board.service import nudge_stale

        await nudge_stale(now.replace(tzinfo=UTC))
    except Exception:
        logger.exception('Could not bring up unanswered board questions')
    try:
        from cognitrix.board.schedules import run_due

        await run_due(now.replace(tzinfo=UTC))
    except Exception:
        logger.exception('Could not post scheduled board posts')
    try:
        from cognitrix.assistant.checkins import proactive_tick

        await proactive_tick(now.replace(tzinfo=UTC))
    except Exception:
        logger.exception('Proactive assistant tick failed')
    reported = 0
    try:
        from cognitrix.tasks.reports import deliver_due_reports

        reported = await deliver_due_reports(now)
    except Exception:
        logger.exception('Could not deliver task results to the agents that created them')
    return await fire_due_wakes(now) + await dispatch_trigger_events(now) + reported
