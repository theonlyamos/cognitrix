"""Warm harness process pool, installation drain gate, and hot-swappable MCP bridge."""
from __future__ import annotations

import asyncio
import contextvars
import json
import os
import threading
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from cognitrix.providers import harness, harness_pool
from cognitrix.providers import harness_updates as hu
from cognitrix.providers.harness_bridge import Bridge, lendable
from cognitrix.providers.harness_pool import (
    POOLABLE_HARNESSES,
    HarnessPool,
    PooledProcess,
    PoolKey,
    env_hash,
    is_poolable_key,
)


def _tool_dict(name: str, **props: Any) -> dict[str, Any]:
    return {
        'type': 'function',
        'function': {
            'name': name,
            'description': f'Tool {name}',
            'parameters': {'type': 'object', 'properties': props},
        },
    }


async def _mcp_rpc(url: str, method: str, params: dict[str, Any] | None = None) -> httpx.Response:
    headers = {
        'Content-Type': 'application/json',
        'Accept': 'application/json, text/event-stream',
        'MCP-Protocol-Version': '2025-06-18',
    }
    payload = {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}}
    async with httpx.AsyncClient(trust_env=False) as client:
        return await client.post(url, headers=headers, json=payload, timeout=10.0)


class _FakeProc:
    def __init__(self, *, alive: bool = True) -> None:
        self.returncode: int | None = None if alive else 0
        self.detached: bool = False
        self.exited = threading.Event()
        if not alive:
            self.exited.set()
        self.killed = False

    def poll(self) -> int | None:
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self.exited.set()

    def wait(self, timeout: float | None = None) -> int:
        self.exited.wait(timeout)
        return 0 if self.returncode is None else self.returncode


class _FakeBridge:
    def __init__(self, *, bound: bool = True) -> None:
        self.bound = bound
        self.unbind_calls = 0
        self.stop_calls = 0

    @property
    def is_bound(self) -> bool:
        return self.bound

    def unbind(self) -> None:
        self.bound = False
        self.unbind_calls += 1

    async def stop(self) -> None:
        self.bound = False
        self.stop_calls += 1


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


def _make_key(
    key: str = 'antigravity-cli',
    program: str = '/usr/local/bin/agy',
    cwd: str = '/work/repo',
    **overrides: Any,
) -> PoolKey:
    defaults: dict[str, Any] = {
        'key': key,
        'program': program,
        'cwd': cwd,
        'extra_dirs': ('/work/extra',),
        'model': 'gemini-3.8-flash-medium',
        'effort': 'medium',
        'env_hash': 'abc123',
        'mode': 'edit',
        'mcp_enabled': True,
    }
    defaults.update(overrides)
    return PoolKey(**defaults)


def _make_entry(
    pool_key: PoolKey | None = None,
    *,
    session_id: str = '',
    alive: bool = True,
    peer_closed: bool = False,
    bridge: Any = None,
    loop: asyncio.AbstractEventLoop | None = None,
    in_use: bool = True,
) -> PooledProcess:
    proc = _FakeProc(alive=alive)
    peer = SimpleNamespace(closed=peer_closed)
    return PooledProcess(
        pool_key=pool_key or _make_key(),
        proc=proc,  # type: ignore[arg-type]
        queue=asyncio.Queue(),
        peer=peer,
        bridge=bridge,
        session_id=session_id,
        protocol_version=1,
        in_use=in_use,
        loop=loop,
    )


# --- Bridge hot-swap & fail-closed tests -----------------------------------------


async def test_bridge_starts_unbound_and_fails_closed():
    bridge = await Bridge().start()
    try:
        assert bridge.is_running
        assert not bridge.is_bound
        assert bridge.tool_names() == []

        listed = (await _mcp_rpc(bridge.url, 'tools/list')).json()['result']['tools']
        assert listed == []
        assert not bridge.listed

        call_res = (await _mcp_rpc(bridge.url, 'tools/call', {'name': 'Lookup', 'arguments': {}})).json()['result']
        assert call_res['isError'] is True
        assert 'idle' in call_res['content'][0]['text'].lower()

        approve_res = (await _mcp_rpc(bridge.url, 'tools/call', {
            'name': 'approve',
            'arguments': {'tool_name': 'Bash', 'input': {'command': 'ls'}},
        })).json()['result']
        assert approve_res['isError'] is True
        payload = json.loads(approve_res['content'][0]['text'])
        assert payload['behavior'] == 'deny'
        assert 'idle' in payload['message'].lower()
    finally:
        await bridge.stop()
    assert not bridge.is_running
    assert not bridge.is_bound


