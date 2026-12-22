"""Tests for #11 startup ONNX embedder + ChromaMemoryStore background warm-up."""
from __future__ import annotations

import asyncio
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI

from cognitrix import app_settings
from cognitrix.api import main as api_main
from cognitrix.memory import semantic


async def test_warm_embedder_disabled_returns_false():
    # conftest sets COGNITRIX_MEMORY_EMBEDDINGS=0 and clears _embedder
    assert await semantic.warm_embedder() is False


async def test_warm_embedder_runs_off_event_loop_without_polluting_cache():
    main_thread = threading.current_thread().ident
    call_threads: list[int | None] = []

    def fake_embedder(texts):
        call_threads.append(threading.current_thread().ident)
        return [[1.0, 0.0] for _ in texts]

    semantic.set_embedder(fake_embedder)
    try:
        assert await semantic.warm_embedder() is True
        assert len(call_threads) == 1
        assert call_threads[0] != main_thread
        assert len(semantic._cache) == 0
    finally:
        semantic.set_embedder(None)


async def test_warm_embedder_handles_load_failure_gracefully():
    def broken_embedder(_texts):
        raise RuntimeError('onnx runtime missing')

    semantic.set_embedder(broken_embedder)
    try:
        assert await semantic.warm_embedder() is False
    finally:
        semantic.set_embedder(None)


async def test_warm_memory_runtime_warms_embedder_and_chroma(tmp_path, monkeypatch):
    import importlib.machinery
    import sys
    import types

    from cognitrix.config import settings
    from cognitrix.memory import chroma_store

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.delenv('DISABLE_VECTOR_STORE', raising=False)
    app_settings.override('COGNITRIX_MEMORY_EMBEDDINGS', '1')

    embedder_calls = []
    client_calls = []

    def fake_embedder(texts):
        embedder_calls.append(list(texts))
        return [[0.5, 0.5] for _ in texts]

    class FakeSettings:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class FakePersistentClient:
        def __init__(self, *, path=None, settings=None):
            client_calls.append((path, getattr(settings, 'kwargs', None)))

        def get_or_create_collection(self, *a, **k):
            raise AssertionError('warm-up must not create any Chroma collection')

        def create_collection(self, *a, **k):
            raise AssertionError('warm-up must not create any Chroma collection')

    def forbid_chroma_store(*a, **k):
        raise AssertionError('warm-up must not instantiate ChromaMemoryStore("agent_memory")')

    fake_chromadb = types.ModuleType('chromadb')
    fake_chromadb.__spec__ = importlib.machinery.ModuleSpec('chromadb', None)
    fake_chromadb.PersistentClient = FakePersistentClient  # type: ignore[attr-defined]
    fake_chromadb_config = types.ModuleType('chromadb.config')
    fake_chromadb_config.__spec__ = importlib.machinery.ModuleSpec('chromadb.config', None)
    fake_chromadb_config.Settings = FakeSettings  # type: ignore[attr-defined]

    semantic.set_embedder(fake_embedder)
    monkeypatch.setattr(chroma_store, 'ChromaMemoryStore', forbid_chroma_store)
    monkeypatch.setitem(sys.modules, 'chromadb', fake_chromadb)
    monkeypatch.setitem(sys.modules, 'chromadb.config', fake_chromadb_config)
    try:
        res = await api_main._warm_memory_runtime(delay=0)
        assert res == {'embedder': True, 'chroma': True}
        assert embedder_calls == [['warmup']]
        assert client_calls == [(str(tmp_path / 'chroma_db'), {'anonymized_telemetry': False})]

        # Respects DISABLE_VECTOR_STORE=true
        client_calls.clear()
        monkeypatch.setenv('DISABLE_VECTOR_STORE', 'true')
        res_no_chroma = await api_main._warm_memory_runtime(delay=0)
        assert res_no_chroma == {'embedder': True, 'chroma': False}
        assert client_calls == []
    finally:
        app_settings.override('COGNITRIX_MEMORY_EMBEDDINGS', None)
        semantic.set_embedder(None)


