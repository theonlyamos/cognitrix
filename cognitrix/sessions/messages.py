"""Append-only per-message storage for Session transcripts.

Instead of rewriting a session's entire ``chat`` JSON blob on every turn or
checkpoint, each entry in ``Session.chat`` is stored as its own row in
``session_messages`` keyed by ``(session_id, seq)``.

- On normal append-only saves (existing prefix ``0..M-1`` unchanged), only the
  newly appended rows ``M..N-1`` are inserted.
- On rewind, edit, compaction fold or clear, only rows at or after the first
  changed index are truncated/replaced inside a transaction.
- Legacy sessions whose messages live only in ``sessions.chat`` are read
  transparently and lazily backfilled on first load or paginated read.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import uuid
import weakref
from collections.abc import Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from typing import Any

from pydantic import Field, field_validator

from cognitrix.db import Model
from cognitrix.sessions.blobs import (
    compact_chat_for_storage,
    hydrate_chat,
    hydrate_entry,
)

logger = logging.getLogger('cognitrix.log')

DEFAULT_PAGE_LIMIT = 50
MAX_PAGE_LIMIT = 500
INDEX_NAME = 'ux_session_messages_session_seq'
EMPTY_HISTORY_VERSION = 'empty'

# Databases where we have already ensured the session_messages table and index
# in this process. WeakSet avoids holding closed DB handles and prevents id()
# reuse collisions across tests.
_ENSURED_DBS: weakref.WeakSet[Any] = weakref.WeakSet()
_ENSURE_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()

class _ReentrantSessionLock:
    """Per-task re-entrant asyncio lock for serializing session message writes."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task[Any] | None = None
        self._depth = 0

    async def acquire(self) -> None:
        task = asyncio.current_task()
        if self._owner is task and task is not None:
            self._depth += 1
            return
        await self._lock.acquire()
        self._owner = task
        self._depth = 1

    def release(self) -> None:
        self._depth -= 1
        if self._depth == 0:
            self._owner = None
            self._lock.release()


# Per-(event-loop, session_id) ref-counted locks to serialize concurrent
# sync_messages / backfill_messages_if_empty / clear calls without leaking entries.
_SESSION_LOCKS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    dict[str, tuple[_ReentrantSessionLock, int]],
] = weakref.WeakKeyDictionary()


@asynccontextmanager
async def _session_lock(session_id: str):
    loop = asyncio.get_running_loop()
    locks = _SESSION_LOCKS.setdefault(loop, {})
    lock, waiters = locks.get(session_id, (None, 0))
    if lock is None:
        lock = _ReentrantSessionLock()
    locks[session_id] = (lock, waiters + 1)
    acquired = False
    try:
        await lock.acquire()
        acquired = True
        yield
    finally:
        if acquired:
            lock.release()
        cur_lock, cur_waiters = locks.get(session_id, (None, 0))
        if cur_lock is lock:
            if cur_waiters <= 1:
                locks.pop(session_id, None)
            else:
                locks[session_id] = (lock, cur_waiters - 1)


def _is_integrity_error(exc: BaseException) -> bool:
    """True when ``exc`` represents a unique-key / integrity constraint clash."""
    if isinstance(exc, sqlite3.IntegrityError):
        return True
    names = {cls.__name__ for cls in type(exc).__mro__}
    if names & {'IntegrityError', 'UniqueViolationError', 'UniqueViolation', 'DuplicateKeyError'}:
        return True
    msg = str(exc).lower()
    return any(
        needle in msg
        for needle in ('unique constraint', 'duplicate key', 'duplicate entry', 'integrity error')
    )


def _is_transient_tx_error(exc: BaseException) -> bool:
    """True when ``exc`` represents a retryable transient transaction or lock conflict."""
    has_label = getattr(exc, 'has_error_label', None)
    if callable(has_label):
        try:
            if has_label('TransientTransactionError') or has_label('UnknownTransactionCommitResult'):
                return True
        except Exception:
            pass
    if getattr(exc, 'code', None) == 112:
        return True
    msg = str(exc).lower()
    return any(
        needle in msg
        for needle in ('writeconflict', 'transienttransactionerror', 'database is locked')
    )


def _in_transaction(db: Any) -> bool:
    current_tx = getattr(db, '_current_tx', None)
    return bool(callable(current_tx) and current_tx() is not None)


