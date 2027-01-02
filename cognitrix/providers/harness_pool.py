"""Warm subprocess pool and installation drain gate for coding agent CLIs.

Modeled on T3 Code's warm session pool and ProviderInstallationGate:

* Persistent protocol-mode CLI processes (ACP CLIs such as Antigravity ``agy acp``,
  OpenCode, GitHub Copilot CLI, custom ``acp:*`` adapters, and Codex app-server)
  can stay warm between turns instead of paying full cold-start cost on every
  message.
* Between turns, a warm process's loopback MCP ``Bridge`` is unbound so idle
  processes fail closed and never leak tools, approvers, or turn context across
  turns or chats.
* Before updating a CLI binary (``harness_updates.py``), the Installation Drain
  Gate (``pool.begin_drain(key, program)``) immediately tears down all idle
  pooled processes for that CLI and blocks new acquisitions/parks until the
  update finishes, while reporting only *active* turns as busy.
"""
from __future__ import annotations

import asyncio
import atexit
import contextlib
import hashlib
import inspect
import json
import logging
import os
import subprocess
import threading
import time
import weakref
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from cognitrix.providers.harness_bridge import Bridge

logger = logging.getLogger('cognitrix.log')

POOLABLE_HARNESSES: frozenset[str] = frozenset({
    'antigravity-cli',
    'opencode',
    'copilot-cli',
    'codex',
})
DEFAULT_IDLE_TTL: float = 600.0
DEFAULT_MAX_PER_KEY: int = 2
DEFAULT_MAX_TOTAL: int = 8
TTL_ENV_VAR: str = 'COGNITRIX_HARNESS_POOL_TTL'


def is_poolable_key(key: str) -> bool:
    """Whether ``key`` identifies a CLI that supports warm protocol pooling."""
    norm = str(key or '').strip().lower()
    return norm in POOLABLE_HARNESSES or norm.startswith('acp:')


def norm_program(program: str | None) -> str:
    """Normalize a CLI binary path the same way ``harness.running_count`` does."""
    if not program:
        return ''
    return os.path.normcase(os.path.realpath(str(program)))


def env_hash(env: Mapping[str, str] | None) -> str:
    """Stable hash of extra environment variables for ``PoolKey.env_hash``."""
    if not env:
        return ''
    items = sorted((str(k), str(v)) for k, v in env.items())
    payload = json.dumps(items, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()


def argv_hash(argv: Sequence[str] | None) -> str:
    """Stable hash of startup arguments for ``PoolKey.argv_hash``."""
    if not argv:
        return ''
    items = [str(arg) for arg in argv]
    payload = json.dumps(items, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()


def _current_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _default_stop(proc: Any) -> None:
    """Terminate a pooled subprocess tree safely."""
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:  # noqa: BLE001
        return
    try:
        from cognitrix.providers import harness

        harness._stop(proc)
        return
    except Exception:  # noqa: BLE001
        pass
    try:
        from cognitrix.common.shell import kill_tree

        kill_tree(proc)
        return
    except Exception:  # noqa: BLE001
        pass
    with contextlib.suppress(Exception):
        proc.kill()


def _wait_stopped(proc: Any, timeout: float = 2.0) -> None:
    """Wait briefly off-loop for a terminated subprocess to exit."""
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:  # noqa: BLE001
        return
    exited = getattr(proc, 'exited', None)
    if isinstance(exited, threading.Event):
        exited.wait(timeout)
        return
    wait = getattr(proc, 'wait', None)
    if callable(wait):
        try:
            wait(timeout=timeout)
        except TypeError:
            with contextlib.suppress(Exception):
                wait(timeout)
        except Exception:  # noqa: BLE001
            pass


def _bridge_healthy(bridge: Any) -> bool:
    if bridge is None:
        return True
    if getattr(bridge, '_stopped', False):
        return False
    task = getattr(bridge, '_task', None)
    if task is not None and task.done():
        return False
    return True


def _is_healthy(entry: PooledProcess) -> bool:
    proc = entry.proc
    if proc is None:
        return False
    try:
        if proc.poll() is not None:
            return False
    except Exception:  # noqa: BLE001
        return False
    if getattr(proc, 'detached', False):
        return False
    if entry.peer is not None and (
        getattr(entry.peer, 'closed', False) or bool(getattr(entry.peer, '_write_error', ''))
    ):
        return False
    if entry.peer_task is not None and entry.peer_task.done():
        return False
    if not _bridge_healthy(entry.bridge):
        return False
    return True


def _cancel_task_threadsafe(task: asyncio.Task | None) -> None:
    if task is None or task.done():
        return
    try:
        task_loop = task.get_loop()
    except RuntimeError:
        return
    if task_loop.is_closed():
        return
    running = _current_loop()
    if running is task_loop:
        task.cancel()
    else:
        with contextlib.suppress(RuntimeError):
            task_loop.call_soon_threadsafe(task.cancel)


async def _safe_stop_bridge(bridge: Any) -> None:
    with contextlib.suppress(Exception):
        result = bridge.stop()
        if inspect.isawaitable(result):
            await result


def _force_stop_bridge(bridge: Any) -> None:
    """Best-effort synchronous shutdown when a bridge cannot be awaited on its loop."""
    with contextlib.suppress(Exception):
        bridge._stopped = True
    server = getattr(bridge, '_server', None)
    if server is not None:
        with contextlib.suppress(Exception):
            server.should_exit = True
    _cancel_task_threadsafe(getattr(bridge, '_task', None))


@dataclass(frozen=True)
class PoolKey:
    """Identity key for compatible warm harness processes."""
    key: str
    program: str
    cwd: str
    extra_dirs: tuple[str, ...] = ()
    model: str = ''
    effort: str = ''
    env_hash: str = ''
    argv_hash: str = ''
    mode: str = ''
    mcp_enabled: bool = False
    caller_id: str = ''
    tools_hash: str = ''

    def __post_init__(self) -> None:
        if not isinstance(self.extra_dirs, tuple):
            object.__setattr__(self, 'extra_dirs', tuple(self.extra_dirs))


@dataclass
class PooledProcess:
    """One live (active or warm idle) protocol-mode harness process."""
    pool_key: PoolKey
    proc: subprocess.Popen
    queue: asyncio.Queue
    peer: Any = None
    bridge: Bridge | None = None
    session_id: str = ''
    protocol_version: int = 0
    created_at: float = field(default_factory=time.monotonic)
    last_used_at: float = field(default_factory=time.monotonic)
    turn_count: int = 0
    in_use: bool = True
    loop: asyncio.AbstractEventLoop | None = None
    peer_task: asyncio.Task | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class DrainLease:
    """Active installation drain gate lease for one ``(key, program)``."""

    def __init__(self, pool_ref: HarnessPool, key: str, program: str, norm_prog: str) -> None:
        self._pool = pool_ref
        self.key = str(key or '').strip().lower()
        self.program = str(program or '')
        self._norm_program = norm_prog
        self.drained_idle: int = 0
        self._closed: bool = False

    @property
    def is_open(self) -> bool:
        return not self._closed

    def matches(self, key: str = '', norm_prog: str = '') -> bool:
        if self.key and key and self.key == str(key).strip().lower():
            return True
        if self._norm_program and norm_prog and self._norm_program == norm_prog:
            return True
        return False

    def active_count(self) -> int:
        return self._pool.active_count(self.program, key=self.key)

    def end(self) -> None:
        self._pool.end_drain(self)

    def close(self) -> None:
        self.end()

    def __enter__(self) -> DrainLease:
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.end()


class HarnessPool:
    """Thread-safe warm process pool with installation drain gating."""

    def __init__(
        self,
        *,
        idle_ttl: float | None = None,
        max_per_key: int = DEFAULT_MAX_PER_KEY,
        max_total: int = DEFAULT_MAX_TOTAL,
        stop_fn: Callable[[Any], None] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._idle_ttl_override: float | None = None if idle_ttl is None else max(0.0, float(idle_ttl))
        self.max_per_key: int = max(0, int(max_per_key))
        self.max_total: int = max(0, int(max_total))
        self._stop_fn: Callable[[Any], None] = stop_fn or _default_stop
        self._clock: Callable[[], float] = clock or time.monotonic
        self._lock = threading.RLock()
        self._entries: dict[int, PooledProcess] = {}
        self._drain_leases: dict[int, DrainLease] = {}
        self._cleanup_tasks: set[asyncio.Task] = set()
        self._closing_procs: list[tuple[str, Any]] = []
        self._evict_timer: threading.Timer | None = None
        self._evict_deadline: float | None = None

    def __del__(self) -> None:
        timer = getattr(self, '_evict_timer', None)
        if timer is not None:
            with contextlib.suppress(Exception):
                timer.cancel()

    def _cancel_evict_timer_locked(self) -> None:
        timer = self._evict_timer
        self._evict_timer = None
        self._evict_deadline = None
        if timer is not None:
            timer.cancel()

    def _schedule_eviction_locked(self) -> None:
        """Arm a single daemon timer for the earliest idle TTL expiration.

        Must be called while holding ``self._lock``. Cancels any existing timer
        when no idle entries remain.
        """
        idle_entries = [e for e in self._entries.values() if not e.in_use]
        if not idle_entries:
            self._cancel_evict_timer_locked()
            return

        ttl = self.idle_ttl
        earliest_deadline = min(e.last_used_at for e in idle_entries) + ttl

        if (
            self._evict_timer is not None
            and self._evict_deadline is not None
            and abs(self._evict_deadline - earliest_deadline) <= 1e-3
            and self._evict_timer.is_alive()
        ):
            return

        self._cancel_evict_timer_locked()
        delay = max(0.005, earliest_deadline - self._clock())
        pool_ref = weakref.ref(self)

        def _fire() -> None:
            instance = pool_ref()
            if instance is not None:
                instance._on_evict_timer()

        timer = threading.Timer(delay, _fire)
        timer.daemon = True
        timer.name = 'harness-pool-evict'
        try:
            timer.start()
        except RuntimeError:
            logger.debug('Could not start harness pool eviction timer', exc_info=True)
            self._evict_timer = None
            self._evict_deadline = None
            return
        self._evict_timer = timer
        self._evict_deadline = earliest_deadline

    def _on_evict_timer(self) -> None:
        cur = threading.current_thread()
        with self._lock:
            if self._evict_timer is cur:
                self._evict_timer = None
                self._evict_deadline = None
        try:
            self.evict_expired()
        except Exception:  # noqa: BLE001
            logger.debug('Harness pool idle eviction failed', exc_info=True)

    @property
    def idle_ttl(self) -> float:
        if self._idle_ttl_override is not None:
            return self._idle_ttl_override
        raw = os.environ.get(TTL_ENV_VAR)
        if raw is None or not str(raw).strip():
            return DEFAULT_IDLE_TTL
        try:
            return max(0.0, float(str(raw).strip()))
        except ValueError:
            return DEFAULT_IDLE_TTL

    @idle_ttl.setter
    def idle_ttl(self, value: float | None) -> None:
        with self._lock:
            self._idle_ttl_override = None if value is None else max(0.0, float(value))
            self._schedule_eviction_locked()

    def is_enabled(self) -> bool:
        return self.idle_ttl > 0 and self.max_per_key > 0 and self.max_total > 0

    def can_pool(self, key: str, *, rpc: bool) -> bool:
        return self.is_enabled() and bool(rpc) and is_poolable_key(key)

    def is_draining(self, key: str = '', program: str = '') -> bool:
        norm_prog = norm_program(program)
        with self._lock:
            return any(lease.matches(key, norm_prog) for lease in self._drain_leases.values())

    def _entry_matches_target(self, entry: PooledProcess, *, program: str = '', key: str = '') -> bool:
        norm_prog = norm_program(program)
        norm_key = str(key or '').strip().lower()
        if not norm_prog and not norm_key:
            return True
        if norm_prog and norm_program(entry.pool_key.program) == norm_prog:
            return True
        if norm_key and str(entry.pool_key.key or '').strip().lower() == norm_key:
            return True
        return False

    def _discard_cleanup_task(self, task: asyncio.Task) -> None:
        with self._lock:
            self._cleanup_tasks.discard(task)

    def _track_closing_locked(self, entry: PooledProcess) -> None:
        proc = entry.proc
        if proc is None:
            return
        try:
            if proc.poll() is not None:
                return
        except Exception:  # noqa: BLE001
            return
        norm_prog = norm_program(entry.pool_key.program)
        if any(existing is proc for _, existing in self._closing_procs):
            return
        self._closing_procs.append((norm_prog, proc))

    def _prune_closing_locked(self) -> None:
        alive: list[tuple[str, Any]] = []
        for norm_prog, proc in self._closing_procs:
            try:
                if proc.poll() is None:
                    alive.append((norm_prog, proc))
            except Exception:  # noqa: BLE001
                continue
        self._closing_procs = alive

    def closing_count(self, program: str | None = None) -> int:
        """Number of drained/evicted pooled processes still exiting."""
        norm_prog = norm_program(program) if program else ''
        with self._lock:
            self._prune_closing_locked()
            if not norm_prog:
                return len(self._closing_procs)
            return sum(1 for prog, _ in self._closing_procs if prog == norm_prog)

    def _stop_bridge(self, bridge: Any, loop: asyncio.AbstractEventLoop | None) -> None:
        if bridge is None or not hasattr(bridge, 'stop'):
            return
        running_loop = _current_loop()
        if loop is None:
            target_loop = running_loop if (running_loop is not None and not running_loop.is_closed()) else None
        elif loop.is_closed():
            target_loop = None
        else:
            target_loop = loop

        if target_loop is not None and target_loop.is_running():
            if running_loop is target_loop:
                task = target_loop.create_task(_safe_stop_bridge(bridge))
                with self._lock:
                    self._cleanup_tasks.add(task)
                task.add_done_callback(self._discard_cleanup_task)
                return
            coro = _safe_stop_bridge(bridge)
            try:
                fut = asyncio.run_coroutine_threadsafe(coro, target_loop)
            except Exception:  # noqa: BLE001
                coro.close()
                logger.debug('Failed scheduling bridge stop across threads', exc_info=True)
                _force_stop_bridge(bridge)
                return
            if running_loop is not None:
                # Never block a running event loop waiting on another thread's loop.
                return
            try:
                fut.result(timeout=2.0)
                return
            except Exception:  # noqa: BLE001
                if not fut.done():
                    fut.cancel()
                logger.debug('Timed out or failed stopping bridge across threads', exc_info=True)
                _force_stop_bridge(bridge)
                return

        # No running event loop owns this bridge: call sync mocks directly, run
        # unbound async mocks in a temporary loop, or signal uvicorn to exit.
        stop_attr = bridge.stop
        if inspect.iscoroutinefunction(stop_attr):
            if (
                running_loop is None
                and getattr(bridge, '_server', None) is None
                and getattr(bridge, '_task', None) is None
            ):
                with contextlib.suppress(Exception):
                    asyncio.run(_safe_stop_bridge(bridge))
                return
            _force_stop_bridge(bridge)
            return
        with contextlib.suppress(Exception):
            result = stop_attr()
            if inspect.isawaitable(result):
                if (
                    running_loop is None
                    and getattr(bridge, '_server', None) is None
                    and getattr(bridge, '_task', None) is None
                ):
                    asyncio.run(result)
                else:
                    result.close()
                    _force_stop_bridge(bridge)

    def _close_entry(self, entry: PooledProcess, *, wait_exit: bool = False) -> None:
        bridge = entry.bridge
        if bridge is not None and hasattr(bridge, 'unbind'):
            with contextlib.suppress(Exception):
                bridge.unbind()

        _cancel_task_threadsafe(entry.peer_task)

        peer = entry.peer
        if peer is not None:
            close_fn = getattr(peer, 'close', None)
            if callable(close_fn):
                target_loop = entry.loop
                running_loop = _current_loop()
                if (
                    target_loop is not None
                    and running_loop is not target_loop
                    and not target_loop.is_closed()
                    and target_loop.is_running()
                ):
                    with contextlib.suppress(Exception):
                        peer.closed = True
                    outbox = getattr(peer, '_outbox', None)
                    if outbox is not None and hasattr(outbox, 'put'):
                        with contextlib.suppress(Exception):
                            outbox.put(None)

                    def _safe_close_peer(fn: Callable[[], Any] = close_fn) -> None:
                        with contextlib.suppress(Exception):
                            fn()

                    try:
                        target_loop.call_soon_threadsafe(_safe_close_peer)
                    except RuntimeError:
                        with contextlib.suppress(Exception):
                            close_fn()
                else:
                    with contextlib.suppress(Exception):
                        close_fn()
            else:
                outbox = getattr(peer, '_outbox', None)
                if outbox is not None and hasattr(outbox, 'put'):
                    with contextlib.suppress(Exception):
                        outbox.put(None)

        proc = entry.proc
        if proc is not None:
            with self._lock:
                self._track_closing_locked(entry)
            with contextlib.suppress(Exception):
                proc.detached = True
            try:
                self._stop_fn(proc)
            except Exception:  # noqa: BLE001
                logger.debug('Pool stop_fn failed for %s', entry.pool_key.key, exc_info=True)
            if wait_exit and _current_loop() is None:
                _wait_stopped(proc)
            with self._lock:
                self._prune_closing_locked()

        if bridge is not None:
            self._stop_bridge(bridge, entry.loop)

    def acquire(
        self,
        pool_key: PoolKey,
        *,
        session_id: str = '',
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> PooledProcess | None:
        """Acquire a healthy warm idle process for ``pool_key``, or ``None``.

        Prefers an exact ``session_id`` match when provided, otherwise picks
        the most recently used idle healthy entry for the same ``pool_key`` on
        the same event loop. Returns ``None`` while pooling is disabled or a
        drain gate is active for ``(pool_key.key, pool_key.program)``.
        """
        if not self.is_enabled():
            return None

        target_loop = loop if loop is not None else _current_loop()
        to_close: list[PooledProcess] = []
        chosen: PooledProcess | None = None

        with self._lock:
            if self.is_draining(pool_key.key, pool_key.program):
                return None

            now = self._clock()
            ttl = self.idle_ttl
            exact: PooledProcess | None = None
            fallback: PooledProcess | None = None

            for entry_id, entry in list(self._entries.items()):
                if entry.in_use:
                    continue
                loop_closed = entry.loop is not None and entry.loop.is_closed()
                expired = ttl <= 0 or (now - entry.last_used_at) >= ttl
                if loop_closed or expired or not _is_healthy(entry):
                    self._entries.pop(entry_id, None)
                    self._track_closing_locked(entry)
                    to_close.append(entry)
                    continue
                if entry.pool_key != pool_key:
                    continue
                if entry.loop is not None:
                    if target_loop is None or entry.loop is not target_loop:
                        continue
                if session_id and entry.session_id == session_id:
                    if exact is None or entry.last_used_at > exact.last_used_at:
                        exact = entry
                elif not pool_key.mcp_enabled or not entry.session_id:
                    if fallback is None or entry.last_used_at > fallback.last_used_at:
                        fallback = entry

            chosen = exact or fallback
            if chosen is not None:
                chosen.in_use = True
                chosen.last_used_at = now
                chosen.turn_count += 1
            self._schedule_eviction_locked()

        for dead in to_close:
            self._close_entry(dead)
        return chosen

    def register_active(self, entry: PooledProcess) -> PooledProcess:
        """Track a newly spawned process as actively in use for a turn."""
        with self._lock:
            now = self._clock()
            entry.in_use = True
            if entry.created_at <= 0:
                entry.created_at = now
            entry.last_used_at = now
            if entry.turn_count == 0:
                entry.turn_count = 1
            if entry.loop is None:
                entry.loop = _current_loop()
            self._entries[id(entry)] = entry
        return entry

    def release(
        self,
        entry: PooledProcess,
        *,
        session_id: str | None = None,
        reusable: bool = True,
    ) -> bool:
        """Return an active process to idle pooling, or close it if non-reusable.

        Always unbinds ``entry.bridge`` immediately so idle processes fail
        closed between turns. Returns ``True`` if parked idle in the pool,
        ``False`` if torn down and removed.
        """
        if entry.bridge is not None and hasattr(entry.bridge, 'unbind'):
            with contextlib.suppress(Exception):
                entry.bridge.unbind()

        to_close: list[PooledProcess] = []
        parked = False

        with self._lock:
            if session_id is not None:
                entry.session_id = session_id
            now = self._clock()
            entry.last_used_at = now
            entry.in_use = False

            keepable = (
                bool(reusable)
                and self.is_enabled()
                and not self.is_draining(entry.pool_key.key, entry.pool_key.program)
                and _is_healthy(entry)
                and (entry.loop is None or not entry.loop.is_closed())
            )
            if not keepable:
                self._entries.pop(id(entry), None)
                self._track_closing_locked(entry)
                to_close.append(entry)
            else:
                self._entries[id(entry)] = entry
                ttl = self.idle_ttl

                # Prune dead/expired idle siblings first.
                for eid, other in list(self._entries.items()):
                    if other is entry or other.in_use:
                        continue
                    if (
                        (other.loop is not None and other.loop.is_closed())
                        or (now - other.last_used_at) >= ttl
                        or not _is_healthy(other)
                    ):
                        self._entries.pop(eid, None)
                        self._track_closing_locked(other)
                        to_close.append(other)

                # Enforce max_per_key on idle entries for this PoolKey (LRU eviction).
                same_key_idle = [
                    e for e in self._entries.values()
                    if not e.in_use and e.pool_key == entry.pool_key
                ]
                if len(same_key_idle) > self.max_per_key:
                    same_key_idle.sort(key=lambda e: (e is entry, e.last_used_at))
                    overflow = len(same_key_idle) - self.max_per_key
                    for victim in same_key_idle[:overflow]:
                        self._entries.pop(id(victim), None)
                        self._track_closing_locked(victim)
                        to_close.append(victim)

                # Enforce max_total across all idle entries (LRU eviction).
                all_idle = [e for e in self._entries.values() if not e.in_use]
                if len(all_idle) > self.max_total:
                    all_idle.sort(key=lambda e: (e is entry, e.last_used_at))
                    overflow = len(all_idle) - self.max_total
                    for victim in all_idle[:overflow]:
                        self._entries.pop(id(victim), None)
                        self._track_closing_locked(victim)
                        to_close.append(victim)

                parked = id(entry) in self._entries

            self._schedule_eviction_locked()

        for victim in to_close:
            self._close_entry(victim)
        return parked

    def discard(self, entry: PooledProcess) -> bool:
        """Stop ``entry``'s process and bridge and remove it from the pool."""
        with self._lock:
            entry.in_use = False
            existed = self._entries.pop(id(entry), None) is not None
            self._track_closing_locked(entry)
            self._schedule_eviction_locked()
        self._close_entry(entry)
        return existed

    def evict_expired(self, now: float | None = None) -> int:
        """Close and remove all idle entries older than ``idle_ttl`` (or unhealthy)."""
        cutoff = self._clock() if now is None else float(now)
        ttl = self.idle_ttl
        to_close: list[PooledProcess] = []

        with self._lock:
            for eid, entry in list(self._entries.items()):
                if entry.in_use:
                    continue
                expired = ttl <= 0 or (cutoff - entry.last_used_at) >= ttl
                dead = (entry.loop is not None and entry.loop.is_closed()) or not _is_healthy(entry)
                if expired or dead:
                    self._entries.pop(eid, None)
                    self._track_closing_locked(entry)
                    to_close.append(entry)
            self._schedule_eviction_locked()

        for victim in to_close:
            self._close_entry(victim)
        return len(to_close)

    def active_count(self, program: str = '', *, key: str = '') -> int:
        """Number of currently active (in-use) live pooled processes."""
        with self._lock:
            count = 0
            for entry in self._entries.values():
                if not entry.in_use:
                    continue
                if not self._entry_matches_target(entry, program=program, key=key):
                    continue
                try:
                    if entry.proc is not None and entry.proc.poll() is None:
                        count += 1
                except Exception:  # noqa: BLE001
                    continue
            return count

    def idle_count(self, program: str = '', *, key: str = '') -> int:
        """Number of currently idle live pooled processes."""
        to_close: list[PooledProcess] = []
        count = 0
        with self._lock:
            for eid, entry in list(self._entries.items()):
                if entry.in_use:
                    continue
                if not self._entry_matches_target(entry, program=program, key=key):
                    continue
                try:
                    alive = entry.proc is not None and entry.proc.poll() is None
                except Exception:  # noqa: BLE001
                    alive = False
                if not alive:
                    self._entries.pop(eid, None)
                    to_close.append(entry)
                    continue
                count += 1
            if to_close:
                self._schedule_eviction_locked()
        for dead in to_close:
            self._close_entry(dead)
        return count

    def has_idle(
        self,
        pool_key: PoolKey,
        *,
        session_id: str = '',
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> bool:
        """True when an eligible healthy, non-expired idle process exists for ``pool_key``.

        Matches ``acquire()`` eligibility for ``session_id`` and ``mcp_enabled``.
        """
        if not self.is_enabled():
            return False
        target_loop = loop if loop is not None else _current_loop()
        with self._lock:
            if self.is_draining(pool_key.key, pool_key.program):
                return False
            now = self._clock()
            ttl = self.idle_ttl
            for entry in self._entries.values():
                if entry.in_use or entry.pool_key != pool_key:
                    continue
                if entry.loop is not None and (
                    entry.loop.is_closed() or target_loop is None or entry.loop is not target_loop
                ):
                    continue
                if ttl <= 0 or (now - entry.last_used_at) >= ttl:
                    continue
                if not _is_healthy(entry):
                    continue
                eligible = (
                    (bool(session_id) and entry.session_id == session_id)
                    or (not pool_key.mcp_enabled or not entry.session_id)
                )
                if eligible:
                    return True
            return False

    def has_active(
        self,
        pool_key: PoolKey,
        *,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> bool:
        """True when a live, in-use pooled process is currently active for ``pool_key``."""
        target_loop = loop if loop is not None else _current_loop()
        with self._lock:
            for entry in self._entries.values():
                if not entry.in_use or entry.pool_key != pool_key:
                    continue
                if entry.loop is not None and (
                    entry.loop.is_closed() or target_loop is None or entry.loop is not target_loop
                ):
                    continue
                if _is_healthy(entry):
                    return True
            return False

    def begin_drain(self, key: str, program: str) -> DrainLease:
        """Enter the Installation Drain Gate for ``(key, program)``.

        Marks ``(key, program)`` draining (blocking new acquisitions and
        preventing released processes from parking idle) and immediately tears
        down all idle pooled processes matching ``key`` or ``program``.
        """
        norm_prog = norm_program(program)
        lease = DrainLease(self, key, program, norm_prog)
        to_close: list[PooledProcess] = []

        with self._lock:
            self._drain_leases[id(lease)] = lease
            for eid, entry in list(self._entries.items()):
                if entry.in_use:
                    continue
                if lease.matches(entry.pool_key.key, norm_program(entry.pool_key.program)):
                    self._entries.pop(eid, None)
                    self._track_closing_locked(entry)
                    to_close.append(entry)
            self._schedule_eviction_locked()

        for victim in to_close:
            self._close_entry(victim, wait_exit=True)
        lease.drained_idle = len(to_close)
        return lease

    def end_drain(self, lease: DrainLease) -> None:
        """Release a previously acquired ``DrainLease`` (idempotent)."""
        with self._lock:
            lease._closed = True
            self._drain_leases.pop(id(lease), None)

    def shutdown_all(self, *, include_active: bool = False) -> int:
        """Tear down all idle pooled processes (or all entries if ``include_active``)."""
        to_close: list[PooledProcess] = []
        with self._lock:
            for eid, entry in list(self._entries.items()):
                if not include_active and entry.in_use:
                    continue
                entry.in_use = False
                self._entries.pop(eid, None)
                self._track_closing_locked(entry)
                to_close.append(entry)
            self._schedule_eviction_locked()

        for victim in to_close:
            self._close_entry(victim, wait_exit=True)
        return len(to_close)

    async def aflush(self, timeout: float = 5.0) -> None:
        """Wait for any pending background bridge shutdown tasks on this loop."""
        running = _current_loop()
        with self._lock:
            tasks = list(self._cleanup_tasks)
        pending = [
            t for t in tasks
            if not t.done() and (running is None or t.get_loop() is running)
        ]
        if not pending:
            return
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=timeout)

    async def ashutdown_all(self, *, include_active: bool = False, timeout: float = 5.0) -> int:
        """Async shutdown helper: tears down entries and awaits bridge stops."""
        closed = self.shutdown_all(include_active=include_active)
        await self.aflush(timeout=timeout)
        return closed

    def stats(self) -> dict[str, Any]:
        """Diagnostic snapshot of pool counts and active drain gates."""
        with self._lock:
            active = sum(1 for e in self._entries.values() if e.in_use)
            idle = sum(1 for e in self._entries.values() if not e.in_use)
            draining = sorted({
                lease.key or lease.program for lease in self._drain_leases.values()
            })
        return {
            'enabled': self.is_enabled(),
            'idle_ttl': self.idle_ttl,
            'max_per_key': self.max_per_key,
            'max_total': self.max_total,
            'active': active,
            'idle': idle,
            'draining': draining,
        }


pool = HarnessPool()
atexit.register(pool.shutdown_all, include_active=True)
