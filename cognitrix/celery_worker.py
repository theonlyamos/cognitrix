import asyncio
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from celery import Celery
from celery.signals import (
    task_failure,
    task_postrun,
    task_prerun,
    task_success,
    worker_process_init,
)

from cognitrix.app_settings import get as app_setting
from cognitrix.common.encoding import utf8_child_env
from cognitrix.config import COGNITRIX_WORKDIR, initialize_database
from cognitrix.tasks.base import Task, TaskStatus
from cognitrix.tasks.completion import (
    deliver_completion_notification,
    project_task_status,
)
from cognitrix.tasks.repository import ActiveRunExists, RunRepository
from cognitrix.tasks.run import TaskRun, TaskRunStatus, utc_now

logging.basicConfig(
    format='%(asctime)s - %(levelname)s - [%(filename)s:%(lineno)d] - %(message)s',
    datefmt='%d-%b-%y %H:%M:%S',
    level=logging.INFO
)
logger = logging.getLogger('cognitrix.log')

# Settings > Advanced > Database and job queue (or the first-start Server setup).
_CONFIGURED_BROKER = app_setting('CELERY_BROKER_URL', '').strip()
REDIS_BROKER_URL = _CONFIGURED_BROKER or 'redis://localhost:6379/0'

# Filesystem-broker fallback: queue messages as files under the cognitrix
# workdir, consumed by a locally auto-spawned worker (see ensure_local_worker).
QUEUE_DIR = Path(COGNITRIX_WORKDIR) / 'celery-queue'
WORKER_PIDFILE = QUEUE_DIR / 'worker.pid'
WORKER_LOGFILE = QUEUE_DIR / 'worker.log'


def _redis_reachable(timeout: float = 2.0) -> bool:
    parsed = urlparse(REDIS_BROKER_URL)
    host, port = parsed.hostname or 'localhost', parsed.port or 6379
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# How long the start-up look for a Redis nobody set up may take. A Redis on
# this machine answers in a few thousandths of a second. On Windows a closed
# local port is not refused at once: the connection is retried for about two
# seconds, for "localhost" once per address family, so the old two-second
# limit cost every start of the engine up to four seconds of waiting.
_UNSET_BROKER_PROBE_SECONDS = 0.25


def _use_filesystem_broker() -> bool:
    if os.environ.get('CELERY_FORCE_FILESYSTEM'):
        return True
    if _CONFIGURED_BROKER:
        return False
    if os.environ.get('COGNITRIX_DESKTOP'):
        # The desktop app runs its own task worker on the file queue. A Redis
        # that happens to be on this computer has no Cognitrix worker reading
        # it, so runs sent there would wait forever; don't look for one.
        return True
    return not _redis_reachable(_UNSET_BROKER_PROBE_SECONDS)


# Broker mode is decided once, at import: Redis when it was set in Settings or
# is found on this machine, otherwise the filesystem
# fallback. The auto-spawned fallback worker inherits CELERY_FORCE_FILESYSTEM=1
# so the enqueuing process and the worker always agree on the broker, even if
# Redis comes up in between.
USE_FILESYSTEM_BROKER = _use_filesystem_broker()

if USE_FILESYSTEM_BROKER:
    try:
        for _sub in ('out', 'control'):
            (QUEUE_DIR / _sub).mkdir(parents=True, exist_ok=True)
        # Queue messages and worker.log accumulate agent/LLM output — keep them
        # owner-only on shared POSIX machines (no-op on Windows).
        os.chmod(QUEUE_DIR, 0o700)
    except OSError:
        # Unwritable workdir: leave the dirs missing. broker_available() then
        # reports False and the Run route degrades to its 503.
        logger.exception("Could not prepare the filesystem broker directory")
    celery = Celery('tasks', broker='filesystem://')
    celery.conf.update(
        broker_transport_options={
            'data_folder_in': str(QUEUE_DIR / 'out'),
            'data_folder_out': str(QUEUE_DIR / 'out'),
            'control_folder': str(QUEUE_DIR / 'control'),
        },
        # No result backend on the filesystem broker — task state lives in the
        # app DB (via the signal handlers below), results are never read.
        task_ignore_result=True,
    )
    logger.info('Celery: Redis unreachable, using filesystem broker at %s', QUEUE_DIR)