def _base_digest(stored: Any) -> str:
    """Strip an optional rewrite nonce suffix from a stored row digest."""
    return str(stored or '').split(':', 1)[0]


def _history_version_from_row(row_id: Any, seq: Any, digest: Any) -> str:
    token = f'{int(seq or 0)}:{row_id or ""}:{digest or ""}'
    return hashlib.sha256(token.encode('utf-8')).hexdigest()[:16]


def _history_version_from_fallback(chat: list[dict[str, Any]]) -> str:
    if not chat:
        return EMPTY_HISTORY_VERSION
    return f'inline:{entry_digest(chat[0])}'


class SessionMessage(Model):
    session_id: str
    seq: int
    role: str = ''
    entry_type: str = ''
    is_user_turn: bool = False
    payload: dict[str, Any] = Field(default_factory=dict)
    digest: str = ''

    @field_validator('session_id', 'role', 'entry_type', 'digest', mode='before')
    @classmethod
    def _text(cls, value: Any) -> str:
        return '' if value is None else str(value)

    @field_validator('seq', mode='before')
    @classmethod
    def _seq(cls, value: Any) -> int:
        return int(value or 0)

    @field_validator('is_user_turn', mode='before')
    @classmethod
    def _flag(cls, value: Any) -> bool:
        if isinstance(value, str):
            return value.strip().lower() in ('1', 'true', 't', 'yes')
        return bool(value)

    @field_validator('payload', mode='before')
    @classmethod
    def _payload(cls, value: Any) -> dict[str, Any]:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                return {}
        return value if isinstance(value, dict) else {}


def entry_digest(entry: Any) -> str:
    """Stable short content digest for one chat entry."""
    text = json.dumps(entry, sort_keys=True, separators=(',', ':'), ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]


def is_user_turn_entry(entry: Any) -> bool:
    """True when ``entry`` counts as a user turn for rewind/branch numbering."""
    if not isinstance(entry, dict):
        return False
    if str(entry.get('role', '')).lower() != 'user' or entry.get('type') != 'text':
        return False
    content = str(entry.get('content') or '')
    if not content.strip():
        return False
    from cognitrix.media.documents import DOCUMENT_HISTORY_MARKER

    return not content.startswith(DOCUMENT_HISTORY_MARKER)


def _build_row(session_id: str, seq: int, entry: Any, digest: str) -> SessionMessage:
    payload = dict(entry) if isinstance(entry, dict) else {'value': entry}
    return SessionMessage(
        session_id=str(session_id),
        seq=seq,
        role=str(payload.get('role') or ''),
        entry_type=str(payload.get('type') or ''),
        is_user_turn=is_user_turn_entry(payload),
        payload=payload,
        digest=digest,
    )


async def ensure_table() -> bool:
    """Ensure ``session_messages`` and its ``(session_id, seq)`` index exist on
    the active database. Safe to call repeatedly; returns False if no database
    is connected."""
    try:
        database = SessionMessage._db()
    except Exception:
        return False
    if database is None:
        return False
    try:
        if database in _ENSURED_DBS:
            return True
    except TypeError:
        pass
    loop = asyncio.get_running_loop()
    lock = _ENSURE_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _ENSURE_LOCKS[loop] = lock
    async with lock:
        try:
            database = SessionMessage._db()
        except Exception:
            return False
        if database is None:
            return False
        try:
            if database in _ENSURED_DBS:
                return True
        except TypeError:
            pass
        try:
            await SessionMessage.create_table_async()
            dbms = getattr(database, 'dbms', '')
            if dbms in ('sqlite', 'postgresql', 'mongodb'):
                await database.create_index(
                    SessionMessage.table_name(),
                    ['session_id', 'seq'],
                    unique=True,
                    name=INDEX_NAME,
                )
            elif dbms == 'mysql':
                from cognitrix.config import _create_mysql_index

                await _create_mysql_index(database, SessionMessage, INDEX_NAME, ('session_id', 'seq'), True)
        except Exception:
            logger.debug('Could not ensure session_messages table', exc_info=True)
            return False
        if not _in_transaction(database):
            try:
                _ENSURED_DBS.add(database)
            except TypeError:
                pass
        return True


def equivalent_entry_digests(
    raw_entry: Any,
    compacted_entry: Any,
    digest_fn: Any = entry_digest,
) -> frozenset[str]:
    """Digests equivalent to ``compacted_entry`` for prefix matching against
    existing ``session_messages`` rows (covering both compacted and legacy
    uncompacted rows that stored ``outcome.text`` or inline base64 data URIs)."""
    digests = {digest_fn(compacted_entry)}
    if raw_entry is not compacted_entry:
        digests.add(digest_fn(raw_entry))
    hydrated = hydrate_entry(compacted_entry)
    if hydrated is not compacted_entry:
        digests.add(digest_fn(hydrated))
    return frozenset(digests)


def _common_prefix_len(
    existing: list[dict[str, Any]],
    new_digests: list[str],
    accepted_digests: list[frozenset[str]] | None = None,
) -> int:
    """Count how many leading rows in ``existing`` (sorted by seq ASC) form a
    contiguous 0..K-1 prefix with digests matching ``new_digests`` (or any
    equivalent legacy digest in ``accepted_digests``)."""
    common = 0
    for idx, row in enumerate(existing):
        if int(row.get('seq') if row.get('seq') is not None else -1) != idx:
            break
        if idx >= len(new_digests):
            break
        stored_base = _base_digest(row.get('digest'))
        if accepted_digests is not None:
            if stored_base not in accepted_digests[idx]:
                break
        elif stored_base != new_digests[idx]:
            break
        common = idx + 1
    return common


async def sync_messages(
    session_id: str,
    chat: list[dict[str, Any]] | None,
) -> list[str]:
    """Persist ``chat`` incrementally in ``session_messages``.

    - Append-only change: inserts only ``seq = M .. N-1``, leaving ``0 .. M-1``
      untouched.
    - Pure truncation (rewind): deletes only ``seq >= N``, leaving ``0 .. N-1``
      untouched (updating ``seq=0``'s rewrite tag so ``history_version`` moves).
    - Mid-history edit / compaction fold: inside a transaction, deletes rows
      with ``seq >= common`` and inserts ``common .. N-1``.
    - Clear (empty list): deletes all rows for ``session_id``.

    Serialized per session in-process, wrapped in a DB transaction, and retried
    on unique/integrity or transient transaction conflicts from concurrent
    writers.

    Returns the list of entry digests corresponding to ``chat``.
    """
    sid = str(session_id)
    raw_entries = list(chat or [])
    entries = compact_chat_for_storage(raw_entries)
    new_digests = [entry_digest(entry) for entry in entries]
    accepted_digests = [
        equivalent_entry_digests(raw_entry, entry)
        for raw_entry, entry in zip(raw_entries, entries, strict=True)
    ]
    if not await ensure_table():
        return new_digests

    async with _session_lock(sid):
        db = SessionMessage._db()
        outer_tx = _in_transaction(db)
        for attempt in range(4):
            try:
                async with db.transaction():
                    if not entries:
                        # Write-first delete avoids SQLite SHARED->RESERVED upgrade
                        # errors when clearing inside a combined Session transaction.
                        await SessionMessage.delete_many({'session_id': sid})
                        return []

                    existing = await SessionMessage.find_columns(
                        {'session_id': sid},
                        columns=('id', 'seq', 'digest'),
                        sort='seq',
                    )

                    common = _common_prefix_len(existing, new_digests, accepted_digests)

                    # Exact match: every existing row matches in order and length.
                    if common == len(existing) == len(entries):
                        return new_digests

                    # Pure append: existing rows 0..common-1 are unchanged; insert only new rows.
                    if common == len(existing) and len(entries) > common:
                        rows = [
                            _build_row(sid, seq, entries[seq], new_digests[seq])
                            for seq in range(common, len(entries))
                        ]
                        await SessionMessage.insert_many(rows)
                        return new_digests

                    # Destructive mutation (rewind, edit, fold, or out-of-order repair):
                    # replace only from ``common`` onwards inside the transaction.
                    if common == 0:
                        await SessionMessage.delete_many({'session_id': sid})
                    else:
                        await SessionMessage.delete_many({'session_id': sid, 'seq': {'$gte': common}})
                        # Prefix rows keep their exact ids, while seq=0 gets a fresh rewrite
                        # nonce so paginated cursors detect rewinds/edits even when seq=0 stays.
                        seq0_id = existing[0].get('id') if existing else None
                        if seq0_id:
                            await SessionMessage.update_one(
                                {'id': seq0_id},
                                {'digest': f'{new_digests[0]}:{uuid.uuid4().hex[:8]}'},
                            )
                    if common < len(entries):
                        rows = [
                            _build_row(sid, seq, entries[seq], new_digests[seq])
                            for seq in range(common, len(entries))
                        ]
                        await SessionMessage.insert_many(rows)
                    return new_digests
            except Exception as exc:
                if (
                    attempt < 3
                    and not outer_tx
                    and (_is_integrity_error(exc) or _is_transient_tx_error(exc))
                ):
                    logger.debug(
                        'Retrying sync_messages for %s after concurrent write conflict (attempt %d)',
                        sid,
                        attempt + 1,
                        exc_info=True,
                    )
                    await asyncio.sleep(0.02 * (attempt + 1))
                    continue
                raise
    return new_digests


