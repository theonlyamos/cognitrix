"""The engine hands memory back when it goes quiet, and the local task worker rests when it has nothing to run."""
import asyncio
import gc
import sys
import threading

import pytest

from cognitrix import celery_worker
from cognitrix.common import quiet
from cognitrix.tasks.events import TaskRunEvent
from cognitrix.tasks.repository import RunRepository
from cognitrix.tasks.run import TaskRun, TaskRunHead, TaskRunStatus

CAN_HAND_BACK = sys.platform.startswith('linux') or sys.platform == 'win32'


# --- the engine's own memory -------------------------------------------------

@pytest.mark.skipif(not CAN_HAND_BACK, reason='memory is handed back on Linux and Windows')
def test_memory_in_use_can_be_read_and_handed_back():
    before = quiet.resident_bytes()
    assert before and before > 1_000_000
    held = [bytes(1000) + bytes([i % 251]) for i in range(60_000)]  # about 60 MB of small blocks
    assert len(held) == 60_000
    grown = quiet.resident_bytes()
    del held
    assert quiet.hand_back() is True
    after = quiet.resident_bytes()
    assert after is not None and after < grown


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows releases pages from the working set')
def test_windows_releases_what_the_engine_is_not_touching():
    block = bytearray(64 * 1024 * 1024)
    for at in range(0, len(block), 4096):
        block[at] = 1
    before = quiet.resident_bytes()
    assert quiet.hand_back() is True
    after = quiet.resident_bytes()
    # The block is still ours and still holds its data; it just isn't kept in RAM while untouched.
    assert after < before - 32 * 1024 * 1024
    assert block[4096] == 1


def test_handing_back_drops_cached_source_lines():
    import linecache

    assert linecache.getline(quiet.__file__, 1)
    assert quiet.__file__ in linecache.cache
    quiet.hand_back()
    assert quiet.__file__ not in linecache.cache


def test_settling_sets_existing_objects_aside_from_collection():
    try:
        count = quiet.settle()
        assert count > 1000
        assert gc.get_freeze_count() == count
    finally:
        gc.unfreeze()


def run_quiet_thread(monkeypatch, cpu_used_per_look):
    """Run the quiet thread's loop over the given processor time per look; returns when memory was handed back."""
    looks = iter(cpu_used_per_look)
    clock = {'now': 0.0, 'look': 0}
    handed_back_at = []

    class Stop:
        def is_set(self):
            return False

        def wait(self, seconds):
            try:
                clock['now'] += next(looks)
            except StopIteration:
                return True
            clock['look'] += 1
            return False

    monkeypatch.setattr(quiet, '_stop', Stop())
    monkeypatch.setattr(quiet, 'settle', lambda: 0)
    monkeypatch.setattr(quiet.time, 'process_time', lambda: clock['now'])
    monkeypatch.setattr(quiet, 'hand_back', lambda: handed_back_at.append(clock['look']) or True)
    quiet._run(None, quiet.CHECK_SECONDS)  # noqa: SLF001
    return handed_back_at


def test_memory_is_handed_back_on_the_first_quiet_look_after_work(monkeypatch):
    busy, idle = quiet.BUSY_CPU_SECONDS * 3, quiet.BUSY_CPU_SECONDS / 10
    # Start-up counts as work: the first quiet look hands back what it left.
    assert run_quiet_thread(monkeypatch, [idle, idle, idle]) == [1]
    # Nothing while busy, once when it goes quiet, nothing again until more work.
    assert run_quiet_thread(monkeypatch, [busy, busy, idle, idle, idle, busy, idle, idle]) == [3, 7]


def test_settling_waits_for_the_libraries_loaded_after_start(monkeypatch):
    order = []
    loaded = threading.Event()

    class Stop:
        def is_set(self):
            return False

        def wait(self, seconds):
            return True

    monkeypatch.setattr(quiet, '_stop', Stop())
    monkeypatch.setattr(quiet, 'settle', lambda: order.append('settled') or 0)
    monkeypatch.setattr(quiet, 'SETTLE_WAIT_SECONDS', 5)
    thread = threading.Thread(target=quiet._run, args=(loaded, 30))  # noqa: SLF001
    thread.start()
    thread.join(0.2)
    assert order == []
    order.append('loaded')
    loaded.set()
    thread.join(5)
    assert order == ['loaded', 'settled']


# --- the local task worker ---------------------------------------------------