async def test_warm_memory_runtime_delays_past_warmup_snapshot_and_cancels_cleanly(monkeypatch):
    from cognitrix.common import warmup

    assert api_main._MEMORY_WARMUP_DELAY_SECONDS > warmup.LIBRARIES_AFTER_SECONDS

    slept: list[float] = []
    warmed: list[bool] = []

    async def fake_sleep(seconds: float):
        slept.append(seconds)

    async def fake_warm_embedder():
        warmed.append(True)
        return True

    monkeypatch.setattr(api_main.asyncio, 'sleep', fake_sleep)
    monkeypatch.setattr(semantic, 'enabled', lambda: True)
    monkeypatch.setattr(semantic, 'warm_embedder', fake_warm_embedder)
    monkeypatch.setenv('DISABLE_VECTOR_STORE', 'true')

    res = await api_main._warm_memory_runtime()
    assert slept == [api_main._MEMORY_WARMUP_DELAY_SECONDS]
    assert warmed == [True]
    assert res == {'embedder': True, 'chroma': False}

    # Cancelling during the startup delay aborts cleanly without touching embedder/chroma.
    warmed.clear()
    started = asyncio.Event()
    never = asyncio.Event()

    async def blocking_sleep(_seconds: float):
        started.set()
        await never.wait()

    monkeypatch.setattr(api_main.asyncio, 'sleep', blocking_sleep)
    task = asyncio.create_task(api_main._warm_memory_runtime(delay=10.0))
    await asyncio.wait_for(started.wait(), timeout=2.0)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert warmed == []


async def test_lifespan_spawns_nonblocking_memory_warmup_and_cancels_cleanly_on_shutdown(monkeypatch):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_warmup():
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def _noop(*a, **kw):
        return None

    async def _forever(*a, **kw):
        await asyncio.sleep(60)

    @asynccontextmanager
    async def _fake_relay(_app):
        yield

    monkeypatch.setattr(api_main, 'initialize_database', _noop)
    monkeypatch.setattr(api_main, 'run_recovery_pass', _noop)
    monkeypatch.setattr(api_main, 'scheduler_loop', _forever)
    monkeypatch.setattr(api_main, 'recovery_loop', _forever)
    monkeypatch.setattr(api_main, 'start_attachment_maintenance', lambda: None)
    monkeypatch.setattr(api_main, 'stop_attachment_maintenance', _noop)
    monkeypatch.setattr(api_main, 'relay_listener', _fake_relay)
    monkeypatch.setattr(api_main, '_warm_memory_runtime', slow_warmup)

    # Stub optional startup background services so lifespan test runs fast and isolated.
    from cognitrix import celery_worker, knowledge
    from cognitrix.arena import service as arena_svc
    from cognitrix.common import quiet, warmup
    from cognitrix.devices import service as dev_svc
    from cognitrix.hosted_apps import store as apps_store
    from cognitrix.meetings import live as mtg_live
    from cognitrix.meetings import notes as mtg_notes
    from cognitrix.sessions import resume as sess_resume
    from cognitrix.skills import manager as skill_mgr
    from cognitrix.swarms import service as swarm_svc
    from cognitrix.usage import harness_limits

    monkeypatch.setattr(dev_svc, 'service', lambda: type('D', (), {
        'hold_scheduling': lambda self: None, 'start': _noop, 'stop': _noop,
    })())
    monkeypatch.setattr(apps_store, 'sleeper_loop', _forever)
    monkeypatch.setattr(knowledge, 'refresher_loop', _forever)
    monkeypatch.setattr(mtg_notes, 'fail_interrupted', _noop)
    monkeypatch.setattr(mtg_live, 'resume_interrupted', _noop)
    monkeypatch.setattr(skill_mgr, 'get_skill_manager', lambda: type('S', (), {'discover_all': _noop})())
    monkeypatch.setattr(swarm_svc, 'recover', _noop)
    monkeypatch.setattr(arena_svc, 'recover', _noop)
    monkeypatch.setattr(sess_resume, 'recovery_loop', _forever)
    monkeypatch.setattr(sess_resume, 'shutting_down', lambda: None)
    monkeypatch.setattr(harness_limits, 'waiting_loop', _forever)
    monkeypatch.setattr(warmup, 'start', lambda *a, **kw: None)
    monkeypatch.setattr(warmup, 'stop', lambda *a, **kw: None)
    monkeypatch.setattr(warmup, 'done_event', lambda: threading.Event())
    monkeypatch.setattr(quiet, 'start', lambda *a, **kw: None)
    monkeypatch.setattr(quiet, 'stop', lambda *a, **kw: None)
    monkeypatch.setattr(celery_worker, 'stop_worker_when_idle_loop', _forever)

    test_app = FastAPI()
    async with api_main.lifespan(test_app):
        # Startup completed without waiting on the 60s warmup task.
        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert not cancelled.is_set()

    # Shutdown canceled and awaited the background warmup task cleanly.
    assert cancelled.is_set()