async def backfill_messages_if_empty(
    session_id: str,
    chat: list[dict[str, Any]] | None,
) -> bool:
    """Insert legacy inline ``chat`` rows ONLY when ``session_messages`` has
    zero rows for ``session_id``.

    Safe to call from read paths: NEVER deletes or truncates existing rows, and
    silently yields to concurrent writers on duplicate-key conflicts.
    Returns True if rows were inserted by this call.
    """
    entries = list(chat or [])
    if not entries:
        return False
    if not await ensure_table():
        return False
    sid = str(session_id)
    async with _session_lock(sid):
        db = SessionMessage._db()
        outer_tx = _in_transaction(db)
        for attempt in range(4):
            try:
                async with db.transaction():
                    if await SessionMessage.count({'session_id': sid}) > 0:
                        return False
                    from cognitrix.sessions.base import Session

                    row = await db.find_one(
                        Session.table_name(),
                        Session.normalise({'id': sid}, 'params'),
                        projection=['chat'],
                    )
                    if not row:
                        return False
                    current_inline = row.get('chat')
                    if isinstance(current_inline, str):
                        try:
                            current_inline = json.loads(current_inline)
                        except ValueError:
                            current_inline = []
                    if not isinstance(current_inline, list) or not current_inline:
                        return False
                    compacted = compact_chat_for_storage(current_inline)
                    rows = [
                        _build_row(sid, seq, entry, entry_digest(entry))
                        for seq, entry in enumerate(compacted)
                    ]
                    await SessionMessage.insert_many(rows)
                    return True
            except Exception as exc:
                if not outer_tx and _is_integrity_error(exc):
                    logger.debug('Skipped concurrent backfill_messages_if_empty for %s', sid)
                    return False
                if attempt < 3 and not outer_tx and _is_transient_tx_error(exc):
                    logger.debug(
                        'Retrying backfill_messages_if_empty for %s after transient conflict (attempt %d)',
                        sid,
                        attempt + 1,
                        exc_info=True,
                    )
                    await asyncio.sleep(0.02 * (attempt + 1))
                    continue
                raise
    return False