async def test_bridge_rebind_unbind_rebind_isolates_turns_on_one_url():
    turn_user = contextvars.ContextVar('turn_user', default='nobody')
    turn1_calls: list[tuple[str, dict[str, Any], str]] = []
    turn2_calls: list[tuple[str, dict[str, Any], str]] = []
    turn1_approvals: list[tuple[str, dict[str, Any]]] = []

    async def call_turn1(name: str, args: dict[str, Any]) -> tuple[str, bool]:
        turn1_calls.append((name, args, turn_user.get()))
        return f't1:{name}:{turn_user.get()}', True

    async def approve_turn1(name: str, params: dict[str, Any]) -> tuple[bool, str]:
        turn1_approvals.append((name, params))
        return True, ''

    async def call_turn2(name: str, args: dict[str, Any]) -> tuple[str, bool]:
        turn2_calls.append((name, args, turn_user.get()))
        return f't2:{name}:{turn_user.get()}', True

    turn_user.set('alice')
    ctx1 = contextvars.copy_context()
    bridge = await Bridge(
        tools=lendable([_tool_dict('Search Notes', q={'type': 'string'})]),
        call_tool=call_turn1,
        approve=approve_turn1,
        context=ctx1,
    ).start()
    stable_url = bridge.url
    turn_user.set('outside')

    try:
        # Turn 1 bound
        assert bridge.is_bound
        assert bridge.tool_names() == ['Search_Notes']
        listed1 = (await _mcp_rpc(stable_url, 'tools/list')).json()['result']['tools']
        assert [t['name'] for t in listed1] == ['Search_Notes', 'approve']
        assert bridge.listed is True

        r1 = (await _mcp_rpc(stable_url, 'tools/call', {
            'name': 'Search_Notes', 'arguments': {'q': 'hello'},
        })).json()['result']
        assert r1['isError'] is False
        assert r1['content'][0]['text'] == 't1:Search Notes:alice'

        a1 = (await _mcp_rpc(stable_url, 'tools/call', {
            'name': 'approve', 'arguments': {'tool_name': 'Bash', 'input': {'command': 'echo hi'}},
        })).json()['result']
        assert json.loads(a1['content'][0]['text'])['behavior'] == 'allow'
        assert len(turn1_approvals) == 1

        # Unbind between turns -> fail closed, zero leakage
        bridge.unbind()
        assert not bridge.is_bound
        assert bridge.tool_names() == []
        listed_idle = (await _mcp_rpc(stable_url, 'tools/list')).json()['result']['tools']
        assert listed_idle == []

        idle_call = (await _mcp_rpc(stable_url, 'tools/call', {
            'name': 'Search_Notes', 'arguments': {'q': 'leak'},
        })).json()['result']
        assert idle_call['isError'] is True
        assert len(turn1_calls) == 1

        idle_approve = (await _mcp_rpc(stable_url, 'tools/call', {
            'name': 'approve', 'arguments': {'tool_name': 'Bash', 'input': {'command': 'rm -rf /'}},
        })).json()['result']
        assert idle_approve['isError'] is True
        assert json.loads(idle_approve['content'][0]['text'])['behavior'] == 'deny'
        assert len(turn1_approvals) == 1

        # Rebind for Turn 2 on the exact same URL (different user, different tools, approve disabled)
        turn_user.set('bob')
        ctx2 = contextvars.copy_context()
        turn_user.set('outside')
        bridge.rebind(
            tools=lendable([_tool_dict('Create Task', title={'type': 'string'})]),
            call_tool=call_turn2,
            approve=approve_turn1,
            allow_approve=False,
            context=ctx2,
            reset_listed=True,
        )
        assert bridge.url == stable_url
        assert bridge.is_bound
        assert bridge.listed is False
        assert bridge.tool_names() == ['Create_Task']

        listed2 = (await _mcp_rpc(stable_url, 'tools/list')).json()['result']['tools']
        assert [t['name'] for t in listed2] == ['Create_Task']
        assert bridge.listed is True

        # Turn 1 tool is no longer callable
        stale = (await _mcp_rpc(stable_url, 'tools/call', {
            'name': 'Search_Notes', 'arguments': {'q': 'old'},
        })).json()['result']
        assert stale['isError'] is True
        assert len(turn1_calls) == 1

        # Approve disabled on Turn 2
        no_approve = (await _mcp_rpc(stable_url, 'tools/call', {
            'name': 'approve', 'arguments': {'tool_name': 'Bash', 'input': {'command': 'ls'}},
        })).json()['result']
        assert no_approve['isError'] is True
        assert json.loads(no_approve['content'][0]['text'])['behavior'] == 'deny'
        assert len(turn1_approvals) == 1

        # Turn 2 tool runs in Turn 2 context
        r2 = (await _mcp_rpc(stable_url, 'tools/call', {
            'name': 'Create_Task', 'arguments': {'title': 'ship it'},
        })).json()['result']
        assert r2['isError'] is False
        assert r2['content'][0]['text'] == 't2:Create Task:bob'
        assert turn2_calls == [('Create Task', {'title': 'ship it'}, 'bob')]
    finally:
        await bridge.stop()


async def test_bridge_unbind_cancels_inflight_call_cleanly():
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_tool(_name: str, _args: dict[str, Any]) -> tuple[str, bool]:
        started.set()
        try:
            await asyncio.sleep(30)
            return 'never', True
        except asyncio.CancelledError:
            cancelled.set()
            raise

    bridge = await Bridge(
        tools=lendable([_tool_dict('Slow Tool')]),
        call_tool=slow_tool,
    ).start()
    try:
        req = asyncio.create_task(_mcp_rpc(bridge.url, 'tools/call', {'name': 'Slow_Tool', 'arguments': {}}))
        await asyncio.wait_for(started.wait(), timeout=5.0)
        bridge.unbind()
        await asyncio.wait_for(cancelled.wait(), timeout=5.0)
        resp = await asyncio.wait_for(req, timeout=5.0)
        assert resp.status_code == 200
        result = resp.json()['result']
        assert result['isError'] is True
        assert 'idle' in result['content'][0]['text'].lower()
    finally:
        await bridge.stop()


# --- HarnessPool unit tests ------------------------------------------------------


def test_poolable_keys_and_env_hash():
    assert POOLABLE_HARNESSES == frozenset({'antigravity-cli', 'opencode', 'copilot-cli', 'codex'})
    for key in ('antigravity-cli', 'opencode', 'copilot-cli', 'codex', 'acp:custom-agent', 'ACP:MyAgent'):
        assert is_poolable_key(key)
    for key in ('claude-code', 'openai', '', 'acp'):
        assert not is_poolable_key(key)

    p = HarnessPool(idle_ttl=60)
    assert p.can_pool('antigravity-cli', rpc=True)
    assert p.can_pool('acp:demo', rpc=True)
    assert not p.can_pool('antigravity-cli', rpc=False)
    assert not p.can_pool('claude-code', rpc=True)

    assert env_hash(None) == ''
    assert env_hash({}) == ''
    assert env_hash({'B': '2', 'A': '1'}) == env_hash({'A': '1', 'B': '2'})
    assert env_hash({'A': '1'}) != env_hash({'A': '2'})

    k = PoolKey(key='codex', program='/usr/bin/codex', cwd='/repo', extra_dirs=['/a', '/b'])  # type: ignore[arg-type]
    assert k.extra_dirs == ('/a', '/b')
    assert hash(k) == hash(PoolKey(key='codex', program='/usr/bin/codex', cwd='/repo', extra_dirs=('/a', '/b')))


def test_pool_ttl_env_and_disable(monkeypatch):
    monkeypatch.delenv('COGNITRIX_HARNESS_POOL_TTL', raising=False)
    p = HarnessPool()
    assert p.idle_ttl == 600.0
    assert p.is_enabled()

    monkeypatch.setenv('COGNITRIX_HARNESS_POOL_TTL', '120')
    assert p.idle_ttl == 120.0
    assert p.is_enabled()

    monkeypatch.setenv('COGNITRIX_HARNESS_POOL_TTL', '0')
    assert p.idle_ttl == 0.0
    assert not p.is_enabled()
    assert not p.can_pool('antigravity-cli', rpc=True)

    stopped: list[Any] = []
    disabled_pool = HarnessPool(idle_ttl=0, stop_fn=stopped.append)
    entry = _make_entry(bridge=_FakeBridge())
    disabled_pool.register_active(entry)
    assert disabled_pool.release(entry, reusable=True) is False
    assert stopped == [entry.proc]
    assert entry.bridge.unbind_calls >= 1
    assert disabled_pool.acquire(entry.pool_key) is None