else:
    celery = Celery('tasks', broker=REDIS_BROKER_URL, backend=REDIS_BROKER_URL)
    celery.conf.update(
        worker_send_task_events=True,
        task_send_sent_event=True,
        task_track_started=True,
        task_track_received=True,
        broker_transport_options={'socket_connect_timeout': 3},
        broker_connection_retry_on_startup=True,
    )


def broker_available(timeout: float = 2.0) -> bool:
    """Quick probe of the Celery broker. Lets the API fail fast with a 503
    instead of blocking on Celery's connection-retry loop when the broker is
    down — without weakening the worker's own reconnect behaviour."""
    if USE_FILESYSTEM_BROKER:
        return os.access(QUEUE_DIR / 'out', os.W_OK)
    return _redis_reachable(timeout)


def _pid_alive(pid: int) -> bool:
    """True if `pid` plausibly is our worker. On Windows this also checks the
    process image looks like python/celery, so a recycled PID from a stale
    pidfile can't masquerade as a running worker."""
    if sys.platform == 'win32':
        import ctypes
        from ctypes import wintypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != STILL_ACTIVE:
                return False
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buf))
            if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                image = Path(buf.value).name.lower()
                # 'cognitrix' covers the desktop app's frozen engine, which
                # runs its worker as `cognitrix-engine.exe worker`.
                return any(name in image for name in ('python', 'celery', 'cognitrix'))
            return True
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True  # alive, just not ours to signal
    except OSError:
        return False


_worker_proc: subprocess.Popen | None = None

# The local worker is a second copy of the engine's libraries in memory (about
# 100 MB). It is started when a run is queued; once nothing has been queued or
# running for this long it is stopped again, and the next run starts a new one
# (about a second). See stop_worker_when_idle_loop.
IDLE_STOP_SECONDS = 600.0
# Starting, stopping and "is it still wanted" are decided one at a time, so a
# run queued at the moment the worker is being stopped gets a fresh worker.
_worker_lock = threading.RLock()
# When the worker was last needed: a run was queued, or one was seen in progress.
_worker_wanted_at = 0.0


def worker_command() -> list[str]:
    """Command line for the local fallback worker.

    A PyInstaller build (the desktop app's engine) has no interpreter to run
    `-m celery` with, so it re-runs its own executable in worker mode; see
    cognitrix/desktop.py."""
    worker_args = ['--pool=solo', '--loglevel=info', f'--pidfile={WORKER_PIDFILE}']
    if getattr(sys, 'frozen', False):
        return [sys.executable, 'worker', *worker_args]
    return [sys.executable, '-m', 'celery', '-A', 'cognitrix.celery_worker', 'worker', *worker_args]


def local_worker_running() -> bool:
    """True when a fallback worker started by this or an earlier engine is up."""
    global _worker_proc
    # Under the lock: stop_idle_local_worker clears _worker_proc from another thread.
    with _worker_lock:
        proc = _worker_proc
        if proc is not None:
            if proc.poll() is None:
                return True
            # It ended on its own (and poll() reaped it): forget it.
            _worker_proc = None
    try:
        return _pid_alive(int(WORKER_PIDFILE.read_text(encoding='utf-8').strip()))
    except (OSError, ValueError):
        return False


def stop_local_worker(timeout: float = 5.0) -> None:
    """Stop the fallback worker this process started, if any. The desktop
    engine calls this on exit so quitting the app doesn't leave a worker
    behind. Workers started by someone else are left alone."""
    global _worker_proc
    with _worker_lock:
        proc, _worker_proc = _worker_proc, None
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            # Reap it, so it doesn't stay behind as a zombie and its pidfile
            # isn't removed (and a new worker started) while it still exits.
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                logger.warning('The local task worker (pid %s) did not exit after being killed', proc.pid)
        WORKER_PIDFILE.unlink(missing_ok=True)


