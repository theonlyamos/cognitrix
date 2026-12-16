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

import hashlib
import json
import logging
import weakref
from typing import Any

from pydantic import Field, field_validator

from cognitrix.db import Model

logger = logging.getLogger('cognitrix.log')

DEFAULT_PAGE_LIMIT = 50
MAX_PAGE_LIMIT = 500
INDEX_NAME = 'ux_session_messages_session_seq'

# Databases where we have already ensured the session_messages table and index
# in this process. WeakSet avoids holding closed DB handles and prevents id()
# reuse collisions across tests.
_ENSURED_DBS: weakref.WeakSet[Any] = weakref.WeakSet()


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
    try:
        await SessionMessage.create_table_async()
        dbms = getattr(database, 'dbms', '')
        if dbms in ('sqlite', 'postgresql'):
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
    try:
        _ENSURED_DBS.add(database)
    except TypeError:
        pass
    return True


def _common_prefix_len(existing: list[dict[str, Any]], new_digests: list[str]) -> int:
    """Count how many leading rows in ``existing`` (sorted by seq ASC) form a
    contiguous 0..K-1 prefix with digests matching ``new_digests``."""
    common = 0
    for idx, row in enumerate(existing):
        if int(row.get('seq') if row.get('seq') is not None else -1) != idx:
            break
        if idx >= len(new_digests):
            break
        if str(row.get('digest') or '') != new_digests[idx]:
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
      untouched.
    - Mid-history edit / compaction fold: inside a transaction, deletes rows
      with ``seq >= common`` and inserts ``common .. N-1``.
    - Clear (empty list): deletes all rows for ``session_id``.

    Returns the list of entry digests corresponding to ``chat``.
    """
    sid = str(session_id)
    entries = list(chat or [])
    new_digests = [entry_digest(entry) for entry in entries]
    if not await ensure_table():
        return new_digests

    existing = await SessionMessage.find_columns(
        {'session_id': sid},
        columns=('seq', 'digest'),
        sort='seq',
    )

    if not entries:
        if existing:
            await SessionMessage.delete_many({'session_id': sid})
        return []

    common = _common_prefix_len(existing, new_digests)

    # Exact match: every existing row matches in order and length.
    if common == len(existing) == len(entries):
        return new_digests

    # Pure append: existing rows 0..common-1 are unchanged; insert only new rows.
    if common == len(existing) and len(entries) > common:
        rows = [_build_row(sid, seq, entries[seq], new_digests[seq]) for seq in range(common, len(entries))]
        await SessionMessage.insert_many(rows)
        return new_digests

    # Destructive mutation (rewind, edit, fold, or out-of-order repair):
    # replace only from ``common`` onwards inside a transaction.
    db = SessionMessage._db()
    async with db.transaction():
        if common == 0:
            await SessionMessage.delete_many({'session_id': sid})
        else:
            await SessionMessage.delete_many({'session_id': sid, 'seq': {'$gte': common}})
        if common < len(entries):
            rows = [_build_row(sid, seq, entries[seq], new_digests[seq]) for seq in range(common, len(entries))]
            await SessionMessage.insert_many(rows)
    return new_digests


async def load_messages(
    session_id: str,
    *,
    fallback_chat: list[dict[str, Any]] | None = None,
    backfill: bool = True,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Load the full ordered chat transcript for ``session_id``.

    If ``fallback_chat`` is non-empty (legacy session or device-synced inline
    ``sessions.chat``), it is authoritative and is lazily backfilled into
    ``session_messages`` when ``backfill=True``.
    """
    sid = str(session_id)
    if isinstance(fallback_chat, list) and len(fallback_chat) > 0:
        entries = list(fallback_chat)
        digests = [entry_digest(entry) for entry in entries]
        if backfill:
            try:
                await sync_messages(sid, entries)
            except Exception:
                logger.debug('Could not backfill session_messages for %s', sid, exc_info=True)
        return entries, digests

    if not await ensure_table():
        return [], []

    rows = await SessionMessage.find_many({'session_id': sid}, sort='seq')
    entries = [row.payload for row in rows]
    digests = [row.digest or entry_digest(row.payload) for row in rows]
    return entries, digests


def _slice_fallback(
    chat: list[dict[str, Any]],
    *,
    limit: int,
    before: int | None,
) -> dict[str, Any]:
    total = len(chat)
    if total == 0:
        return {
            'messages': [],
            'total': 0,
            'has_more': False,
            'next_before': None,
            'start_index': 0,
            'prior_turns': 0,
        }
    end = total if before is None else max(0, min(total, before))
    start = max(0, end - limit)
    messages = list(chat[start:end])
    has_more = start > 0 and len(messages) > 0
    prior_turns = sum(1 for entry in chat[:start] if is_user_turn_entry(entry)) if start > 0 else 0
    return {
        'messages': messages,
        'total': total,
        'has_more': has_more,
        'next_before': start if has_more else None,
        'start_index': start if messages else 0,
        'prior_turns': prior_turns,
    }


async def paginate_messages(
    session_id: str,
    *,
    limit: int = DEFAULT_PAGE_LIMIT,
    before: int | None = None,
    fallback_chat: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return one page of chat entries ending before ``before`` (or at the
    latest entry when ``before`` is None), in chronological order.

    Queries only the requested slice from ``session_messages`` without loading
    earlier messages. Legacy sessions whose entries only live in
    ``fallback_chat`` are lazily backfilled before slicing.
    """
    if isinstance(limit, bool) or limit < 1 or limit > MAX_PAGE_LIMIT:
        raise ValueError(f'limit must be between 1 and {MAX_PAGE_LIMIT}')
    if before is not None and (isinstance(before, bool) or before < 0):
        raise ValueError('before must be >= 0')

    sid = str(session_id)
    has_fallback = isinstance(fallback_chat, list) and len(fallback_chat) > 0
    if has_fallback:
        try:
            await sync_messages(sid, fallback_chat)
        except Exception:
            logger.debug('Could not backfill legacy chat %s during paginate', sid, exc_info=True)
            return _slice_fallback(list(fallback_chat), limit=limit, before=before)

    if not await ensure_table():
        return _slice_fallback(list(fallback_chat or []), limit=limit, before=before)

    total = await SessionMessage.count({'session_id': sid})
    if total == 0:
        if has_fallback:
            return _slice_fallback(list(fallback_chat), limit=limit, before=before)
        return {
            'messages': [],
            'total': 0,
            'has_more': False,
            'next_before': None,
            'start_index': 0,
            'prior_turns': 0,
        }

    if before is not None and before <= 0:
        return {
            'messages': [],
            'total': total,
            'has_more': False,
            'next_before': None,
            'start_index': 0,
            'prior_turns': 0,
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
        }

    start_index = int(rows[0].seq)
    next_before = start_index if has_more else None
    prior_turns = (
        await SessionMessage.count({'session_id': sid, 'seq': {'$lt': start_index}, 'is_user_turn': True})
        if start_index > 0
        else 0
    )
    return {
        'messages': [row.payload for row in rows],
        'total': total,
        'has_more': has_more,
        'next_before': next_before,
        'start_index': start_index,
        'prior_turns': prior_turns,
    }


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