class FakeWorker:
    def __init__(self):
        self.stopped = False

    def poll(self):
        return 0 if self.stopped else None

    def terminate(self):
        self.stopped = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.stopped = True


@pytest.fixture
def worker(tmp_path, monkeypatch):
    queue = tmp_path / 'celery-queue'
    (queue / 'out').mkdir(parents=True)
    proc = FakeWorker()
    monkeypatch.setattr(celery_worker, 'USE_FILESYSTEM_BROKER', True)
    monkeypatch.setattr(celery_worker, 'QUEUE_DIR', queue)
    monkeypatch.setattr(celery_worker, 'WORKER_PIDFILE', queue / 'worker.pid')
    monkeypatch.setattr(celery_worker, '_worker_proc', proc)
    monkeypatch.setattr(celery_worker, '_worker_wanted_at', celery_worker.time.monotonic() - 3600)
    return proc


def test_an_idle_worker_is_stopped(worker):
    assert celery_worker.stop_idle_local_worker(600) is True
    assert worker.stopped
    assert celery_worker._worker_proc is None  # noqa: SLF001
    # Nothing left to stop.
    assert celery_worker.stop_idle_local_worker(600) is False


def test_a_worker_wanted_lately_is_left_running(worker):
    celery_worker.worker_still_wanted()
    assert celery_worker.stop_idle_local_worker(600) is False
    assert not worker.stopped


def test_a_worker_with_a_run_waiting_in_its_queue_is_left_running(worker):
    (celery_worker.QUEUE_DIR / 'out' / '123_abc.celery.msg').write_text('{}', encoding='utf-8')
    assert celery_worker.stop_idle_local_worker(600) is False
    assert not worker.stopped


def test_queueing_a_run_marks_the_worker_as_wanted(worker):
    assert celery_worker.own_worker_idle_for(600)
    assert celery_worker.ensure_local_worker() is True  # ours is up: nothing started
    assert not celery_worker.own_worker_idle_for(600)
    assert celery_worker.stop_idle_local_worker(600) is False


def test_a_run_queued_after_the_stop_gets_a_new_worker(worker, monkeypatch):
    started = []

    class Started(FakeWorker):
        pass

    def popen(command, **kwargs):
        started.append(command)
        return Started()

    monkeypatch.setattr(celery_worker.subprocess, 'Popen', popen)
    monkeypatch.setattr(celery_worker.time, 'sleep', lambda seconds: None)
    monkeypatch.setattr(celery_worker, 'WORKER_LOGFILE', celery_worker.QUEUE_DIR / 'worker.log')
    assert celery_worker.stop_idle_local_worker(600) is True
    assert celery_worker.ensure_local_worker() is True
    assert len(started) == 1
    assert isinstance(celery_worker._worker_proc, Started)  # noqa: SLF001


@pytest.fixture
async def runs_db(tmp_path):
    from odbms import DBMS

    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'runs.db'))
    for model in (TaskRun, TaskRunHead, TaskRunEvent):
        await model.create_table_async()


@pytest.mark.relational  # task runs need a relational database
@pytest.mark.asyncio
async def test_a_run_counts_as_active_until_it_ends(runs_db):
    repository = RunRepository()
    assert await repository.any_active() is False
    created = await repository.create_queued(task_id='task-footprint')
    assert await repository.any_active() is True
    claim = await repository.claim(created.id, owner='worker-a')
    assert await repository.any_active() is True
    await repository.mutate(
        created.id, claim=claim,
        updates={'status': TaskRunStatus.COMPLETED.value, 'completed_at': 'now'},
        expected_statuses={TaskRunStatus.RUNNING},
    )
    assert await repository.any_active() is False


@pytest.mark.asyncio
async def test_the_engine_stops_the_worker_only_once_no_run_is_active(worker, monkeypatch):
    active = {'now': True}

    class Runs:
        async def any_active(self):
            return active['now']

    import cognitrix.tasks.repository as repository_module

    monkeypatch.setattr(repository_module, 'RunRepository', Runs)
    loop = asyncio.create_task(celery_worker.stop_worker_when_idle_loop(check_seconds=0.01, idle_seconds=0.05))
    try:
        await asyncio.sleep(0.2)
        # A run is in progress: however long ago the last one was queued, the worker stays.
        assert not worker.stopped
        active['now'] = False
        await asyncio.sleep(0.03)
        assert not worker.stopped  # it only just finished
        for _ in range(100):
            if worker.stopped:
                break
            await asyncio.sleep(0.02)
        assert worker.stopped
    finally:
        loop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop
