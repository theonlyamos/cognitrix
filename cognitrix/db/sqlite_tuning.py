"""SQLite PRAGMA tuning, periodic WAL checkpointing, and bounded lock-retry helpers.

Shared across odbms's async SQLite connection and the raw ``sqlite3`` connections
used by device sync, automation budgets, and fresh-join fencing so every connection
uses matching busy timeouts, WAL durability, and memory-conscious cache settings.
"""
from __future__ import annotations

import asyncio
import logging
import random
import sqlite3
import time
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

logger = logging.getLogger('cognitrix.log')

T = TypeVar('T')

SQLITE_BUSY_TIMEOUT_MS = 30_000
SQLITE_CONNECT_TIMEOUT_SECONDS = SQLITE_BUSY_TIMEOUT_MS / 1000.0
SQLITE_WAL_CHECKPOINT_INTERVAL_SECONDS = 600.0
# Scheduler/check-in lock retries must not stack multiple 30s busy_timeout waits:
# fast lock upgrades (e.g. SHARED->RESERVED failing in <1ms) retry promptly, while
# an attempt that already waited inside SQLite's busy_timeout stops immediately.
SCHEDULER_LOCK_RETRY_ATTEMPTS = 2
SCHEDULER_LOCK_RETRY_BUDGET_SECONDS = 5.0

# Per-connection PRAGMAs applied to every SQLite handle (odbms + raw sqlite3).
# - busy_timeout=30000: wait up to 30s for concurrent writers before failing.
# - synchronous=NORMAL: safe under WAL mode and avoids an fsync on every commit.
# - cache_size=-16000: 16 MB page cache (safe for a 2 GB VPS).
# - temp_store=MEMORY: keep temp sorts/indexes off slow disk.
# - wal_autocheckpoint=1000: checkpoint automatically every ~4 MB of WAL frames.
SQLITE_PRAGMAS: tuple[str, ...] = (
    f'PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}',
    'PRAGMA synchronous=NORMAL',
    'PRAGMA cache_size=-16000',
    'PRAGMA temp_store=MEMORY',
    'PRAGMA wal_autocheckpoint=1000',
)

_LOCKED_MARKERS = (
    'database is locked',
    'database table is locked',
    'database schema is locked',
    'sqlite_busy',
    'sqlite_locked',
)

_VALID_CHECKPOINT_MODES = frozenset({'PASSIVE', 'FULL', 'RESTART', 'TRUNCATE'})


def apply_sqlite_pragmas(conn: sqlite3.Connection, *, enable_wal: bool = False) -> None:
    """Apply Cognitrix's standard SQLite PRAGMAs to a synchronous connection."""
    statements = ('PRAGMA journal_mode=WAL', *SQLITE_PRAGMAS) if enable_wal else SQLITE_PRAGMAS
    for statement in statements:
        try:
            conn.execute(statement)
        except sqlite3.Error:
            logger.debug('SQLite refused %s', statement, exc_info=True)


async def tune_async_sqlite(database: Any) -> None:
    """Apply Cognitrix's standard SQLite PRAGMAs to an async odbms SQLite database."""
    if getattr(database, 'dbms', '') != 'sqlite':
        return
    for statement in SQLITE_PRAGMAS:
        try:
            await database.query(statement)
        except Exception:  # noqa: BLE001 - a setting SQLite refuses only costs speed
            logger.debug('SQLite refused %s', statement, exc_info=True)


def is_sqlite_locked_error(exc: BaseException | None) -> bool:
    """True when ``exc`` (or a chained cause/context) is a transient SQLite lock error."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    depth = 0
    while cur is not None and id(cur) not in seen and depth < 8:
        seen.add(id(cur))
        depth += 1
        msg = str(cur).lower()
        if any(marker in msg for marker in _LOCKED_MARKERS):
            return True
        if isinstance(cur, sqlite3.OperationalError) and ('locked' in msg or 'busy' in msg):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


async def retry_sqlite_locked(
    fn: Callable[[], Awaitable[T]],
    *,
    attempts: int = 4,
    base_delay: float = 0.05,
    max_delay: float = 0.6,
    max_total_seconds: float | None = None,
) -> T:
    """Retry an async DB operation on transient SQLite lock errors with exponential jitter.

    When ``max_total_seconds`` is set, stops retrying once elapsed wall time
    reaches the budget so callers never stack multiple ``busy_timeout`` waits.
    """
    total = max(1, int(attempts))
    started = time.monotonic()
    for attempt in range(total):
        try:
            return await fn()
        except Exception as exc:
            if attempt >= total - 1 or not is_sqlite_locked_error(exc):
                raise
            delay = min(max_delay, base_delay * (2 ** attempt)) * random.uniform(0.5, 1.5)
            if max_total_seconds is not None:
                remaining = max_total_seconds - (time.monotonic() - started)
                if remaining <= 0:
                    raise
                delay = min(delay, remaining)
            logger.debug(
                'SQLite locked (attempt %d/%d); retrying in %.3fs: %s',
                attempt + 1,
                total,
                delay,
                exc,
            )
            await asyncio.sleep(delay)
    raise AssertionError('unreachable')


def retry_sqlite_locked_sync(
    fn: Callable[[], T],
    *,
    attempts: int = 4,
    base_delay: float = 0.05,
    max_delay: float = 0.6,
    max_total_seconds: float | None = None,
) -> T:
    """Retry a sync SQLite operation on transient lock errors with exponential jitter."""
    total = max(1, int(attempts))
    started = time.monotonic()
    for attempt in range(total):
        try:
            return fn()
        except Exception as exc:
            if attempt >= total - 1 or not is_sqlite_locked_error(exc):
                raise
            delay = min(max_delay, base_delay * (2 ** attempt)) * random.uniform(0.5, 1.5)
            if max_total_seconds is not None:
                remaining = max_total_seconds - (time.monotonic() - started)
                if remaining <= 0:
                    raise
                delay = min(delay, remaining)
            logger.debug(
                'SQLite locked (attempt %d/%d); retrying in %.3fs: %s',
                attempt + 1,
                total,
                delay,
                exc,
            )
            time.sleep(delay)
    raise AssertionError('unreachable')


async def checkpoint_sqlite_wal(
    database: Any = None,
    *,
    mode: str = 'PASSIVE',
) -> tuple[int, int, int] | None:
    """Run a non-blocking WAL checkpoint on SQLite; returns (busy, log, checkpointed) or None."""
    normalized = str(mode or 'PASSIVE').upper()
    if normalized not in _VALID_CHECKPOINT_MODES:
        raise ValueError(f'Unsupported WAL checkpoint mode: {mode!r}')
    if database is None:
        from odbms import DBMS

        database = DBMS.Database
    if getattr(database, 'dbms', '') != 'sqlite':
        return None
    try:
        rows = await database.query(f'PRAGMA wal_checkpoint({normalized})')
    except Exception:  # noqa: BLE001
        logger.debug('SQLite WAL checkpoint (%s) failed', normalized, exc_info=True)
        return None
    if isinstance(rows, list) and rows:
        first = rows[0]
        if isinstance(first, dict):
            return (
                int(first.get('busy', 0) or 0),
                int(first.get('log', 0) or 0),
                int(first.get('checkpointed', 0) or 0),
            )
        if isinstance(first, (tuple, list)) and len(first) >= 3:
            return int(first[0]), int(first[1]), int(first[2])
    return None