async def load_messages(
    session_id: str,
    *,
    fallback_chat: list[dict[str, Any]] | None = None,
    backfill: bool = True,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Load the full ordered chat transcript for ``session_id``.

    Prefers existing ``session_messages`` rows and NEVER deletes or truncates
    from a read path. Legacy sessions with 0 rows in ``session_messages`` fall
    back to ``fallback_chat`` and optionally insert-if-empty when
    ``backfill=True``.
    """
    sid = str(session_id)
    table_ready = await ensure_table()
    if table_ready:
        rows = await SessionMessage.find_many({'session_id': sid}, sort='seq')
        if rows:
            entries = [hydrate_entry(row.payload) for row in rows]
            digests = [_base_digest(row.digest) or entry_digest(row.payload) for row in rows]
            return entries, digests

    if isinstance(fallback_chat, list) and len(fallback_chat) > 0:
        entries = list(fallback_chat)
        if backfill and table_ready:
            try:
                inserted = await backfill_messages_if_empty(sid, entries)
            except Exception:
                logger.debug('Could not backfill session_messages for %s', sid, exc_info=True)
                inserted = False
            if not inserted:
                rows = await SessionMessage.find_many({'session_id': sid}, sort='seq')
                if rows:
                    return (
                        [hydrate_entry(row.payload) for row in rows],
                        [_base_digest(row.digest) or entry_digest(row.payload) for row in rows],
                    )
        hydrated = hydrate_chat(entries)
        return hydrated, [entry_digest(entry) for entry in compact_chat_for_storage(entries)]

    return [], []


async def _read_history_version(
    sid: str,
    total: int,
    rows: list[SessionMessage] | None = None,
) -> str:
    if total <= 0:
        return EMPTY_HISTORY_VERSION
    if rows and int(rows[0].seq) == 0:
        digest = rows[0].digest or entry_digest(rows[0].payload)
        return _history_version_from_row(rows[0].id, rows[0].seq, digest)
    first = await SessionMessage.find_columns(
        {'session_id': sid},
        columns=('id', 'seq', 'digest'),
        limit=1,
        sort='seq',
    )
    if not first:
        return EMPTY_HISTORY_VERSION
    row0 = first[0]
    return _history_version_from_row(row0.get('id'), row0.get('seq'), row0.get('digest'))


def _slice_fallback(
    chat: list[dict[str, Any]],
    *,
    limit: int,
    before: int | None,
) -> dict[str, Any]:
    total = len(chat)
    version = _history_version_from_fallback(chat)
    if total == 0:
        return {
            'messages': [],
            'total': 0,
            'has_more': False,
            'next_before': None,
            'start_index': 0,
            'prior_turns': 0,
            'history_version': EMPTY_HISTORY_VERSION,
        }
    end = total if before is None else max(0, min(total, before))
    start = max(0, end - limit)
    messages = hydrate_chat(list(chat[start:end]))
    has_more = start > 0 and len(messages) > 0
    prior_turns = sum(1 for entry in chat[:start] if is_user_turn_entry(entry)) if start > 0 else 0
    return {
        'messages': messages,
        'total': total,
        'has_more': has_more,
        'next_before': start if has_more else None,
        'start_index': start if messages else 0,
        'prior_turns': prior_turns,
        'history_version': version,
    }


async def paginate_messages(
    session_id: str,
    *,
    limit: int = DEFAULT_PAGE_LIMIT,
    before: int | None = None,
    fallback_chat: list[dict[str, Any]] | None = None,
    fallback_loader: Callable[[], Awaitable[list[dict[str, Any]] | None]] | None = None,
) -> dict[str, Any]:
    """Return one page of chat entries ending before ``before`` (or at the
    latest entry when ``before`` is None), in chronological order.

    Paginates directly from ``session_messages`` with zero DB writes whenever
    rows exist, never loading or diffing inline ``sessions.chat``. Falls back
    to inline ``chat`` (insert-if-empty) only when ``session_messages`` has 0
    rows.
    """
    if isinstance(limit, bool) or limit < 1 or limit > MAX_PAGE_LIMIT:
        raise ValueError(f'limit must be between 1 and {MAX_PAGE_LIMIT}')
    if before is not None and (isinstance(before, bool) or before < 0):
        raise ValueError('before must be >= 0')

    sid = str(session_id)

    async def _resolve_fallback() -> list[dict[str, Any]]:
        if isinstance(fallback_chat, list) and len(fallback_chat) > 0:
            return list(fallback_chat)
        if fallback_loader is not None:
            loaded = await fallback_loader()
            if isinstance(loaded, list) and len(loaded) > 0:
                return list(loaded)
        return []

    if not await ensure_table():
        return _slice_fallback(await _resolve_fallback(), limit=limit, before=before)

    total = await SessionMessage.count({'session_id': sid})
    if total == 0:
        legacy = await _resolve_fallback()
        if not legacy:
            return {
                'messages': [],
                'total': 0,
                'has_more': False,
                'next_before': None,
                'start_index': 0,
                'prior_turns': 0,
                'history_version': EMPTY_HISTORY_VERSION,
            }
        try:
            await backfill_messages_if_empty(sid, legacy)
        except Exception:
            logger.debug('Could not backfill legacy chat %s during paginate', sid, exc_info=True)
            return _slice_fallback(legacy, limit=limit, before=before)
        total = await SessionMessage.count({'session_id': sid})
        if total == 0:
            return _slice_fallback(legacy, limit=limit, before=before)

    if before is not None and before <= 0:
        return {
            'messages': [],
            'total': total,
            'has_more': False,
            'next_before': None,
            'start_index': 0,
            'prior_turns': 0,
            'history_version': await _read_history_version(sid, total),
        }

    conditions: dict[str, Any] = {'session_id': sid}
    if before is not None:
        conditions['seq'] = {'$lt': before}

    # Fetch limit + 1 in reverse order to detect ``has_more`` without an extra query.
    rows = await SessionMessage.find_many(conditions, limit=limit + 1, sort='-seq')
    has_more = len(rows) > limit
    if has_more:
        rows = rows[:limit]
    rows.reverse()

    if not rows:
        return {
            'messages': [],
            'total': total,
            'has_more': False,
            'next_before': None,
            'start_index': 0,
            'prior_turns': 0,
            'history_version': await _read_history_version(sid, total),
        }

    start_index = int(rows[0].seq)
    next_before = start_index if has_more else None
    prior_turns = (
        await SessionMessage.count({'session_id': sid, 'seq': {'$lt': start_index}, 'is_user_turn': True})
        if start_index > 0
        else 0
    )
    history_version = await _read_history_version(sid, total, rows)
    return {
        'messages': [hydrate_entry(row.payload) for row in rows],
        'total': total,
        'has_more': has_more,
        'next_before': next_before,
        'start_index': start_index,
        'prior_turns': prior_turns,
        'history_version': history_version,
    }


def _sql_placeholders(dbms: str, count: int, start: int = 1) -> str:
    if dbms == 'sqlite':
        return ', '.join('?' for _ in range(count))
    if dbms == 'postgresql':
        return ', '.join(f'${i}' for i in range(start, start + count))
    return ', '.join('%s' for _ in range(count))


async def counts_for_sessions(session_ids: Iterable[str]) -> dict[str, int]:
    """Return ``{session_id: row_count}`` for the given sessions without N+1 queries."""
    ids = list(dict.fromkeys(str(sid) for sid in session_ids if sid))
    if not ids or not await ensure_table():
        return {}
    db = SessionMessage._db()
    dbms = getattr(db, 'dbms', '')
    table = SessionMessage.table_name()
    counts: dict[str, int] = {}
    if dbms in ('sqlite', 'postgresql', 'mysql'):
        q_table = db.q(table)
        q_sid = db.q('session_id')
        for offset in range(0, len(ids), 400):
            chunk = ids[offset:offset + 400]
            marks = _sql_placeholders(dbms, len(chunk))
            rows = await db.query(
                f'SELECT {q_sid} AS session_id, COUNT(*) AS cnt '
                f'FROM {q_table} WHERE {q_sid} IN ({marks}) GROUP BY {q_sid}',
                tuple(chunk),
            )
            for row in rows or []:
                counts[str(row['session_id'])] = int(row['cnt'] or 0)
        return counts
    for sid in ids:
        counts[sid] = await SessionMessage.count({'session_id': sid})
    return counts


async def first_user_messages_for_sessions(
    session_ids: Iterable[str],
    *,
    require_explicit_text: bool = True,
) -> dict[str, dict[str, Any]]:
    """Return ``{session_id: payload}`` for the earliest user text message of
    each session in ``session_ids`` without hydrating full transcripts."""
    ids = list(dict.fromkeys(str(sid) for sid in session_ids if sid))
    if not ids or not await ensure_table():
        return {}
    db = SessionMessage._db()
    dbms = getattr(db, 'dbms', '')
    table = SessionMessage.table_name()
    out: dict[str, dict[str, Any]] = {}
    if dbms in ('sqlite', 'postgresql', 'mysql'):
        q_table = db.q(table)
        q_sid = db.q('session_id')
        q_seq = db.q('seq')
        q_payload = db.q('payload')
        q_role = db.q('role')
        q_type = db.q('entry_type')
        q_turn = db.q('is_user_turn')
        for offset in range(0, len(ids), 400):
            chunk = ids[offset:offset + 400]
            marks = _sql_placeholders(dbms, len(chunk))
            if require_explicit_text:
                turn_mark = _sql_placeholders(dbms, 1, start=len(chunk) + 1)
                cond = f'{q_sid} IN ({marks}) AND {q_turn} = {turn_mark}'
                params: tuple[Any, ...] = (*chunk, db.adapt(True))
            else:
                cond = f"{q_sid} IN ({marks}) AND LOWER({q_role}) = 'user' AND ({q_type} = 'text' OR {q_type} = '')"
                params = tuple(chunk)
            rows = await db.query(
                f'SELECT m.{q_sid} AS session_id, m.{q_payload} AS payload '
                f'FROM {q_table} m '
                f'JOIN (SELECT {q_sid} AS sid, MIN({q_seq}) AS min_seq '
                f'FROM {q_table} WHERE {cond} GROUP BY {q_sid}) f '
                f'ON m.{q_sid} = f.sid AND m.{q_seq} = f.min_seq',
                params,
            )
            for row in rows or []:
                raw = row.get('payload')
                if isinstance(raw, str):
                    try:
                        raw = json.loads(raw)
                    except ValueError:
                        continue
                if isinstance(raw, dict):
                    out[str(row['session_id'])] = raw
        return out
    for sid in ids:
        cond_dict: dict[str, Any] = {'session_id': sid}
        if require_explicit_text:
            cond_dict['is_user_turn'] = True
        rows = await SessionMessage.find_many(cond_dict, limit=1 if require_explicit_text else 10, sort='seq')
        for row in rows:
            payload = row.payload
            if require_explicit_text or (
                str(payload.get('role', '')).lower() == 'user' and payload.get('type', 'text') == 'text'
            ):
                out[sid] = payload
                break
    return out


async def last_message_timestamps_for_sessions(
    session_ids: Iterable[str],
) -> dict[str, str]:
    """Return ``{session_id: canonical_utc_iso}`` for the latest message with a
    parseable ``timestamp`` in each session, without hydrating full transcripts."""
    from cognitrix.sessions.groups import format_utc_iso

    ids = list(dict.fromkeys(str(sid) for sid in session_ids if sid))
    if not ids or not await ensure_table():
        return {}
    db = SessionMessage._db()
    dbms = getattr(db, 'dbms', '')
    table = SessionMessage.table_name()
    out: dict[str, str] = {}

    def _extract_ts(raw: Any) -> str:
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                return ''
        if isinstance(raw, dict) and raw.get('timestamp'):
            return format_utc_iso(raw.get('timestamp'))
        return ''

    if dbms in ('sqlite', 'postgresql', 'mysql'):
        q_table = db.q(table)
        q_sid = db.q('session_id')
        q_seq = db.q('seq')
        q_payload = db.q('payload')
        need_scan: list[str] = []
        for offset in range(0, len(ids), 400):
            chunk = ids[offset:offset + 400]
            marks = _sql_placeholders(dbms, len(chunk))
            rows = await db.query(
                f'SELECT m.{q_sid} AS session_id, m.{q_seq} AS seq, m.{q_payload} AS payload '
                f'FROM {q_table} m '
                f'JOIN (SELECT {q_sid} AS sid, MAX({q_seq}) AS max_seq '
                f'FROM {q_table} WHERE {q_sid} IN ({marks}) GROUP BY {q_sid}) f '
                f'ON m.{q_sid} = f.sid AND m.{q_seq} = f.max_seq',
                tuple(chunk),
            )
            for row in rows or []:
                sid = str(row['session_id'])
                ts = _extract_ts(row.get('payload'))
                if ts:
                    out[sid] = ts
                elif int(row.get('seq') or 0) > 0:
                    need_scan.append(sid)
        for offset in range(0, len(need_scan), 400):
            chunk = need_scan[offset:offset + 400]
            marks = _sql_placeholders(dbms, len(chunk))
            rows = await db.query(
                f'SELECT {q_sid} AS session_id, {q_payload} AS payload '
                f'FROM {q_table} WHERE {q_sid} IN ({marks}) '
                f'ORDER BY {q_sid} ASC, {q_seq} DESC',
                tuple(chunk),
            )
            for row in rows or []:
                sid = str(row['session_id'])
                if sid in out:
                    continue
                ts = _extract_ts(row.get('payload'))
                if ts:
                    out[sid] = ts
        return out

    for sid in ids:
        rows = await SessionMessage.find_many({'session_id': sid}, sort='-seq')
        for row in rows:
            ts = _extract_ts(row.payload)
            if ts:
                out[sid] = ts
                break
    return out


async def count_for_session(session_id: str) -> int:
    """Count stored rows for ``session_id`` in ``session_messages``."""
    if not await ensure_table():
        return 0
    return await SessionMessage.count({'session_id': str(session_id)})


async def delete_for_session(session_id: str) -> int:
    """Remove all ``session_messages`` rows belonging to ``session_id``."""
    try:
        if not await ensure_table():
            return 0
        return await SessionMessage.delete_many({'session_id': str(session_id)})
    except Exception:
        logger.debug('Could not delete session_messages for %s', session_id, exc_info=True)
        return 0