async def test_acquire_prefers_exact_session_and_falls_back_to_mru():
    clock = _FakeClock(100.0)
    stopped: list[Any] = []
    p = HarnessPool(idle_ttl=600, max_per_key=3, max_total=8, stop_fn=stopped.append, clock=clock)
    loop = asyncio.get_running_loop()
    pk = _make_key(mcp_enabled=False)

    e1 = _make_entry(pk, session_id='sess-1', bridge=_FakeBridge(), loop=loop)
    e2 = _make_entry(pk, session_id='sess-2', bridge=_FakeBridge(), loop=loop)
    p.register_active(e1)
    p.register_active(e2)

    clock.advance(5)
    assert p.release(e1, session_id='sess-1') is True
    assert not e1.bridge.is_bound
    clock.advance(5)
    assert p.release(e2, session_id='sess-2') is True
    assert not e2.bridge.is_bound

    # Exact session match wins even though e2 is more recent
    got = p.acquire(pk, session_id='sess-1')
    assert got is e1
    assert got.in_use is True
    assert got.turn_count == 2

    # Release e1 back (now e1 is most recent)
    clock.advance(5)
    assert p.release(e1, session_id='sess-1') is True

    # Unknown session_id falls back to MRU (e1)
    got2 = p.acquire(pk, session_id='sess-unknown')
    assert got2 is e1

    # Different PoolKey never matches e2
    other_key = _make_key(model='different-model')
    assert p.acquire(other_key) is None

    # Clean up
    p.release(e1, reusable=False)
    assert e1.proc in stopped
    assert p.shutdown_all() == 1
    assert e2.proc in stopped


async def test_acquire_enforces_event_loop_and_health():
    clock = _FakeClock(100.0)
    stopped: list[Any] = []
    p = HarnessPool(idle_ttl=600, stop_fn=stopped.append, clock=clock)
    loop = asyncio.get_running_loop()
    pk = _make_key()

    # Entry on a different open loop is skipped
    other_loop = asyncio.new_event_loop()
    try:
        foreign = _make_entry(pk, session_id='s-foreign', loop=other_loop)
        p.register_active(foreign)
        p.release(foreign)
        assert p.acquire(pk, session_id='s-foreign') is None
        assert p.idle_count(pk.program) == 1
    finally:
        other_loop.close()

    # Once other_loop is closed, acquire evicts and closes it
    assert p.acquire(pk) is None
    assert foreign.proc in stopped
    assert p.idle_count(pk.program) == 0

    # Dead proc, closed peer, and stopped real Bridge are rejected & closed
    dead = _make_entry(pk, alive=False, loop=loop)
    p.register_active(dead)
    assert p.release(dead) is False
    assert dead.proc in stopped

    closed_peer = _make_entry(pk, peer_closed=False, loop=loop)
    p.register_active(closed_peer)
    assert p.release(closed_peer) is True
    closed_peer.peer.closed = True
    assert p.acquire(pk) is None
    assert closed_peer.proc in stopped

    real_bridge = await Bridge().start()
    bridged = _make_entry(pk, bridge=real_bridge, loop=loop)
    p.register_active(bridged)
    assert p.release(bridged) is True
    await real_bridge.stop()
    assert p.acquire(pk) is None
    assert bridged.proc in stopped


def test_capacity_eviction_max_per_key_and_max_total():
    clock = _FakeClock(100.0)
    stopped: list[Any] = []
    p = HarnessPool(idle_ttl=600, max_per_key=2, max_total=3, stop_fn=stopped.append, clock=clock)

    k1 = _make_key(cwd='/repo/1')
    k2 = _make_key(cwd='/repo/2')

    e1 = _make_entry(k1, session_id='1')
    e2 = _make_entry(k1, session_id='2')
    e3 = _make_entry(k1, session_id='3')
    for e in (e1, e2, e3):
        p.register_active(e)

    clock.advance(1)
    assert p.release(e1) is True
    clock.advance(1)
    assert p.release(e2) is True
    clock.advance(1)
    # Third release for k1 evicts oldest (e1)
    assert p.release(e3) is True
    assert stopped == [e1.proc]
    assert p.idle_count(k1.program) == 2

    # Now add 2 for k2 -> max_total=3 should evict oldest across keys (e2)
    e4 = _make_entry(k2, session_id='4')
    e5 = _make_entry(k2, session_id='5')
    p.register_active(e4)
    p.register_active(e5)
    clock.advance(1)
    assert p.release(e4) is True  # total idle now 3: e2, e3, e4
    assert len(stopped) == 1
    clock.advance(1)
    assert p.release(e5) is True  # total idle > 3 -> evicts e2
    assert stopped == [e1.proc, e2.proc]
    assert p.idle_count(k1.program) == 3

    # discard removes active or idle entry and stops it
    assert p.discard(e3) is True
    assert e3.proc in stopped
    assert p.discard(e3) is False
    assert p.idle_count(k1.program) == 2
    assert p.shutdown_all() == 2


def test_evict_expired_leaves_active_untouched():
    clock = _FakeClock(500.0)
    stopped: list[Any] = []
    p = HarnessPool(idle_ttl=60.0, stop_fn=stopped.append, clock=clock)
    pk = _make_key()

    idle_old = _make_entry(pk, session_id='old')
    idle_fresh = _make_entry(pk, session_id='fresh')
    active = _make_entry(pk, session_id='active')
    for e in (idle_old, idle_fresh, active):
        p.register_active(e)

    p.release(idle_old)  # t=500
    clock.advance(40)    # t=540
    p.release(idle_fresh)  # t=540
    clock.advance(30)    # t=570 -> idle_old age=70 (>=60), idle_fresh age=30 (<60)

    evicted = p.evict_expired()
    assert evicted == 1
    assert stopped == [idle_old.proc]
    assert p.idle_count(pk.program) == 1
    assert p.active_count(pk.program) == 1

    # Explicit now parameter also works
    assert p.evict_expired(now=700.0) == 1
    assert stopped == [idle_old.proc, idle_fresh.proc]
    assert p.idle_count(pk.program) == 0
    assert p.active_count(pk.program) == 1