def worker_still_wanted() -> None:
    """Note that the worker has work (a run is queued or in progress)."""
    global _worker_wanted_at
    with _worker_lock:
        _worker_wanted_at = time.monotonic()


def _runs_waiting_in_queue() -> bool:
    """True when a queued run's message is still in the file queue."""
    try:
        with os.scandir(QUEUE_DIR / 'out') as entries:
            return any(entry.name.endswith('.msg') for entry in entries)
    except FileNotFoundError:
        # Nothing has been queued yet. Any other error leaves the worker running.
        return False


def own_worker_idle_for(seconds: float) -> bool:
    """True when this process started a worker that is up and hasn't been needed for ``seconds``."""
    with _worker_lock:
        proc = _worker_proc
        return proc is not None and proc.poll() is None and time.monotonic() - _worker_wanted_at >= seconds


def stop_idle_local_worker(idle_seconds: float = IDLE_STOP_SECONDS) -> bool:
    """Stop the worker this process started if it hasn't been needed for
    ``idle_seconds`` and nothing waits in its queue. True when it was stopped.

    The caller has already seen that no run is queued or in progress. A run
    queued since then went through ensure_local_worker, which noted the worker
    as wanted, so it is not stopped under that run; one queued after the stop
    finds no worker and starts a new one.
    """
    with _worker_lock:
        if not own_worker_idle_for(idle_seconds) or _runs_waiting_in_queue():
            return False
        stop_local_worker()
        logger.info('Stopped the local task worker: nothing to run for %d minutes', idle_seconds // 60)
        return True


async def stop_worker_when_idle_loop(
    check_seconds: float = 60.0, idle_seconds: float = IDLE_STOP_SECONDS,
) -> None:
    """While the engine runs: stop the local worker once it has had nothing to
    do for a while, so it doesn't hold its memory between runs."""
    if not USE_FILESYSTEM_BROKER:
        return
    from cognitrix.tasks.repository import RunRepository

    repository = RunRepository()
    while True:
        await asyncio.sleep(check_seconds)
        try:
            if _worker_proc is None:
                continue
            if await repository.any_active():
                worker_still_wanted()
                continue
            if own_worker_idle_for(idle_seconds):
                await asyncio.to_thread(stop_idle_local_worker, idle_seconds)
        except Exception:
            logger.exception('Could not check whether the task worker is idle')


def ensure_local_worker() -> bool:
    """On the filesystem fallback broker, make sure a local solo-pool worker is
    running, spawning one if needed. Returns False when the worker could not be
    started (callers should report the queue as unavailable). No-op (True) on a
    real (Redis) broker, where workers are managed externally.

    ponytail: pidfile check has a small race while a fresh worker boots, so two
    rapid Run clicks can spawn two workers; the queue still delivers each
    message once. Add a lockfile if that ever matters.
    """
    if not USE_FILESYSTEM_BROKER:
        return True
    with _worker_lock:
        # A run is about to be queued: whatever happens, the worker is wanted from now.
        worker_still_wanted()
        return _ensure_local_worker()


def _ensure_local_worker() -> bool:
    global _worker_proc
    try:
        # Our own child first: poll() is ground truth, and reaps the zombie a
        # crashed worker leaves on POSIX (which would fool the pidfile check).
        if _worker_proc is not None and _worker_proc.poll() is None:
            return True
        # A worker started outside this process (e.g. before an API restart).
        try:
            if _pid_alive(int(WORKER_PIDFILE.read_text(encoding='utf-8').strip())):
                return True
        except (OSError, ValueError):
            pass
        # The pid is dead — remove the stale pidfile ourselves. Celery's own
        # stale check can't on Windows (os.kill(pid, 0) never raises the
        # ESRCH/EPERM it treats as stale), so a leftover file would make every
        # new worker exit with "Pidfile already exists".
        WORKER_PIDFILE.unlink(missing_ok=True)

        # The worker's stdout is a log file, which Windows would otherwise
        # encode as cp1252 and fail on the first emoji a tool prints.
        env = {**utf8_child_env(), 'CELERY_WORKER_MODE': '1', 'CELERY_FORCE_FILESYSTEM': '1'}
        if not getattr(sys, 'frozen', False):
            # Pin the child's imports to this process's package set: celery's
            # re-exec on Windows can land on the venv's base interpreter
            # (billiard uses sys.executable with no venv fix-up), and
            # PYTHONPATH wins over whatever site-packages that interpreter has.
            env['PYTHONPATH'] = os.pathsep.join(p for p in sys.path if p)
        kwargs: dict = {}
        if sys.platform == 'win32':
            kwargs['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        else:
            kwargs['start_new_session'] = True
        with open(WORKER_LOGFILE, 'ab') as log:
            proc = subprocess.Popen(
                worker_command(), stdout=log, stderr=log, env=env, **kwargs,
            )
        # Catch instant deaths (missing deps, bad CLI) so the route can 503
        # instead of enqueueing to nobody. Runs off the event loop (to_thread).
        time.sleep(1.0)
        if proc.poll() is not None:
            logger.error(
                "Fallback worker exited immediately (code %s) — see %s",
                proc.returncode, WORKER_LOGFILE,
            )
            return False
        _worker_proc = proc
        logger.info('Spawned local Celery fallback worker (log: %s)', WORKER_LOGFILE)
        return True
    except Exception:
        logger.exception("Could not start the local fallback worker")
        return False


# aiosqlite connections are bound to the event loop that created them, so every
# async DB call in a given process must run on ONE persistent loop. asyncio.run()
# would create/close a fresh loop per call and break the shared connection, and
# asyncio.get_event_loop() is deprecated on 3.12+; hence this explicit loop.
# NOTE: this assumes one process per worker (Celery's default prefork pool, or
# the solo pool the fallback worker uses). A threads/gevent pool would share
# this loop across threads and break run_until_complete — switch to a
# per-thread loop if you change the pool.
_loop: asyncio.AbstractEventLoop | None = None


def _get_loop() -> asyncio.AbstractEventLoop:
    global _loop
    if _loop is None or _loop.is_closed():
        _loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_loop)
    return _loop


def _run(coro):
    """Run a coroutine to completion on this process's persistent loop."""
    return _get_loop().run_until_complete(coro)


def _init_db():
    # run_until_complete can't drive a loop that's already running — e.g. when
    # the async web app imports this module inside asyncio.run(). Attempting it
    # there raises and leaks an un-awaited initialize_database() coroutine. The
    # host app initialises the DB in its own startup, so just skip.
    try:
        asyncio.get_running_loop()
        return
    except RuntimeError:
        pass
    try:
        _run(initialize_database())
    except Exception:
        # Schema, reconciliation, and index failures make durable-run fencing
        # unsafe.  Let Celery abort this worker process instead of consuming
        # jobs against a partially initialized database.
        logger.exception("Database initialization failed")
        raise


# Fallback init for non-worker importers (e.g. the API enqueuing jobs, or a
# standalone script). initialize_database is idempotent, so this is harmless
# and redundant when the host app already inits the DB in its own startup.
# Celery worker children set CELERY_WORKER_MODE and init per process via the
# signals below instead (each fork is a fresh process).
if not os.environ.get('CELERY_WORKER_MODE'):
    _init_db()


# worker_process_init covers every pool: it fires in each prefork child and —
# despite the name — also in the solo pool's main process (celery solo.py sends
# it from TaskPool.__init__). worker_init is deliberately NOT hooked: it fires
# pre-fork in the prefork parent, and initialising there would create this
# module's event loop before the fork, leaving every child sharing the
# parent's loop (see the loop note above).
@worker_process_init.connect
def init_worker_process(**kwargs):
    _init_db()


@task_prerun.connect
def task_prerun_handler(task_id, task, *args, **kwargs):
    logger.info(f"Task started: {task_id}")
    task_obj = _run(Task.find_one({'pid': task_id}))
    # Never resurrect a terminal task: a job whose task was cancelled while
    # still queued must stay CANCELLED so the orchestrator's entry guard can
    # skip the run. The orchestrator sets IN_PROGRESS itself at entry anyway.
    if task_obj and task_obj.status in (TaskStatus.PENDING, TaskStatus.IN_PROGRESS):
        task_obj.status = TaskStatus.IN_PROGRESS
        _run(task_obj.save())


@task_postrun.connect
def task_postrun_handler(task_id, task, *args, retval=None, state=None, **kwargs):
    logger.info(f"Task completed: {task_id}, State: {state}")
    run_record = _run(TaskRun.find_one({'queue_job_id': task_id}))
    if run_record is not None:
        # Celery SUCCESS means only that the message returned. A late queued
        # message may return successfully after recovery already failed or
        # cancelled the authoritative TaskRun.
        _run(project_task_status(run_record.task_id))
        _run(deliver_completion_notification(run_record.id))
        return
    task_obj = _run(Task.find_one({'pid': task_id}))
    # Backstop only — the orchestrator writes terminal statuses itself. Touch
    # the task ONLY when still IN_PROGRESS (a pre-terminal crash): anything
    # else would clobber CANCELLED (cancel returns SUCCESS) or an
    # orchestrator-written FAILED/COMPLETED.
    if task_obj and task_obj.status == TaskStatus.IN_PROGRESS:
        task_obj.status = TaskStatus.COMPLETED if state == 'SUCCESS' else TaskStatus.FAILED
        _run(task_obj.save())


@task_success.connect
def task_success_handler(sender=None, result=None, **kwargs):
    logger.info(f"Task succeeded: {sender.request.id}")  # type: ignore


@task_failure.connect
def task_failure_handler(sender=None, task_id=None, exception=None, **kwargs):
    logger.error(f"Task failed: {task_id}, Exception: {exception}")


@celery.task(name="task_run")
def run_task(run_id):
    run_record = _run(TaskRun.get(run_id))
    if run_record:
        task = _run(Task.get(run_record.task_id))
        if task is None:
            _run(
                RunRepository().mutate(
                    run_record.id,
                    claim=None,
                    updates={
                        'status': TaskRunStatus.FAILED.value,
                        'error_code': 'task_missing',
                        'error': 'owning task no longer exists',
                        'completed_at': utc_now(),
                    },
                    expected_statuses={TaskRunStatus.QUEUED},
                )
            )
            return None
        run = _run(task.start(run=run_record))
        # Return a plain id, never the TaskRun model: on Redis deployments the
        # result backend JSON-serializes the retval, and a pydantic model would
        # raise EncodeError AFTER a successful run (flipping it to FAILED).
        return getattr(run, 'id', None)
    return None


@celery.task(name="generic_task")
def run_legacy_task(task_id, resume=False):
    """Compatibility adapter for task-id messages published before v2.

    The old Celery task name remains registered, but it first creates the one
    durable run identity and then enters the same pre-created-run path as new
    messages. New publications use ``task_run`` and carry only a run id.
    """
    task = _run(Task.get(task_id))
    if task is None:
        return None
    resume_from_run_id = None
    if resume:
        prior = _run(TaskRun.find({'task_id': task_id})) or []
        resumable = [
            run for run in prior
            if run.status in (TaskRunStatus.FAILED, TaskRunStatus.CANCELLED)
        ]
        if resumable:
            resume_from_run_id = max(
                resumable,
                key=lambda item: (item.json().get('created_at') or '', str(item.id)),
            ).id
    create_kwargs = {'task_id': task_id, 'actor_key': 'system'}
    # Payloads published before the durable ACL rollout may hydrate through a
    # compatibility object without resource fields. The orchestrator still
    # rejects any resume from an unsnapshotted source.
    if hasattr(task, 'team_id') or hasattr(task, 'assigned_agents'):
        create_kwargs.update(
            acl_team_id=getattr(task, 'team_id', None),
            acl_agent_ids=list(getattr(task, 'assigned_agents', None) or []),
        )
    if resume_from_run_id is not None:
        create_kwargs['resume_from_run_id'] = resume_from_run_id
    try:
        run_record = _run(
            RunRepository().create_queued(**create_kwargs)
        )
    except ActiveRunExists:
        return None
    run = _run(task.start(run=run_record))
    return getattr(run, 'id', None)


if __name__ == '__main__':
    celery.start()
