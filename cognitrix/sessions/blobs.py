"""Storage compaction and blob externalization for persisted chat transcripts.

Eliminates two major sources of SQLite / synclog bloat without changing the
in-memory or API shape expected by models, tests, and the UI:

1. Tool-result double storage: ``role == 'tool'`` entries hold the tool text in
   both ``content`` and ``outcome.text``. On persistence, ``outcome.text`` is
   omitted whenever it duplicates ``content`` (or is the untruncated prefix of
   a truncated ``content``), and restored from ``content`` on read hydration.
2. Inline base64 screenshots/images: large ``data:image/...;base64,...`` URIs
   in ``screenshot`` / ``image`` entries are written once to content-addressed
   files under ``<workdir>/chat-blobs/<sha[:2]>/<sha>.<ext>`` and stored in the
   database as compact ``blob:sha256:<hex>:<mime>`` references, resolved lazily
   only when formatting multimodal model requests.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger('cognitrix.log')

BLOB_DIR_NAME = 'chat-blobs'
MIN_EXTERNALIZE_CHARS = 4096
DEFAULT_BLOB_RETENTION_SECONDS = 30 * 24 * 3600
DEFAULT_BLOB_MIN_AGE_SECONDS = 3600.0

_TRUNCATED_MARKER = '\n[truncated '

_DATA_IMAGE_URI_RE = re.compile(
    r'^data:(image/[a-z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)$',
    re.IGNORECASE,
)
_BLOB_REF_RE = re.compile(r'^blob:sha256:([0-9a-f]{64}):(image/[a-z0-9.+-]+)$')
_BLOB_REF_SEARCH_RE = re.compile(r'blob:sha256:([0-9a-f]{64}):image/[a-z0-9.+-]+')
_BLOB_FILENAME_RE = re.compile(r'^([0-9a-f]{64})\.[a-z0-9]+$')

_MIME_TO_EXT: dict[str, str] = {
    'image/png': 'png',
    'image/jpeg': 'jpg',
    'image/jpg': 'jpg',
    'image/webp': 'webp',
    'image/gif': 'gif',
}


def blob_root() -> Path:
    """Directory under the current Cognitrix workdir holding externalized chat blobs."""
    from cognitrix.config import settings

    return Path(settings.workdir) / BLOB_DIR_NAME


def is_blob_ref(value: Any) -> bool:
    """True when ``value`` is a well-formed content-addressed chat blob reference."""
    return isinstance(value, str) and bool(_BLOB_REF_RE.match(value))


def _blob_path(digest: str, mime: str) -> Path | None:
    ext = _MIME_TO_EXT.get(mime.lower(), 'bin')
    root = blob_root().resolve()
    candidate = (root / digest[:2] / f'{digest}.{ext}').resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate


def externalize_data_uri(value: Any, *, min_chars: int = MIN_EXTERNALIZE_CHARS) -> Any:
    """Write a large ``data:image/...;base64,...`` URI to content-addressed disk
    storage and return ``blob:sha256:<hex>:<mime>``.

    Small URIs (below ``min_chars``), non-image strings, existing blob refs,
    and unreadable/unwritable environments leave ``value`` untouched.
    """
    if not isinstance(value, str) or len(value) < min_chars or not value.startswith('data:'):
        return value
    match = _DATA_IMAGE_URI_RE.match(value)
    if not match:
        return value
    mime = match.group(1).lower()
    raw_b64 = ''.join(match.group(2).split())
    try:
        payload = base64.b64decode(raw_b64, validate=False)
    except (ValueError, binascii.Error):
        return value
    if not payload:
        return value
    digest = hashlib.sha256(payload).hexdigest()
    target = _blob_path(digest, mime)
    if target is None:
        return value
    if not target.is_file():
        tmp_path: str | None = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(dir=target.parent, prefix='.blob.', suffix='.tmp')
            try:
                with os.fdopen(fd, 'wb') as fh:
                    fh.write(payload)
                os.replace(tmp_path, target)
                tmp_path = None
            finally:
                if tmp_path is not None:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
        except OSError:
            logger.debug('Could not externalize chat image blob %s', digest[:12], exc_info=True)
            return value
    else:
        try:
            os.utime(target, None)
        except OSError:
            logger.debug('Could not refresh chat image blob mtime %s', digest[:12], exc_info=True)
    return f'blob:sha256:{digest}:{mime}'


def resolve_blob_uri(value: Any) -> str | None:
    """Resolve a ``blob:sha256:<hex>:<mime>`` ref back to a ``data:`` URI, or None."""
    if not isinstance(value, str):
        return None
    match = _BLOB_REF_RE.match(value)
    if not match:
        return None
    digest, mime = match.group(1), match.group(2).lower()
    target = _blob_path(digest, mime)
    if target is None or not target.is_file():
        logger.warning(
            'Missing chat image blob %s (%s); falling back to placeholder',
            digest[:12],
            mime,
        )
        return None
    try:
        payload = target.read_bytes()
    except OSError:
        logger.warning('Could not read chat image blob %s (%s); falling back', digest[:12], mime, exc_info=True)
        return None
    if not payload:
        logger.warning('Empty chat image blob %s (%s); falling back', digest[:12], mime)
        return None
    encoded = base64.b64encode(payload).decode('ascii')
    return f'data:{mime};base64,{encoded}'


def _cap_distinct_outcome_text(text: str) -> str:
    """Ensure a distinct ``outcome.text`` cannot bypass the configured tool-result cap."""
    from cognitrix.agents.base import _truncate_tool_result

    return _truncate_tool_result(text)


def _outcome_text_matches_content(content: str, text: str) -> bool:
    if text == content:
        return True
    if _TRUNCATED_MARKER in content:
        prefix = content.split(_TRUNCATED_MARKER, 1)[0]
        if prefix and text.startswith(prefix) and len(text) >= len(prefix):
            return True
    return False


def compact_entry_for_storage(
    entry: Any,
    *,
    min_blob_chars: int = MIN_EXTERNALIZE_CHARS,
) -> Any:
    """Return a storage-compacted copy of one chat entry (never mutates ``entry``)."""
    if not isinstance(entry, dict):
        return entry

    role = str(entry.get('role') or '').lower()
    msg_type = str(entry.get('type') or '').lower()

    if role == 'tool':
        outcome = entry.get('outcome')
        content = entry.get('content')
        if isinstance(outcome, dict) and 'text' in outcome and isinstance(outcome.get('text'), str):
            text = outcome['text']
            if isinstance(content, str) and _outcome_text_matches_content(content, text):
                new_outcome = {k: v for k, v in outcome.items() if k != 'text'}
                return {**entry, 'outcome': new_outcome}
            capped = _cap_distinct_outcome_text(text)
            if capped != text:
                return {**entry, 'outcome': {**outcome, 'text': capped}}
        return entry

    if msg_type in ('screenshot', 'image'):
        content = entry.get('content')
        if isinstance(content, str) and len(content) >= min_blob_chars and content.startswith('data:'):
            ref = externalize_data_uri(content, min_chars=min_blob_chars)
            if ref != content:
                return {**entry, 'content': ref}

    return entry


def hydrate_entry(entry: Any) -> Any:
    """Restore storage-omitted ``outcome.text`` on read (never mutates ``entry``).

    Blob refs in ``screenshot`` / ``image`` entries stay compact until a
    multimodal model request resolves them lazily.
    """
    if not isinstance(entry, dict):
        return entry
    if str(entry.get('role') or '').lower() == 'tool':
        outcome = entry.get('outcome')
        content = entry.get('content')
        if isinstance(outcome, dict) and 'text' not in outcome and isinstance(content, str):
            return {**entry, 'outcome': {**outcome, 'text': content}}
    return entry


def compact_chat_for_storage(
    chat: Any,
    *,
    min_blob_chars: int = MIN_EXTERNALIZE_CHARS,
) -> list[dict[str, Any]]:
    """Compact every entry in a chat transcript for SQLite / synclog persistence."""
    if not isinstance(chat, list):
        return []
    return [compact_entry_for_storage(entry, min_blob_chars=min_blob_chars) for entry in chat]


def hydrate_chat(chat: Any) -> list[dict[str, Any]]:
    """Hydrate every entry in a loaded chat transcript."""
    if not isinstance(chat, list):
        return []
    return [hydrate_entry(entry) for entry in chat]


def prune_chat_blobs(
    *,
    referenced_digests: set[str] | frozenset[str] | None = None,
    max_age_seconds: float | None = DEFAULT_BLOB_RETENTION_SECONDS,
    min_age_seconds: float = DEFAULT_BLOB_MIN_AGE_SECONDS,
    max_scan: int = 1000,
    max_delete: int = 200,
    now: float | None = None,
) -> dict[str, int]:
    """Bounded cleanup of unreferenced ``chat-blobs`` files on disk.

    Enforces ``min_age_seconds`` so blobs written or reused in-flight before
    their referencing DB transaction commits are never removed. Blobs still
    referenced by any chat are never deleted regardless of age, and when
    ``referenced_digests`` is ``None`` (e.g. non-SQLite databases where the
    reference scan is unavailable), blob deletion is skipped rather than
    deleting blindly by age. ``max_age_seconds`` is accepted for API
    compatibility only.
    """
    del max_age_seconds
    root = blob_root()
    if not root.is_dir():
        return {'scanned': 0, 'deleted': 0, 'bytes_freed': 0}

    scan_cap = max(1, int(max_scan))
    delete_cap = max(1, int(max_delete))
    min_age = max(0.0, float(min_age_seconds))
    current = time.time() if now is None else float(now)

    scanned = 0
    deleted = 0
    bytes_freed = 0
    touched_dirs: set[Path] = set()

    for dirpath, _dirnames, filenames in os.walk(root):
        parent = Path(dirpath)
        for name in filenames:
            if scanned >= scan_cap or deleted >= delete_cap:
                break
            path = parent / name
            scanned += 1
            try:
                st = path.stat()
            except OSError:
                continue
            age = max(0.0, current - st.st_mtime)
            if age < min_age:
                continue
            should_delete = False
            if name.startswith('.blob.') and name.endswith('.tmp'):
                should_delete = True
            elif referenced_digests is not None:
                match = _BLOB_FILENAME_RE.match(name)
                if match and match.group(1) not in referenced_digests:
                    should_delete = True
            if should_delete:
                try:
                    path.unlink()
                    deleted += 1
                    bytes_freed += int(st.st_size)
                    if parent != root:
                        touched_dirs.add(parent)
                except OSError:
                    logger.debug('Could not delete chat blob %s', path, exc_info=True)
        if scanned >= scan_cap or deleted >= delete_cap:
            break

    for sub in touched_dirs:
        try:
            sub.rmdir()
        except OSError:
            pass

    return {'scanned': scanned, 'deleted': deleted, 'bytes_freed': bytes_freed}


async def collect_referenced_chat_blob_digests() -> set[str] | None:
    """Return every SHA-256 digest currently referenced by ``session_messages``
    or inline ``sessions.chat``, or ``None`` if the database cannot be inspected."""
    try:
        from odbms import DBMS

        db = DBMS.Database
    except Exception:
        return None
    if db is None:
        return None

    digests: set[str] = set()
    dbms = getattr(db, 'dbms', '')
    try:
        if dbms == 'sqlite':
            tables = {
                str(r.get('name') or '')
                for r in (await db.query("SELECT name FROM sqlite_master WHERE type='table'") or [])
                if isinstance(r, dict)
            }
            if 'session_messages' in tables:
                rows = await db.query(
                    "SELECT payload FROM session_messages WHERE payload LIKE '%blob:sha256:%'"
                ) or []
                for row in rows:
                    val = row.get('payload') if isinstance(row, dict) else None
                    if isinstance(val, str):
                        digests.update(_BLOB_REF_SEARCH_RE.findall(val))
            if 'sessions' in tables:
                rows = await db.query(
                    "SELECT chat FROM sessions WHERE chat LIKE '%blob:sha256:%'"
                ) or []
                for row in rows:
                    val = row.get('chat') if isinstance(row, dict) else None
                    if isinstance(val, str):
                        digests.update(_BLOB_REF_SEARCH_RE.findall(val))
            return digests
        # Non-SQLite fallback: unable to do an inexpensive LIKE scan safely ->
        # skip blob deletion rather than pruning blindly by age.
        return None
    except Exception:
        logger.debug('Could not scan referenced chat blob digests', exc_info=True)
        return None


async def prune_unreferenced_chat_blobs(
    *,
    max_age_seconds: float | None = DEFAULT_BLOB_RETENTION_SECONDS,
    min_age_seconds: float = DEFAULT_BLOB_MIN_AGE_SECONDS,
    max_scan: int = 1000,
    max_delete: int = 200,
) -> dict[str, int]:
    """Collect active DB references and run bounded ``chat-blobs`` cleanup off the event loop."""
    import asyncio

    referenced = await collect_referenced_chat_blob_digests()
    return await asyncio.to_thread(
        prune_chat_blobs,
        referenced_digests=referenced,
        max_age_seconds=max_age_seconds,
        min_age_seconds=min_age_seconds,
        max_scan=max_scan,
        max_delete=max_delete,
    )