async def test_ashutdown_all_stops_real_bridges():
    stopped: list[Any] = []
    p = HarnessPool(idle_ttl=600, stop_fn=stopped.append)
    loop = asyncio.get_running_loop()
    pk = _make_key()

    b_idle = await Bridge().start()
    b_active = await Bridge().start()
    e_idle = _make_entry(pk, bridge=b_idle, loop=loop)
    e_active = _make_entry(pk, bridge=b_active, loop=loop)
    p.register_active(e_idle)
    p.register_active(e_active)
    p.release(e_idle)

    closed = await p.ashutdown_all(include_active=False)
    assert closed == 1
    assert e_idle.proc in stopped
    assert not b_idle.is_running
    assert b_active.is_running
    assert p.active_count(pk.program) == 1

    closed_all = await p.ashutdown_all(include_active=True)
    assert closed_all == 1
    assert not b_active.is_running
    assert p.stats()['active'] == 0 and p.stats()['idle'] == 0


async def test_cross_thread_drain_stops_real_bridge_cleanly():
    stopped: list[Any] = []
    p = HarnessPool(idle_ttl=600, stop_fn=stopped.append)
    loop = asyncio.get_running_loop()
    pk = _make_key()

    bridge = await Bridge().start()
    entry = _make_entry(pk, bridge=bridge, loop=loop)
    p.register_active(entry)
    p.release(entry)

    # Simulate harness_updates calling begin_drain from a worker thread
    lease = await asyncio.to_thread(p.begin_drain, pk.key, pk.program)
    try:
        assert lease.drained_idle == 1
        assert entry.proc in stopped
        assert not bridge.is_running
        assert not bridge.is_bound
    finally:
        lease.end()


# --- Installation Drain Gate tests -----------------------------------------------


def test_drain_gate_closes_idle_blocks_acquire_and_release_and_supports_overlap():
    stopped: list[Any] = []
    p = HarnessPool(idle_ttl=600, stop_fn=stopped.append)
    agy_key = _make_key(key='antigravity-cli', program='/usr/local/bin/agy')
    codex_key = _make_key(key='codex', program='/usr/local/bin/codex')

    agy_idle = _make_entry(agy_key, bridge=_FakeBridge())
    agy_active = _make_entry(agy_key, bridge=_FakeBridge())
    codex_idle = _make_entry(codex_key, bridge=_FakeBridge())

    p.register_active(agy_idle)
    p.register_active(agy_active)
    p.register_active(codex_idle)
    p.release(agy_idle)
    p.release(codex_idle)

    lease1 = p.begin_drain('antigravity-cli', '/usr/local/bin/agy')
    assert lease1.drained_idle == 1
    assert agy_idle.proc in stopped
    assert agy_idle.bridge.stop_calls == 1
    assert codex_idle.proc not in stopped
    assert p.idle_count('/usr/local/bin/agy') == 0
    assert lease1.active_count() == 1
    assert p.is_draining('antigravity-cli', '/usr/local/bin/agy')
    assert not p.is_draining('codex', '/usr/local/bin/codex')

    # Overlapping lease keeps drain active even after lease1 ends
    lease2 = p.begin_drain('antigravity-cli', '/usr/local/bin/agy')
    assert lease2.drained_idle == 0

    # Release of active agy turn during drain closes instead of parking
    assert p.release(agy_active, reusable=True) is False
    assert agy_active.proc in stopped
    assert p.idle_count('/usr/local/bin/agy') == 0

    # Codex still acquires normally while agy is draining
    assert p.acquire(codex_key) is codex_idle

    # Ending lease1 alone does not lift drain while lease2 is open
    lease1.end()
    lease1.end()  # idempotent
    assert p.is_draining('antigravity-cli', '/usr/local/bin/agy')

    # Ending lease2 lifts drain
    lease2.end()
    assert not p.is_draining('antigravity-cli', '/usr/local/bin/agy')

    # After drain ends, agy can pool again
    fresh = _make_entry(agy_key)
    p.register_active(fresh)
    assert p.release(fresh, reusable=True) is True
    assert p.acquire(agy_key) is fresh
    p.shutdown_all(include_active=True)


# --- harness_updates integration tests -------------------------------------------


@pytest.fixture
def _clean_updates_and_pool(monkeypatch):
    hu._latest.clear()
    hu._jobs.clear()
    hu._queue.clear()
    hu._probes.clear()
    for lease in list(hu._job_drains.values()):
        lease.end()
    hu._job_drains.clear()
    harness._live.clear()
    fresh_pool = HarnessPool(idle_ttl=600, stop_fn=lambda proc: proc.kill())
    monkeypatch.setattr(harness_pool, 'pool', fresh_pool)
    monkeypatch.setattr(hu, '_which', lambda name: f'/usr/bin/{name}')
    yield fresh_pool
    fresh_pool.shutdown_all(include_active=True)
    for lease in list(hu._job_drains.values()):
        lease.end()
    hu._job_drains.clear()
    harness._live.clear()


def _wait_job(key: str) -> hu.Job:
    for _ in range(200):
        job = hu.get_job(key)
        if job and job.status not in ('queued', 'running'):
            return job
        time.sleep(0.02)
    raise AssertionError('update job did not finish')


def test_updates_ignore_idle_pooled_processes_and_drain_during_update(monkeypatch, _clean_updates_and_pool):
    pool = _clean_updates_and_pool
    program = '/home/a/.bun/bin/copilot'
    pk = _make_key(key='copilot-cli', program=program)

    idle_proc = _FakeProc(alive=True)
    idle_bridge = _FakeBridge()
    idle_entry = PooledProcess(pool_key=pk, proc=idle_proc, queue=asyncio.Queue(), bridge=idle_bridge)  # type: ignore[arg-type]
    pool.register_active(idle_entry)
    pool.release(idle_entry)

    # Mirror how harness._spawn registers processes in harness._live
    norm_prog = os.path.normcase(os.path.realpath(program))
    harness._live.append((norm_prog, idle_proc))  # type: ignore[arg-type]

    monkeypatch.setattr(harness, 'find_program', lambda key: program if key == 'copilot-cli' else None)
    monkeypatch.setattr(hu, 'installed_version', lambda _p: '0.70.0')
    monkeypatch.setattr(hu, 'latest_version', lambda source, package='', fresh=False: '0.72.0' if source else None)

    # status() reports busy == 0 because the only running process is warm idle
    view = {c['key']: c for c in hu.status()['clis']}
    assert view['copilot-cli']['busy'] == 0

    observed_draining: list[bool] = []
    parked_during_update: list[bool] = []

    def fake_run(_argv, _timeout, _env=None):
        observed_draining.append(pool.is_draining('copilot-cli', program))
        # Attempting to park a process mid-update must be refused by drain gate
        mid = _make_entry(pk)
        pool.register_active(mid)
        parked_during_update.append(pool.release(mid, reusable=True))
        return 0, 'updated'

    versions = iter(['0.70.0', '0.72.0'])
    monkeypatch.setattr(hu, 'installed_version', lambda _p: next(versions))
    monkeypatch.setattr(hu, '_run', fake_run)

    # start_update succeeds without false-positive busy refusal and drains idle proc
    hu.start_update('copilot-cli')
    job = _wait_job('copilot-cli')
    assert job.status == 'updated'
    assert idle_proc.killed is True
    assert idle_bridge.stop_calls == 1
    assert observed_draining == [True]
    assert parked_during_update == [False]

    # Drain gate is released once the worker finishes
    deadline = time.monotonic() + 2.0
    while pool.is_draining('copilot-cli', program) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not pool.is_draining('copilot-cli', program)


