"""Resumable chunked streaming uploads for large attachments over localhost or Tailscale.

When the backend is reachable directly on localhost or over a Tailscale address
(either the Tailscale Serve private door or a direct Tailscale CGNAT/ULA peer),
the browser streams large files as raw binary chunks with per-chunk and whole-file
SHA-256 verification instead of sending large multipart or base64 payloads.

Uploads are written to private temporary directories under
``<workdir>/staging/chunked-uploads`` at exact byte offsets (supporting
out-of-order delivery and chunk-level resume), verified on completion, and then
atomically claimed once by a chat turn and handed into ``cognitrix.media.staging``.
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import shutil
import threading
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import HTTPException, Request

from cognitrix.config import settings
from cognitrix.tailscale import doors

logger = logging.getLogger('cognitrix.log')

DEFAULT_CHUNK_BYTES = 1 * 1024 * 1024
MAX_CHUNK_BYTES = 4 * 1024 * 1024
STREAMING_THRESHOLD_BYTES = 2 * 1024 * 1024
MAX_STREAMED_FILE_BYTES = 100 * 1024 * 1024
MAX_STREAMED_TOTAL_BYTES = 100 * 1024 * 1024
MAX_STREAMED_FILES = 20
MAX_ACTIVE_SESSIONS_PER_USER = 20
MAX_ACTIVE_SESSIONS_GLOBAL = 128
MAX_ACTIVE_BYTES_PER_USER = 2 * MAX_STREAMED_TOTAL_BYTES
MIN_FREE_DISK_BYTES = 32 * 1024 * 1024
UPLOAD_SESSION_TTL_SECONDS = 3600.0
_HASH_READ_BYTES = 1024 * 1024

_HEX_32 = re.compile(r'^[0-9a-f]{32}\Z')
_HEX_64 = re.compile(r'^[0-9a-f]{64}\Z')
_TAILSCALE_IPV4 = ipaddress.ip_network('100.64.0.0/10')
_TAILSCALE_IPV6 = ipaddress.ip_network('fd7a:115c:a1e0::/48')
_PROXY_HEADERS = (
    'x-forwarded-for',
    'forwarded',
    'fly-client-ip',
    'x-real-ip',
    'cf-connecting-ip',
    'true-client-ip',
)

_REGISTRY_LOCK = threading.RLock()
_SESSIONS: dict[str, ChunkedUploadSession] = {}


def _uploads_root() -> Path:
    return Path(os.path.abspath(os.fspath((settings.workdir / 'staging' / 'chunked-uploads').resolve())))


def _safe_filename(value: Any) -> str:
    name = str(value or 'file').replace('\\', '/').split('/')[-1]
    name = ''.join(char for char in name if char >= ' ' and char != '\x7f').strip()
    if name in {'', '.', '..'}:
        return 'file'
    if len(name) <= 255:
        return name
    suffix = Path(name).suffix
    if suffix and len(suffix) <= 32:
        return f'{name[:-len(suffix)][:255 - len(suffix)]}{suffix}'
    return name[:255]


def _declared_mime(value: Any) -> str:
    mime = str(value or 'application/octet-stream').strip()
    return (mime or 'application/octet-stream')[:255]


def _normalize_sha256(value: str | None, *, field_name: str = 'sha256') -> str | None:
    if value is None:
        return None
    cleaned = value.strip().lower()
    if not cleaned:
        return None
    if not _HEX_64.fullmatch(cleaned):
        raise HTTPException(status_code=400, detail=f'Invalid {field_name} digest.')
    return cleaned


def _classify_peer_host(host: str) -> tuple[str, bool]:
    cleaned = (host or '').strip().strip('[]').lower()
    if not cleaned:
        return 'remote', False
    if cleaned == 'localhost':
        return 'localhost', True
    if '%' in cleaned:
        cleaned = cleaned.split('%', 1)[0]
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return 'remote', False
    mapped = getattr(ip, 'ipv4_mapped', None)
    if mapped is not None:
        ip = mapped
    if ip.is_loopback:
        return 'localhost', True
    if (ip.version == 4 and ip in _TAILSCALE_IPV4) or (ip.version == 6 and ip in _TAILSCALE_IPV6):
        return 'tailscale', True
    return 'remote', False


def upload_transport(request: Request) -> tuple[str, bool]:
    """Return ``(transport, chunked_supported)`` for ``request``.

    Only direct loopback connections and Tailscale connections (the Tailscale
    Serve private door or a direct Tailscale peer IP with no proxy forwarding
    headers) qualify for large streamed uploads. Public Tailscale Funnel and
    proxied remote requests return ``('remote', False)``.
    """
    door = doors.door_of(request)
    if door == doors.TAILNET:
        return 'tailscale', True
    if door == doors.PUBLIC:
        return 'remote', False
    headers = getattr(request, 'headers', {}) or {}
    if any(headers.get(name) for name in _PROXY_HEADERS):
        return 'remote', False
    client = getattr(request, 'client', None)
    host = getattr(client, 'host', '') if client is not None else ''
    return _classify_peer_host(str(host or ''))


@dataclass
class ChunkedUploadSession:
    upload_id: str
    user_key: str
    filename: str
    mime_type: str
    total_bytes: int
    chunk_size: int
    total_chunks: int
    session_dir: Path
    payload_path: Path
    created_at: float
    expires_at: float
    expected_sha256: str | None = None
    verified_sha256: str | None = None
    status: str = 'uploading'  # uploading | completed | claimed | deleted
    received_chunks: dict[int, tuple[int, str]] = field(default_factory=dict)
    _lock: asyncio.Lock | None = field(default=None, init=False, repr=False)
    _lock_loop: asyncio.AbstractEventLoop | None = field(default=None, init=False, repr=False)

    def lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    @property
    def received_bytes(self) -> int:
        return sum(size for size, _digest in self.received_chunks.values())

    def expected_chunk_size(self, chunk_index: int) -> int:
        if chunk_index < 0 or chunk_index >= self.total_chunks:
            raise HTTPException(status_code=400, detail=f'Chunk index {chunk_index} is out of range.')
        if chunk_index < self.total_chunks - 1:
            return self.chunk_size
        return self.total_bytes - chunk_index * self.chunk_size

    def missing_chunks(self) -> list[int]:
        return [i for i in range(self.total_chunks) if i not in self.received_chunks]

    def summary(self) -> dict[str, Any]:
        return {
            'upload_id': self.upload_id,
            'filename': self.filename,
            'mime_type': self.mime_type,
            'total_bytes': self.total_bytes,
            'chunk_size': self.chunk_size,
            'total_chunks': self.total_chunks,
            'received_chunks': sorted(self.received_chunks),
            'received_bytes': self.received_bytes,
            'status': self.status,
            'sha256': self.verified_sha256,
            'expires_at': datetime.fromtimestamp(self.expires_at, tz=UTC).isoformat(),
        }


def _create_session_files(session_dir: Path, payload_path: Path, meta: dict[str, Any]) -> None:
    root = session_dir.parent
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    session_dir.mkdir(mode=0o700, exist_ok=False)
    fd = os.open(payload_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    os.close(fd)
    meta_path = session_dir / 'meta.json'
    meta_fd = os.open(meta_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(meta_fd, 'w', encoding='utf-8') as out:
        json.dump(meta, out, sort_keys=True)


def _write_at_offset(payload_path: Path, offset: int, data: bytes) -> None:
    with payload_path.open('r+b') as fh:
        fh.seek(offset)
        fh.write(data)
        fh.flush()


def _hash_and_measure_file(payload_path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    total = 0
    with payload_path.open('rb') as fh:
        while True:
            block = fh.read(_HASH_READ_BYTES)
            if not block:
                break
            total += len(block)
            digest.update(block)
    return total, digest.hexdigest()


def _remove_session_dir(session_dir: Path) -> None:
    root = _uploads_root()
    resolved = Path(os.path.abspath(os.fspath(session_dir)))
    if resolved.parent != root:
        return
    shutil.rmtree(resolved, ignore_errors=True)


def _sweep_stale_dirs(now: float) -> int:
    root = _uploads_root()
    if not root.is_dir():
        return 0
    with _REGISTRY_LOCK:
        active_names = {s.session_dir.name for s in _SESSIONS.values()}
    removed = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if entry.name in active_names or not entry.is_dir():
            continue
        expired = False
        meta_path = entry / 'meta.json'
        try:
            meta = json.loads(meta_path.read_text(encoding='utf-8'))
            expires_at = float(meta.get('expires_at', 0))
            expired = expires_at <= now
        except (OSError, ValueError, TypeError):
            try:
                expired = (now - entry.stat().st_mtime) > UPLOAD_SESSION_TTL_SECONDS
            except OSError:
                expired = False
        if expired:
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
    return removed


def _user_active_usage(user_key: str) -> tuple[int, int]:
    """Return ``(session_count, total_reserved_bytes)`` for ``user_key`` (caller holds _REGISTRY_LOCK)."""
    count = 0
    reserved = 0
    for session in _SESSIONS.values():
        if session.user_key == user_key and session.status not in {'claimed', 'deleted'}:
            count += 1
            reserved += session.total_bytes
    return count, reserved


def _committed_unwritten_bytes() -> int:
    """Return committed-but-unwritten bytes across active sessions (caller holds _REGISTRY_LOCK)."""
    return sum(
        max(0, s.total_bytes - s.received_bytes)
        for s in _SESSIONS.values()
        if s.status != 'deleted'
    )


def _check_free_disk_space(root: Path, required_bytes: int) -> None:
    probe = root
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
    except OSError as exc:
        raise HTTPException(
            status_code=507,
            detail='Insufficient storage space for upload.',
        ) from exc
    if usage.free < required_bytes + MIN_FREE_DISK_BYTES:
        raise HTTPException(
            status_code=507,
            detail='Insufficient storage space for upload.',
        )


async def sweep_stale_chunked_uploads(now: float | None = None) -> int:
    """Remove expired chunked upload sessions and orphaned temp directories."""
    current = time.time() if now is None else now
    with _REGISTRY_LOCK:
        candidates = [
            session
            for session in _SESSIONS.values()
            if session.status not in {'claimed', 'deleted'} and session.expires_at <= current
        ]
    removed_sessions = 0
    for session in candidates:
        async with session.lock():
            should_remove = False
            with _REGISTRY_LOCK:
                if (
                    _SESSIONS.get(session.upload_id) is session
                    and session.status not in {'claimed', 'deleted'}
                    and session.expires_at <= current
                ):
                    session.status = 'deleted'
                    _SESSIONS.pop(session.upload_id, None)
                    should_remove = True
            if should_remove:
                await asyncio.to_thread(_remove_session_dir, session.session_dir)
                removed_sessions += 1
    disk_removed = await asyncio.to_thread(_sweep_stale_dirs, current)
    return removed_sessions + disk_removed


def _register_session_or_reject(session: ChunkedUploadSession, *, root: Path) -> HTTPException | None:
    """Atomically re-check quotas and free disk space under ``_REGISTRY_LOCK`` before registering."""
    with _REGISTRY_LOCK:
        user_count, user_bytes = _user_active_usage(session.user_key)
        if len(_SESSIONS) >= MAX_ACTIVE_SESSIONS_GLOBAL:
            return HTTPException(status_code=503, detail='Too many active uploads. Try again shortly.')
        if user_count >= MAX_ACTIVE_SESSIONS_PER_USER:
            return HTTPException(
                status_code=429, detail='Too many uploads in progress. Finish or cancel one first.'
            )
        if user_bytes + session.total_bytes > MAX_ACTIVE_BYTES_PER_USER:
            return HTTPException(
                status_code=429,
                detail='Active upload byte budget exceeded. Finish or cancel an upload first.',
            )
        try:
            _check_free_disk_space(root, session.total_bytes + _committed_unwritten_bytes())
        except HTTPException as exc:
            return exc
        _SESSIONS[session.upload_id] = session
        return None


async def create_session(
    *,
    user_key: str,
    filename: str,
    mime_type: str = 'application/octet-stream',
    total_bytes: int,
    chunk_size: int | None = None,
    expected_sha256: str | None = None,
) -> ChunkedUploadSession:
    """Open a new bounded, resumable chunked upload session."""
    await sweep_stale_chunked_uploads()

    if isinstance(total_bytes, bool) or not isinstance(total_bytes, int) or total_bytes < 0:
        raise HTTPException(status_code=400, detail='Invalid total_bytes.')
    if total_bytes > MAX_STREAMED_FILE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f'Attachment exceeds the {MAX_STREAMED_FILE_BYTES // (1024 * 1024)} MB streamed upload limit.',
        )
    chosen_chunk = DEFAULT_CHUNK_BYTES if chunk_size is None else chunk_size
    if isinstance(chosen_chunk, bool) or not isinstance(chosen_chunk, int) or chosen_chunk < 1:
        raise HTTPException(status_code=400, detail='Invalid chunk_size.')
    if chosen_chunk > MAX_CHUNK_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f'Chunk size exceeds the {MAX_CHUNK_BYTES // (1024 * 1024)} MB maximum.',
        )
    normalized_sha = _normalize_sha256(expected_sha256)

    with _REGISTRY_LOCK:
        if len(_SESSIONS) >= MAX_ACTIVE_SESSIONS_GLOBAL:
            raise HTTPException(status_code=503, detail='Too many active uploads. Try again shortly.')
        user_count, user_bytes = _user_active_usage(user_key)
        if user_count >= MAX_ACTIVE_SESSIONS_PER_USER:
            raise HTTPException(status_code=429, detail='Too many uploads in progress. Finish or cancel one first.')
        if user_bytes + total_bytes > MAX_ACTIVE_BYTES_PER_USER:
            raise HTTPException(
                status_code=429,
                detail='Active upload byte budget exceeded. Finish or cancel an upload first.',
            )
        committed_bytes = _committed_unwritten_bytes()

    root = _uploads_root()
    await asyncio.to_thread(_check_free_disk_space, root, total_bytes + committed_bytes)

    upload_id = uuid4().hex
    session_dir = root / f'u_{upload_id}'
    payload_path = session_dir / 'payload.bin'
    now = time.time()
    expires_at = now + UPLOAD_SESSION_TTL_SECONDS
    total_chunks = math.ceil(total_bytes / chosen_chunk) if total_bytes > 0 else 0

    meta = {
        'created_at': now,
        'expires_at': expires_at,
        'total_bytes': total_bytes,
        'chunk_size': chosen_chunk,
    }
    try:
        await asyncio.to_thread(_create_session_files, session_dir, payload_path, meta)
    except OSError as exc:
        await asyncio.to_thread(_remove_session_dir, session_dir)
        logger.warning('Could not create upload session files for %s: %s', upload_id, exc)
        raise HTTPException(
            status_code=507,
            detail='Insufficient storage space for upload.',
        ) from exc

    session = ChunkedUploadSession(
        upload_id=upload_id,
        user_key=user_key,
        filename=_safe_filename(filename),
        mime_type=_declared_mime(mime_type),
        total_bytes=total_bytes,
        chunk_size=chosen_chunk,
        total_chunks=total_chunks,
        session_dir=session_dir,
        payload_path=payload_path,
        created_at=now,
        expires_at=expires_at,
        expected_sha256=normalized_sha,
    )
    rejection = await asyncio.to_thread(_register_session_or_reject, session, root=root)
    if rejection is not None:
        await asyncio.to_thread(_remove_session_dir, session_dir)
        raise rejection
    return session


def get_session(upload_id: str, *, user_key: str) -> ChunkedUploadSession:
    """Return an active upload session owned by ``user_key``, or raise 404."""
    if not isinstance(upload_id, str) or not _HEX_32.fullmatch(upload_id):
        raise HTTPException(status_code=404, detail='Upload session not found.')
    with _REGISTRY_LOCK:
        session = _SESSIONS.get(upload_id)
        if session is None or session.user_key != user_key or session.status == 'deleted':
            raise HTTPException(status_code=404, detail='Upload session not found.')
        if session.status != 'claimed' and session.expires_at <= time.time():
            _SESSIONS.pop(upload_id, None)
            raise HTTPException(status_code=404, detail='Upload session expired.')
        return session


async def write_chunk(
    session: ChunkedUploadSession,
    *,
    chunk_index: int,
    stream: AsyncIterator[bytes],
    content_length: int | None = None,
    expected_chunk_sha256: str | None = None,
) -> dict[str, Any]:
    """Stream one binary chunk into ``session`` at its exact byte offset."""
    chunk_sha = _normalize_sha256(expected_chunk_sha256, field_name='X-Chunk-SHA256')

    with _REGISTRY_LOCK:
        if _SESSIONS.get(session.upload_id) is not session or session.status == 'deleted':
            raise HTTPException(status_code=404, detail='Upload session not found.')
        if session.status != 'uploading':
            raise HTTPException(status_code=409, detail='Upload session is already finalized.')
        if session.expires_at <= time.time():
            raise HTTPException(status_code=404, detail='Upload session expired.')

    expected_len = session.expected_chunk_size(chunk_index)
    if content_length is not None:
        if content_length < 0:
            raise HTTPException(status_code=400, detail='Invalid Content-Length.')
        if content_length > MAX_CHUNK_BYTES or (
            content_length > expected_len
            and chunk_index * session.chunk_size + content_length > MAX_STREAMED_FILE_BYTES
        ):
            raise HTTPException(status_code=413, detail='Chunk exceeds the size limit.')
        if content_length != expected_len:
            raise HTTPException(
                status_code=400,
                detail=f'Chunk {chunk_index} must be {expected_len} bytes (got {content_length}).',
            )

    buf = bytearray()
    digest = hashlib.sha256()
    async for piece in stream:
        if not piece:
            continue
        new_len = len(buf) + len(piece)
        if new_len > MAX_CHUNK_BYTES or (
            chunk_index * session.chunk_size + new_len > MAX_STREAMED_FILE_BYTES
        ):
            raise HTTPException(status_code=413, detail='Chunk exceeds the size limit.')
        if new_len > expected_len:
            raise HTTPException(
                status_code=400,
                detail=f'Chunk {chunk_index} exceeded expected {expected_len} bytes.',
            )
        buf.extend(piece)
        digest.update(piece)

    if len(buf) != expected_len:
        raise HTTPException(
            status_code=400,
            detail=f'Chunk {chunk_index} must be {expected_len} bytes (got {len(buf)}).',
        )
    actual_sha = digest.hexdigest()
    if chunk_sha is not None and actual_sha != chunk_sha:
        raise HTTPException(status_code=422, detail='Chunk checksum mismatch.')

    offset = chunk_index * session.chunk_size
    data = bytes(buf)
    async with session.lock():
        with _REGISTRY_LOCK:
            if _SESSIONS.get(session.upload_id) is not session or session.status == 'deleted':
                raise HTTPException(status_code=404, detail='Upload session not found.')
            if session.status != 'uploading':
                raise HTTPException(status_code=409, detail='Upload session is already finalized.')
            if session.expires_at <= time.time():
                raise HTTPException(status_code=404, detail='Upload session expired.')
        try:
            await asyncio.to_thread(_write_at_offset, session.payload_path, offset, data)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail='Upload session not found.') from exc
        except OSError as exc:
            logger.warning('Chunk write failed for upload %s: %s', session.upload_id, exc)
            raise HTTPException(
                status_code=507,
                detail='Insufficient storage space for upload.',
            ) from exc
        with _REGISTRY_LOCK:
            if _SESSIONS.get(session.upload_id) is not session or session.status != 'uploading':
                raise HTTPException(status_code=404, detail='Upload session not found.')
            session.received_chunks[chunk_index] = (len(data), actual_sha)
            session.expires_at = time.time() + UPLOAD_SESSION_TTL_SECONDS
        return {
            'upload_id': session.upload_id,
            'chunk_index': chunk_index,
            'size_bytes': len(data),
            'sha256': actual_sha,
            'received_chunks': sorted(session.received_chunks),
            'received_bytes': session.received_bytes,
            'remaining_chunks': session.total_chunks - len(session.received_chunks),
        }


async def complete_session(
    session: ChunkedUploadSession,
    *,
    sha256: str | None = None,
) -> ChunkedUploadSession:
    """Verify chunk completeness and whole-file SHA-256, marking the upload ready."""
    body_sha = _normalize_sha256(sha256)

    async with session.lock():
        with _REGISTRY_LOCK:
            if _SESSIONS.get(session.upload_id) is not session or session.status == 'deleted':
                raise HTTPException(status_code=404, detail='Upload session not found.')
            if session.status == 'claimed':
                raise HTTPException(status_code=409, detail='Upload session has already been used.')
            if session.status == 'completed':
                if body_sha is not None and body_sha != session.verified_sha256:
                    raise HTTPException(status_code=422, detail='Upload checksum mismatch.')
                return session
            if session.expires_at <= time.time():
                raise HTTPException(status_code=404, detail='Upload session expired.')

        missing = session.missing_chunks()
        if missing:
            preview = ', '.join(str(i) for i in missing[:10])
            suffix = '…' if len(missing) > 10 else ''
            raise HTTPException(
                status_code=409,
                detail=f'Upload is incomplete; missing chunks: [{preview}{suffix}].',
            )

        if session.expected_sha256 and body_sha and session.expected_sha256 != body_sha:
            raise HTTPException(status_code=422, detail='Upload checksum mismatch.')
        expected = body_sha or session.expected_sha256
        if not expected:
            raise HTTPException(status_code=400, detail='SHA-256 checksum is required to complete upload.')

        try:
            actual_size, actual_sha = await asyncio.to_thread(_hash_and_measure_file, session.payload_path)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail='Upload session not found.') from exc
        if actual_size != session.total_bytes:
            raise HTTPException(
                status_code=409,
                detail='Uploaded file size does not match declared total_bytes.',
            )
        if actual_sha != expected:
            raise HTTPException(status_code=422, detail='Upload checksum mismatch.')

        with _REGISTRY_LOCK:
            if _SESSIONS.get(session.upload_id) is not session or session.status == 'deleted':
                raise HTTPException(status_code=404, detail='Upload session not found.')
            if session.status == 'claimed':
                raise HTTPException(status_code=409, detail='Upload session has already been used.')
            session.verified_sha256 = actual_sha
            session.status = 'completed'
            session.expires_at = time.time() + UPLOAD_SESSION_TTL_SECONDS
        return session


async def delete_session(upload_id: str, *, user_key: str) -> None:
    """Cancel and delete an upload session owned by ``user_key``."""
    session = get_session(upload_id, user_key=user_key)
    async with session.lock():
        with _REGISTRY_LOCK:
            current = _SESSIONS.get(upload_id)
            if current is not session or current.user_key != user_key or current.status == 'deleted':
                raise HTTPException(status_code=404, detail='Upload session not found.')
            if current.status == 'claimed':
                raise HTTPException(status_code=409, detail='Upload session is already in use.')
            current.status = 'deleted'
            _SESSIONS.pop(upload_id, None)
        await asyncio.to_thread(_remove_session_dir, session.session_dir)


def claim_completed_sessions(upload_ids: list[str], *, user_key: str) -> list[ChunkedUploadSession]:
    """Atomically claim completed upload sessions for one chat turn."""
    if not isinstance(upload_ids, list) or not upload_ids:
        raise HTTPException(status_code=400, detail='upload_ids must be a non-empty list.')
    if len(upload_ids) > MAX_STREAMED_FILES:
        raise HTTPException(status_code=413, detail='Too many attachments.')
    seen: set[str] = set()
    cleaned_ids: list[str] = []
    for raw in upload_ids:
        if not isinstance(raw, str) or not _HEX_32.fullmatch(raw):
            raise HTTPException(status_code=400, detail='Invalid upload_id.')
        if raw in seen:
            raise HTTPException(status_code=400, detail='Duplicate upload_id.')
        seen.add(raw)
        cleaned_ids.append(raw)

    now = time.time()
    with _REGISTRY_LOCK:
        claimed: list[ChunkedUploadSession] = []
        total_bytes = 0
        for upload_id in cleaned_ids:
            session = _SESSIONS.get(upload_id)
            if session is None or session.user_key != user_key:
                raise HTTPException(status_code=404, detail='Upload session not found.')
            if session.status != 'completed':
                raise HTTPException(status_code=409, detail='Upload session is not ready.')
            if session.expires_at <= now:
                _SESSIONS.pop(upload_id, None)
                raise HTTPException(status_code=404, detail='Upload session expired.')
            if session.total_bytes > MAX_STREAMED_FILE_BYTES:
                raise HTTPException(status_code=413, detail='Attachment exceeds the size limit.')
            total_bytes += session.total_bytes
            if total_bytes > MAX_STREAMED_TOTAL_BYTES:
                raise HTTPException(status_code=413, detail='Attachments exceed the total size limit.')
            claimed.append(session)
        for session in claimed:
            session.status = 'claimed'
        return claimed


async def discard_sessions(sessions: list[ChunkedUploadSession]) -> None:
    """Remove claimed sessions from memory and disk."""
    with _REGISTRY_LOCK:
        for session in sessions:
            session.status = 'deleted'
            _SESSIONS.pop(session.upload_id, None)
    for session in sessions:
        await asyncio.to_thread(_remove_session_dir, session.session_dir)


def clear_all_sessions_for_tests() -> None:
    """Reset the in-memory session table (tests only)."""
    with _REGISTRY_LOCK:
        _SESSIONS.clear()


__all__ = [
    'ChunkedUploadSession',
    'DEFAULT_CHUNK_BYTES',
    'MAX_ACTIVE_BYTES_PER_USER',
    'MAX_ACTIVE_SESSIONS_GLOBAL',
    'MAX_ACTIVE_SESSIONS_PER_USER',
    'MAX_CHUNK_BYTES',
    'MAX_STREAMED_FILES',
    'MAX_STREAMED_FILE_BYTES',
    'MAX_STREAMED_TOTAL_BYTES',
    'MIN_FREE_DISK_BYTES',
    'STREAMING_THRESHOLD_BYTES',
    'UPLOAD_SESSION_TTL_SECONDS',
    'claim_completed_sessions',
    'clear_all_sessions_for_tests',
    'complete_session',
    'create_session',
    'delete_session',
    'discard_sessions',
    'get_session',
    'sweep_stale_chunked_uploads',
    'upload_transport',
    'write_chunk',
]