def test_updates_still_refuse_when_active_pooled_turn_is_running(monkeypatch, _clean_updates_and_pool):
    pool = _clean_updates_and_pool
    program = '/home/a/.bun/bin/copilot'
    pk = _make_key(key='copilot-cli', program=program)

    active_proc = _FakeProc(alive=True)
    idle_proc = _FakeProc(alive=True)
    active_entry = PooledProcess(pool_key=pk, proc=active_proc, queue=asyncio.Queue())  # type: ignore[arg-type]
    idle_entry = PooledProcess(pool_key=pk, proc=idle_proc, queue=asyncio.Queue())  # type: ignore[arg-type]
    pool.register_active(active_entry)
    pool.register_active(idle_entry)
    pool.release(idle_entry)

    norm_prog = os.path.normcase(os.path.realpath(program))
    harness._live.extend([(norm_prog, active_proc), (norm_prog, idle_proc)])  # type: ignore[arg-type]

    monkeypatch.setattr(harness, 'find_program', lambda key: program if key == 'copilot-cli' else None)
    monkeypatch.setattr(hu, 'installed_version', lambda _p: '0.70.0')
    monkeypatch.setattr(hu, 'latest_version', lambda source, package='', fresh=False: '0.72.0' if source else None)

    view = {c['key']: c for c in hu.status()['clis']}
    assert view['copilot-cli']['busy'] == 1

    with pytest.raises(hu.UpdateRefused) as refused:
        hu.start_update('copilot-cli')
    assert refused.value.busy is True
    assert '1 chat' in refused.value.message
    # Idle process was drained, active process stays alive, and drain lease was released on refusal
    assert idle_proc.killed is True
    assert active_proc.killed is False
    assert not pool.is_draining('copilot-cli', program)


def test_run_job_releases_drain_gate_on_exception(monkeypatch, _clean_updates_and_pool):
    pool = _clean_updates_and_pool
    program = '/home/a/.bun/bin/copilot'
    pk = _make_key(key='copilot-cli', program=program)

    idle_entry = _make_entry(pk)
    pool.register_active(idle_entry)
    pool.release(idle_entry)

    monkeypatch.setattr(harness, 'find_program', lambda _key: program)
    monkeypatch.setattr(hu, 'installed_version', lambda _p: '0.70.0')

    def boom(_argv, _timeout, _env=None):
        assert pool.is_draining('copilot-cli', program)
        raise RuntimeError('installer crashed')

    monkeypatch.setattr(hu, '_run', boom)
    job = hu.Job('copilot-cli')
    hu._run_job(job)
    assert job.status == 'failed'
    assert 'installer crashed' in job.message
    assert idle_entry.proc.killed is True
    assert not pool.is_draining('copilot-cli', program)


async def test_idle_process_auto_evicts_after_ttl_without_further_turns():
    """Codex P2 (PR #388): Parking an idle process must schedule eviction so
    abandoned chats stop their CLI subprocess and MCP bridge at idle_ttl even
    with no subsequent acquire/release/evict_expired calls."""
    stopped_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    stopped: list[Any] = []

    def _stop(proc: Any) -> None:
        proc.kill()
        stopped.append(proc)
        loop.call_soon_threadsafe(stopped_event.set)

    p = HarnessPool(idle_ttl=0.06, stop_fn=_stop)
    pk = _make_key()
    bridge = await Bridge().start()
    active_bridge = await Bridge().start()
    idle_entry = _make_entry(pk, session_id='idle-1', bridge=bridge, loop=loop)
    active_entry = _make_entry(pk, session_id='active-1', bridge=active_bridge, loop=loop)
    try:
        p.register_active(idle_entry)
        p.register_active(active_entry)
        assert p.release(idle_entry, session_id='idle-1') is True

        # No acquire/release/evict_expired calls: wait for scheduled timer to evict.
        await asyncio.wait_for(stopped_event.wait(), timeout=1.5)
        # Allow bridge shutdown future on the event loop to settle.
        deadline = time.monotonic() + 1.5
        while bridge.is_running and time.monotonic() < deadline:
            await asyncio.sleep(0.01)

        assert idle_entry.proc in stopped
        assert idle_entry.proc.poll() is not None
        assert not bridge.is_running
        assert p.idle_count(pk.program) == 0
        # Active process & bridge must remain untouched.
        assert active_entry.proc not in stopped
        assert active_bridge.is_running
        assert p.active_count(pk.program) == 1
        assert p._evict_timer is None
    finally:
        await p.ashutdown_all(include_active=True)


async def test_staggered_idle_eviction_and_cancel_on_acquire():
    """Two idle entries parked at different times evict in order; acquiring the
    only idle entry cancels the scheduled eviction timer."""
    loop = asyncio.get_running_loop()
    evicted_procs: list[Any] = []
    first_evicted = asyncio.Event()
    second_evicted = asyncio.Event()
    tracking = False

    def _stop(proc: Any) -> None:
        proc.kill()
        if not tracking:
            return
        evicted_procs.append(proc)
        if len(evicted_procs) == 1:
            loop.call_soon_threadsafe(first_evicted.set)
        elif len(evicted_procs) == 2:
            loop.call_soon_threadsafe(second_evicted.set)

    p = HarnessPool(idle_ttl=0.25, max_per_key=4, stop_fn=_stop)
    pk = _make_key()
    try:
        # Acquiring the sole idle entry cancels the armed timer cleanly.
        e0 = _make_entry(pk, session_id='reused', loop=loop)
        p.register_active(e0)
        assert p.release(e0, session_id='reused') is True
        assert p._evict_timer is not None
        assert p.acquire(pk, session_id='reused') is e0
        assert p._evict_timer is None
        p.discard(e0)

        # Staggered idle entries: e1 expires before e2, timer reschedules for e2.
        tracking = True
        e1 = _make_entry(pk, session_id='s1', loop=loop)
        e2 = _make_entry(pk, session_id='s2', loop=loop)
        p.register_active(e1)
        p.register_active(e2)
        assert p.release(e1, session_id='s1') is True
        await asyncio.sleep(0.12)
        assert p.release(e2, session_id='s2') is True

        await asyncio.wait_for(first_evicted.wait(), timeout=3.0)
        assert evicted_procs[0] is e1.proc
        await asyncio.wait_for(second_evicted.wait(), timeout=3.0)
        assert evicted_procs[1] is e2.proc
        assert p.idle_count(pk.program) == 0
        assert p._evict_timer is None
    finally:
        await p.ashutdown_all(include_active=True)


# --- Audit regression tests (H1, H3, H6, M7, M8, M9, L1, L2) ---------------------


async def test_h1_bridge_does_not_leak_turn1_context_or_cross_mutate_concurrent_calls():
    turn_var = contextvars.ContextVar('h1_turn_var', default='default-empty')
    both_entered = asyncio.Event()
    entered_count = 0

    async def mutating_tool(_name: str, args: dict[str, Any]) -> tuple[str, bool]:
        nonlocal entered_count
        before = turn_var.get()
        if args.get('mutate'):
            turn_var.set(str(args['mutate']))
        entered_count += 1
        if entered_count >= 2:
            both_entered.set()
        if args.get('sync'):
            await asyncio.wait_for(both_entered.wait(), timeout=5.0)
        after = turn_var.get()
        return f'{before}->{after}', True

    # Start Bridge while Turn 1's ContextVar is active on the calling task.
    tok = turn_var.set('turn1-secret')
    try:
        ctx1 = contextvars.copy_context()
        bridge = await Bridge(
            tools=lendable([_tool_dict('Probe', mutate={'type': 'string'}, sync={'type': 'boolean'})]),
            call_tool=mutating_tool,
            context=ctx1,
        ).start()
    finally:
        turn_var.reset(tok)

    try:
        # Concurrent calls in Turn 1 must each get an isolated copy of ctx1.
        r_a, r_b = await asyncio.gather(
            _mcp_rpc(bridge.url, 'tools/call', {'name': 'Probe', 'arguments': {'mutate': 'call-A', 'sync': True}}),
            _mcp_rpc(bridge.url, 'tools/call', {'name': 'Probe', 'arguments': {'mutate': 'call-B', 'sync': True}}),
        )
        assert r_a.json()['result']['content'][0]['text'] == 'turn1-secret->call-A'
        assert r_b.json()['result']['content'][0]['text'] == 'turn1-secret->call-B'
        # Original ctx1 must remain untouched.
        assert ctx1.get(turn_var) == 'turn1-secret'

        # Rebind with context=None must run in a clean empty Context, NOT Turn 1's context.
        bridge.rebind(
            tools=lendable([_tool_dict('Probe', mutate={'type': 'string'}, sync={'type': 'boolean'})]),
            call_tool=mutating_tool,
            context=None,
        )
        r_none = await _mcp_rpc(bridge.url, 'tools/call', {'name': 'Probe', 'arguments': {}})
        assert r_none.json()['result']['content'][0]['text'] == 'default-empty->default-empty'
    finally:
        await bridge.stop()


async def test_h3_bridge_rotate_token_and_pool_key_mcp_isolation():
    async def echo(_name: str, args: dict[str, Any]) -> tuple[str, bool]:
        return str(args.get('v', '')), True

    bridge = await Bridge(
        tools=lendable([_tool_dict('Echo', v={'type': 'string'})]),
        call_tool=echo,
    ).start()
    try:
        old_url = bridge.url
        old_token = bridge.token
        res1 = await _mcp_rpc(old_url, 'tools/call', {'name': 'Echo', 'arguments': {'v': 'ok1'}})
        assert res1.status_code == 200
        assert res1.json()['result']['content'][0]['text'] == 'ok1'

        # Rotating token invalidates old URL (404) and serves on new URL.
        bridge.rebind(
            tools=lendable([_tool_dict('Echo', v={'type': 'string'})]),
            call_tool=echo,
            rotate_token=True,
        )
        assert bridge.token != old_token
        assert bridge.url != old_url
        stale_res = await _mcp_rpc(old_url, 'tools/call', {'name': 'Echo', 'arguments': {'v': 'leak'}})
        assert stale_res.status_code == 404
        fresh_res = await _mcp_rpc(bridge.url, 'tools/call', {'name': 'Echo', 'arguments': {'v': 'ok2'}})
        assert fresh_res.status_code == 200
        assert fresh_res.json()['result']['content'][0]['text'] == 'ok2'
    finally:
        await bridge.stop()

    # PoolKey distinguishes caller_id and tools_hash.
    k_a = _make_key(caller_id='chat-a', tools_hash='h1')
    k_b = _make_key(caller_id='chat-b', tools_hash='h1')
    k_t2 = _make_key(caller_id='chat-a', tools_hash='h2')
    assert k_a != k_b
    assert k_a != k_t2

    # When mcp_enabled=True, acquire() must NOT fall back to cross-session MRU.
    clock = _FakeClock(100.0)
    p = HarnessPool(idle_ttl=600, max_per_key=4, max_total=8, stop_fn=lambda proc: proc.kill(), clock=clock)
    loop = asyncio.get_running_loop()
    try:
        e_sess = _make_entry(k_a, session_id='sess-1', bridge=_FakeBridge(), loop=loop)
        p.register_active(e_sess)
        assert p.release(e_sess, session_id='sess-1') is True

        # Different caller_id or tools_hash never matches.
        assert p.acquire(k_b, session_id='sess-1') is None
        assert p.acquire(k_t2, session_id='sess-1') is None

        # Same PoolKey with mcp_enabled=True refuses mismatched or empty session_id.
        assert p.acquire(k_a, session_id='sess-other') is None
        assert p.acquire(k_a, session_id='') is None

        # Exact session_id match succeeds.
        assert p.acquire(k_a, session_id='sess-1') is e_sess
        assert p.release(e_sess, session_id='sess-1') is True

        # An idle entry with empty session_id IS eligible even with mcp_enabled=True.
        e_empty = _make_entry(k_a, session_id='', bridge=_FakeBridge(), loop=loop)
        p.register_active(e_empty)
        assert p.release(e_empty, session_id='') is True
        assert p.acquire(k_a, session_id='sess-new') is e_empty
    finally:
        await p.ashutdown_all(include_active=True)


async def test_h6_dying_pooled_proc_does_not_trigger_false_busy_update_refusal(monkeypatch, _clean_updates_and_pool):
    """When stop_fn signals a process asynchronously (poll() stays None briefly,
    e.g. start_update called on an event loop), pool.closing_count() prevents
    false UpdateRefused(busy=True) / 409."""
    program = '/home/a/.bun/bin/copilot'
    pk = _make_key(key='copilot-cli', program=program)

    class _SlowExitProc(_FakeProc):
        def __init__(self) -> None:
            super().__init__(alive=True)
            self.signaled = False

        def finish_exit(self) -> None:
            self.returncode = -15
            self.exited.set()

    def _signal_only(proc: Any) -> None:
        if isinstance(proc, _SlowExitProc):
            proc.signaled = True
        else:
            proc.kill()

    slow_pool = HarnessPool(idle_ttl=600, stop_fn=_signal_only)
    monkeypatch.setattr(harness_pool, 'pool', slow_pool)

    dying_proc = _SlowExitProc()
    idle_entry = PooledProcess(pool_key=pk, proc=dying_proc, queue=asyncio.Queue(), bridge=_FakeBridge())  # type: ignore[arg-type]
    slow_pool.register_active(idle_entry)
    slow_pool.release(idle_entry)

    norm_prog = os.path.normcase(os.path.realpath(program))
    harness._live.append((norm_prog, dying_proc))  # type: ignore[arg-type]

    monkeypatch.setattr(harness, 'find_program', lambda key: program if key == 'copilot-cli' else None)
    monkeypatch.setattr(hu, 'latest_version', lambda source, package='', fresh=False: '0.72.0' if source else None)
    versions = iter(['0.70.0', '0.72.0'])
    monkeypatch.setattr(hu, 'installed_version', lambda _p: next(versions, '0.72.0'))
    monkeypatch.setattr(hu, '_run', lambda _argv, _timeout, _env=None: (0, 'updated'))

    # Running start_update directly inside this async test mirrors calling it
    # on a running event loop where _wait_stopped is skipped.
    job = hu.start_update('copilot-cli')
    assert dying_proc.signaled is True
    assert dying_proc.poll() is None
    assert slow_pool.closing_count(program) == 1
    assert hu._active_busy_count(program) == 0

    finished = await asyncio.to_thread(_wait_job, 'copilot-cli')
    assert finished is job
    assert finished.status == 'updated'

    # Once the process actually exits, closing_count prunes it to 0.
    dying_proc.finish_exit()
    assert slow_pool.closing_count(program) == 0
    assert slow_pool.closing_count() == 0


def test_m7_schedule_eviction_handles_timer_start_runtime_error(monkeypatch):
    p = HarnessPool(idle_ttl=60.0, stop_fn=lambda proc: proc.kill())
    pk = _make_key()
    entry = _make_entry(pk, session_id='s1')
    p.register_active(entry)

    def _boom(self) -> None:
        raise RuntimeError('cannot create new thread at interpreter shutdown')

    monkeypatch.setattr(threading.Timer, 'start', _boom)
    assert p.release(entry, session_id='s1') is True
    assert p._evict_timer is None
    assert p._evict_deadline is None
    p.shutdown_all(include_active=True)


def test_m8_start_update_rolls_back_state_and_drain_lease_on_thread_start_error(monkeypatch, _clean_updates_and_pool):
    pool = _clean_updates_and_pool
    program = '/home/a/.bun/bin/copilot'
    monkeypatch.setattr(harness, 'find_program', lambda key: program if key == 'copilot-cli' else None)

    orig_start = threading.Thread.start

    def _fail_update_worker(self) -> None:
        if self.name == 'cli-updates':
            raise RuntimeError('thread exhaustion')
        orig_start(self)

    monkeypatch.setattr(threading.Thread, 'start', _fail_update_worker)
    with pytest.raises(RuntimeError, match='thread exhaustion'):
        hu.start_update('copilot-cli')

    assert hu._worker is None
    assert 'copilot-cli' not in hu._jobs
    assert 'copilot-cli' not in hu._job_drains
    assert 'copilot-cli' not in hu._queue
    assert not pool.is_draining('copilot-cli', program)


async def test_m9_stop_bridge_closed_loop_does_not_fallback_to_running_loop():
    p = HarnessPool(idle_ttl=600, stop_fn=lambda proc: proc.kill())
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()

    class _LoopBoundBridge:
        def __init__(self) -> None:
            self._stopped = False
            self._server = SimpleNamespace(should_exit=False)
            self._task = None
            self.stop_awaited = False

        async def stop(self) -> None:
            self.stop_awaited = True

    bridge = _LoopBoundBridge()
    # Calling _stop_bridge while another loop is running must NOT schedule
    # bridge.stop() on the unrelated running_loop when entry.loop is closed.
    p._stop_bridge(bridge, closed_loop)
    await asyncio.sleep(0)
    assert bridge.stop_awaited is False
    assert bridge._stopped is True
    assert bridge._server.should_exit is True


async def test_l1_bridge_early_stop_does_not_stall_and_socket_closes_on_init_error(monkeypatch):
    import mcp.server.streamable_http_manager as shm

    # 1. Early stop() before _serve() assigns _server completes promptly (no 5s wait).
    bridge = Bridge()
    entered_run = asyncio.Event()
    release_run = asyncio.Event()

    class _SlowManager:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def run(self):
            class _CM:
                async def __aenter__(self_cm):
                    entered_run.set()
                    await release_run.wait()
                    return self_cm

                async def __aexit__(self_cm, *exc):
                    return False

            return _CM()

    monkeypatch.setattr(shm, 'StreamableHTTPSessionManager', _SlowManager)
    start_task = asyncio.create_task(bridge.start())
    await asyncio.wait_for(entered_run.wait(), timeout=2.0)

    t0 = time.monotonic()
    await asyncio.wait_for(bridge.stop(), timeout=1.5)
    elapsed = time.monotonic() - t0
    assert elapsed < 1.5
    with pytest.raises((RuntimeError, asyncio.CancelledError)):
        await asyncio.wait_for(start_task, timeout=1.5)

    # 2. If StreamableHTTPSessionManager raises, the bound socket is closed cleanly.
    created_sockets: list[Any] = []
    import socket as _socket

    orig_socket = _socket.socket

    class _TrackingSocket(orig_socket):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.was_closed = False
            created_sockets.append(self)

        def close(self) -> None:
            self.was_closed = True
            super().close()

    def _fail_mgr(*args, **kwargs):
        raise RuntimeError('manager init boom')

    monkeypatch.setattr(shm, 'StreamableHTTPSessionManager', _fail_mgr)
    monkeypatch.setattr('cognitrix.providers.harness_bridge.socket.socket', _TrackingSocket)
    with pytest.raises(RuntimeError, match='manager init boom'):
        await Bridge().start()
    assert created_sockets and created_sockets[-1].was_closed is True


async def test_l2_peer_write_error_outbox_wakeup_and_release_session_id():
    import queue as _queue

    p = HarnessPool(idle_ttl=600, stop_fn=lambda proc: proc.kill())
    loop = asyncio.get_running_loop()
    pk = _make_key(mcp_enabled=False)

    # Peer with _write_error is treated as unhealthy.
    e_err = _make_entry(pk, session_id='s-err', loop=loop)
    e_err.peer._write_error = 'Broken pipe'
    p.register_active(e_err)
    assert p.release(e_err, reusable=True) is False
    assert e_err.proc.killed is True

    # _close_entry puts None on peer._outbox when peer has no close(), and calls peer.close() when present.
    outbox: _queue.SimpleQueue = _queue.SimpleQueue()
    e_outbox = _make_entry(pk, loop=loop)
    e_outbox.peer = SimpleNamespace(closed=False, _outbox=outbox)
    p.register_active(e_outbox)
    p.discard(e_outbox)
    assert outbox.get_nowait() is None

    closed_flag = []
    e_close = _make_entry(pk, loop=loop)
    e_close.peer = SimpleNamespace(closed=False, close=lambda: closed_flag.append(True))
    p.register_active(e_close)
    p.discard(e_close)
    assert closed_flag == [True]

    # release(session_id='') clears prior session_id, while release(session_id=None) preserves it.
    e_sess = _make_entry(pk, session_id='old-sess', loop=loop)
    p.register_active(e_sess)
    assert p.release(e_sess) is True
    assert e_sess.session_id == 'old-sess'
    assert p.acquire(pk, session_id='old-sess') is e_sess
    assert p.release(e_sess, session_id='') is True
    assert e_sess.session_id == ''
    await p.ashutdown_all(include_active=True)


async def test_has_idle_matches_acquire_mcp_session_id_and_has_active():
    """L3 + M2: has_idle() enforces acquire()'s mcp_enabled/session_id contract,
    and has_active() accurately detects live in-use processes for a PoolKey."""
    p = HarnessPool(idle_ttl=600, max_per_key=4, max_total=8, stop_fn=lambda proc: proc.kill())
    loop = asyncio.get_running_loop()
    pk_mcp = _make_key(mcp_enabled=True, caller_id='qa:u:u1|a:a1', tools_hash='th1')
    pk_nomcp = _make_key(mcp_enabled=False, caller_id='qa:u:u1|a:a1')

    try:
        # 1. Active entry: has_active=True, has_idle=False.
        e1 = _make_entry(pk_mcp, session_id='sess-1', bridge=_FakeBridge(), loop=loop)
        p.register_active(e1)
        assert p.has_active(pk_mcp, loop=loop) is True
        assert p.has_active(pk_nomcp, loop=loop) is False
        assert p.has_idle(pk_mcp, session_id='', loop=loop) is False
        assert p.has_idle(pk_mcp, session_id='sess-1', loop=loop) is False

        # 2. Released with non-empty session_id on mcp_enabled=True:
        #    has_idle(session_id='') MUST be False (matching acquire(session_id='') -> None),
        #    while has_idle(session_id='sess-1') is True!
        assert p.release(e1, session_id='sess-1', reusable=True) is True
        assert p.has_active(pk_mcp, loop=loop) is False
        assert p.has_idle(pk_mcp, session_id='', loop=loop) is False
        assert p.acquire(pk_mcp, session_id='', loop=loop) is None
        assert p.has_idle(pk_mcp, session_id='sess-other', loop=loop) is False
        assert p.has_idle(pk_mcp, session_id='sess-1', loop=loop) is True
        assert p.acquire(pk_mcp, session_id='sess-1', loop=loop) is e1

        # 3. Released with empty session_id on mcp_enabled=True: eligible for session_id=''.
        assert p.release(e1, session_id='', reusable=True) is True
        assert p.has_idle(pk_mcp, session_id='', loop=loop) is True
        assert p.has_idle(pk_mcp, session_id='any-sess', loop=loop) is True

        # 4. mcp_enabled=False allows cross-session fallback just like acquire().
        e2 = _make_entry(pk_nomcp, session_id='s-nomcp', loop=loop)
        p.register_active(e2)
        assert p.release(e2, session_id='s-nomcp', reusable=True) is True
        assert p.has_idle(pk_nomcp, session_id='', loop=loop) is True
        assert p.acquire(pk_nomcp, session_id='', loop=loop) is e2
    finally:
        await p.ashutdown_all(include_active=True)


async def test_close_entry_from_worker_thread_closes_real_peer_on_event_loop():
    """Off-loop HarnessPool.release(..., reusable=False) closes real Peer safely on its event loop."""
    from cognitrix.providers import harness_rpc

    loop = asyncio.get_running_loop()
    loop_thread_id = threading.get_ident()
    on_close_threads: list[int] = []

    p = HarnessPool(idle_ttl=600, max_per_key=2, max_total=4, stop_fn=lambda proc: proc.kill())
    pk = _make_key(mcp_enabled=False)
    proc = _FakeProc(alive=True)
    queue: asyncio.Queue[Any] = asyncio.Queue()
    peer = harness_rpc.Peer(
        proc,  # type: ignore[arg-type]
        queue,
        jsonrpc=True,
        on_close=lambda: on_close_threads.append(threading.get_ident()),
    )
    waiter = loop.create_future()
    peer._waiting[1] = waiter

    async def _reader() -> None:
        await asyncio.sleep(30.0)

    peer_task = loop.create_task(_reader())
    await asyncio.sleep(0)

    entry = PooledProcess(
        pool_key=pk,
        proc=proc,  # type: ignore[arg-type]
        queue=queue,
        peer=peer,
        loop=loop,
        peer_task=peer_task,
        in_use=True,
    )
    p.register_active(entry)

    parked = await asyncio.to_thread(p.release, entry, session_id='', reusable=False)
    assert parked is False
    # Yield so loop.call_soon_threadsafe callbacks execute on the event loop thread.
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert peer.closed is True
    assert proc.killed is True
    assert waiter.done()
    with pytest.raises(harness_rpc.Closed):
        waiter.result()
    with pytest.raises(asyncio.CancelledError):
        await peer_task
    assert on_close_threads == [loop_thread_id]

