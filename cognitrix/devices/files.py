"""A chat's own files, fetched from the device of the group that has them.

Files don't sync. What they are does (a chat's pictures, the files its agents
made, see devices/tables.py), and the file itself is fetched the first time it
is opened on another device, then kept there like one made there:

- a chat's pictures (``Artifact``): from the device the chat runs on, else
  any device of the group that is online and has it;
- a file an agent made (``ProducedFile``): from the device it was made on
  (``made_on``), which gets it from its own sandbox or paired PC if need be.

Only a chat that syncs has its files served: never an incognito or public-link
chat's, nor a task run's (``Engine.row_syncs``). When another device deletes
one of these rows, or makes its file again, the copy kept here goes too
(``drop_copies``).

The bytes come back as events of a call (devices/calls.py), a piece at a time.
Pictures and files sent with a message that runs on another device go with
it the same way: the device running the turn fetches them from the sender
while the turn is being set up (``offer`` / ``receive_bytes``).
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import logging
import os
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

from cognitrix.devices.calls import CallError, op

logger = logging.getLogger('cognitrix.devices')

CHUNK = 512 * 1024
IDLE_S = 60  # a fetch gives up when the other device says nothing this long
MISS_S = 60  # a picture no device had isn't asked for again this soon

# Set while this device serves a file to another: it never asks a third one
# for it in turn.
_serving: contextvars.ContextVar[bool] = contextvars.ContextVar('cognitrix_device_file_serving', default=False)

# (artifact id, variant) -> when no device could send it.
_MISSES: dict[tuple[str, str], float] = {}


def _sync():
    from cognitrix.devices import turns

    return turns.sync()


def this_device() -> str:
    svc = _sync()
    return svc.home.identity().id if svc is not None else ''


def made_elsewhere(row: Any) -> str | None:
    """The other device of the group a produced file was made on, or None."""
    svc = _sync()
    made_on = str(getattr(row, 'made_on', '') or '')
    if svc is None or not made_on or made_on == svc.home.identity().id or _serving.get():
        return None
    return made_on


def is_elsewhere(row: Any) -> bool:
    """A produced file made on another device (it has no path here), whether or
    not that device can be reached now."""
    made_on = str(getattr(row, 'made_on', '') or '')
    return bool(made_on) and not getattr(row, 'path', '') and made_on != this_device()


async def _syncs(svc: Any, table: str, row_id: str) -> bool:
    return await asyncio.to_thread(svc.engine.row_syncs, table, row_id)


# -- moving bytes -------------------------------------------------------------


def _pieces_of(path: Path) -> Iterator[bytes]:
    with path.open('rb') as handle:
        while True:
            piece = handle.read(CHUNK)
            if not piece:
                return
            yield piece


async def _send_pieces(pieces: Iterator[bytes], send) -> dict[str, Any]:
    sent = 0
    try:
        while True:
            piece = await asyncio.to_thread(next, pieces, b'')
            if not piece:
                break
            sent += len(piece)
            await send({'d': base64.b64encode(piece).decode('ascii')})
    finally:
        close = getattr(pieces, 'close', None)
        if close is not None:
            await asyncio.to_thread(close)  # the file, when the receiver stopped the call
    return {'size': sent}


async def _send_file(path: Path, send, limit: int) -> dict[str, Any]:
    size = await asyncio.to_thread(lambda: path.stat().st_size)
    if size > limit:
        raise CallError('refused', 'That file is too big to send.')
    return await _send_pieces(_pieces_of(path), send)


send_file = _send_file


async def _send_bytes(data: bytes, send) -> dict[str, Any]:
    return await _send_pieces(iter([data[i:i + CHUNK] for i in range(0, len(data), CHUNK)]), send)


async def _pull(device: str, op_name: str, args: dict[str, Any], limit: int,
                write: Callable[[bytes], Awaitable[None]],
                on_piece: Callable[[], Awaitable[None]] | None = None,
                *, svc: Any = None) -> int:
    """Ask ``device`` for a file; each piece goes to ``write``. The size the
    sender reports must match what arrived. Raises ``CallError``."""
    svc = svc or _sync()
    if svc is None:
        raise CallError('offline', 'This device is no longer in a device group.')
    got = 0

    async def on_event(event: Any) -> None:
        nonlocal got
        data = event.get('d') if isinstance(event, dict) else None
        if not isinstance(data, str):
            return
        piece = base64.b64decode(data)
        got += len(piece)
        if got > limit:
            # Raising here cancels the call: the sender stops sending.
            raise CallError('refused', 'That file is too big.')
        await write(piece)
        if on_piece is not None:
            await on_piece()

    result = await svc.call(device, op_name, args, on_event=on_event, timeout=IDLE_S)
    size = result.get('size') if isinstance(result, dict) else None
    if not isinstance(size, int) or isinstance(size, bool) or size != got:
        raise CallError('failed', 'The file arrived incomplete.')
    return got


async def _receive(device: str, op_name: str, args: dict[str, Any], dest: Path, limit: int,
                   *, svc: Any = None) -> int:
    """Fetch a file from ``device`` into ``dest`` (written whole or not at all)."""
    await asyncio.to_thread(dest.parent.mkdir, parents=True, exist_ok=True)
    temp = dest.with_name(f'.{dest.name}.{uuid.uuid4().hex}.part')
    handle = await asyncio.to_thread(temp.open, 'wb')
    try:
        async def write(piece: bytes) -> None:
            await asyncio.to_thread(handle.write, piece)

        got = await _pull(device, op_name, args, limit, write, svc=svc)
        await asyncio.to_thread(handle.close)
        await asyncio.to_thread(os.replace, temp, dest)
        return got
    finally:
        if not handle.closed:
            await asyncio.to_thread(handle.close)
        with contextlib.suppress(FileNotFoundError):
            await asyncio.to_thread(temp.unlink)


receive_file = _receive


async def receive_from_service(svc: Any, device: str, op_name: str, args: dict[str, Any],
                               dest: Path, limit: int) -> int:
    """Fetch a file using an explicit ``DeviceSync`` instance."""
    return await _receive(device, op_name, args, dest, limit, svc=svc)


async def receive_bytes(device: str, op_name: str, args: dict[str, Any], limit: int,
                        on_piece: Callable[[], Awaitable[None]] | None = None) -> bytes:
    """Fetch a small file (an attachment, within the upload limits) into memory."""
    parts: list[bytes] = []

    async def write(piece: bytes) -> None:
        parts.append(piece)

    await _pull(device, op_name, args, limit, write, on_piece)
    return b''.join(parts)


async def _candidates(session_id: str | None) -> list[str]:
    """Devices to ask: online mirror peers first, then the one the chat runs on,
    then the others online."""
    from cognitrix.devices import blobs

    svc = _sync()
    if svc is None:
        return []
    runs_on = ''
    if session_id:
        from cognitrix.sessions.base import Session

        try:
            row = await Session.get(session_id)
        except Exception:  # noqa: BLE001
            row = None
        runs_on = str(getattr(row, 'runs_on', '') or '')
    return await blobs.rank_peers_async(svc, preferred=runs_on, require_blobs=False)


# -- a chat's pictures -----------------------------------------------------------


async def fetch_artifact(artifact: Any, variant: str, dest: Path) -> bool:
    """Bring a picture's file here from a device of the group that has it.
    False when none could (this one isn't in a group, they're offline...).
    A picture no device had isn't asked for again for a minute."""
    if _sync() is None or _serving.get():
        return False
    from cognitrix.devices import blobs
    from cognitrix.media.staging import MAX_UPLOAD_FILE_BYTES

    key = (str(artifact.id), variant)
    missed = _MISSES.get(key)
    if missed is not None and time.monotonic() - missed < MISS_S:
        return False
    limit = max(int(getattr(artifact, 'size_bytes', 0) or 0), MAX_UPLOAD_FILE_BYTES) * 2
    sha = str(getattr(artifact, 'sha256', '') or '')
    runs_on = ''
    sid = getattr(artifact, 'session_id', None)
    if sid:
        from cognitrix.sessions.base import Session

        try:
            sess = await Session.get(sid)
        except Exception:  # noqa: BLE001
            sess = None
        runs_on = str(getattr(sess, 'runs_on', '') or '')
    if variant == 'original' and dest is not None and blobs.is_valid_sha(sha):
        try:
            await blobs.fetch_blob(
                sha,
                dest,
                preferred=runs_on,
                expected_size=int(getattr(artifact, 'size_bytes', 0) or 0),
                limit=limit,
                ref_table='artifacts',
                ref_id=str(artifact.id),
                kind='artifact_image',
            )
            _MISSES.pop(key, None)
            return True
        except CallError as exc:
            if exc.code != 'missing':
                return False
            logger.debug('Blob fetch for picture %s fell back to legacy RPC: %s', artifact.id, exc.message)

    for device in await _candidates(getattr(artifact, 'session_id', None)):
        try:
            got = await _receive(device, 'artifact_file', {'id': str(artifact.id), 'variant': variant}, dest, limit)
            _MISSES.pop(key, None)
            if variant == 'original' and dest is not None:
                await blobs.cleanup_after_legacy_fetch(dest, sha, ref_table='artifacts', ref_id=str(artifact.id))
            if variant == 'original' and dest is not None and await asyncio.to_thread(dest.is_file):
                with contextlib.suppress(Exception):
                    digest = await asyncio.to_thread(blobs.file_sha256, dest)
                    await asyncio.to_thread(
                        blobs.record_local_blob, digest, got, state='ready', kind='artifact_image',
                        ref_table='artifacts', ref_id=str(artifact.id),
                    )
            return True
        except CallError as exc:
            logger.debug('Picture %s not fetched from %s: %s', artifact.id, device, exc.message)
        except OSError:
            logger.warning('Could not keep picture %s fetched from another device', artifact.id, exc_info=True)
            return False
    if len(_MISSES) > 4096:
        _MISSES.clear()
    _MISSES[key] = time.monotonic()
    return False


@op('artifact_file')
async def _artifact_file(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    from cognitrix.artifacts import Artifact
    from cognitrix.media import MediaError, MediaOwnership, media_assets
    from cognitrix.media.staging import MAX_UPLOAD_FILE_BYTES

    svc = _sync()
    variant = args.get('variant') if args.get('variant') in ('original', 'vision', 'thumbnail') else 'original'
    artifact_id = str(args.get('id') or '')
    artifact = await Artifact.get(artifact_id) if artifact_id else None
    # Only a picture of a chat that syncs: never an incognito or public-link
    # chat's, nor a task run's, whoever asks by id.
    if svc is None or artifact is None or artifact.run_id is not None \
            or str(artifact.user_id or '') != str(svc.engine.owner) \
            or not await _syncs(svc, 'artifacts', artifact_id):
        raise CallError('missing', 'No such picture here.')
    token = _serving.set(True)
    try:
        resolved = await media_assets.resolve_variant_file(
            artifact_id,
            MediaOwnership(session_id=artifact.session_id, user_id=artifact.user_id, agent_id=artifact.agent_id),
            variant,
        )
    except (MediaError, OSError, ValueError) as exc:
        raise CallError('missing', 'That picture isn\'t on this device.') from exc
    finally:
        _serving.reset(token)
    limit = max(int(artifact.size_bytes or 0), MAX_UPLOAD_FILE_BYTES) * 2
    return await _send_file(resolved.path, send, limit)


# -- artifact page version sources -----------------------------------------------


async def fetch_page_version_legacy(
    page_id: str,
    version_id: str,
    number: int,
    made_on: str,
    dest: Path,
    *,
    sha: str = '',
    limit: int | None = None,
    svc: Any = None,
) -> int:
    """Legacy fallback RPC for fetching an ``ArtifactVersion`` source.
    Returns actual bytes written, or ``0`` on failure."""
    from cognitrix.artifact_pages import store
    from cognitrix.devices import blobs

    svc = svc or _sync()
    if svc is None or _serving.get():
        return 0
    max_bytes = store.MAX_BYTES if limit is None else max(0, int(limit))
    if max_bytes <= 0:
        return 0
    for peer in await blobs.rank_peers_async(svc, preferred=made_on, require_blobs=False):
        try:
            got = await _receive(
                peer,
                'artifact_page_source',
                {'page_id': str(page_id), 'version_id': str(version_id), 'number': int(number)},
                dest,
                max_bytes,
                svc=svc,
            )
            await blobs.cleanup_after_legacy_fetch(dest, sha, ref_table='artifact_versions', ref_id=str(version_id))
            with contextlib.suppress(Exception):
                digest = await asyncio.to_thread(blobs.file_sha256, dest)
                await asyncio.to_thread(
                    blobs.record_local_blob, digest, got, state='ready', kind='artifact_page',
                    ref_table='artifact_versions', ref_id=str(version_id), svc=svc,
                )
            return int(got)
        except CallError as exc:
            logger.debug('Page version %s not fetched from %s: %s', version_id, peer, exc.message)
        except OSError:
            logger.warning('Could not keep page version %s fetched from peer', version_id, exc_info=True)
            return 0
    return 0


async def fetch_page_version(page: Any, version: Any, *, dest: Path | None = None, svc: Any = None) -> bool:
    """Fetch an ``ArtifactVersion`` source file from a mirror or online peer
    via resumable CAS ``blob_get``, falling back to ``artifact_page_source``."""
    from cognitrix.artifact_pages import store
    from cognitrix.devices import blobs

    svc = svc or _sync()
    if svc is None or _serving.get():
        return False
    pid = str(getattr(page, 'id', '') or getattr(version, 'page_id', '') or '')
    vid = str(getattr(version, 'id', '') or '')
    if not pid or not vid:
        return False
    if dest is not None:
        target = dest
    else:
        target = await asyncio.to_thread(
            lambda: blobs._version_path(pid, vid, svc) or store.version_source_path(pid, vid),  # noqa: SLF001
        )
    if await asyncio.to_thread(target.is_file):
        return True
    sha = str(getattr(version, 'sha256', '') or '')
    made_on = str(getattr(version, 'made_on', '') or '')
    size_bytes = int(getattr(version, 'size_bytes', 0) or 0)
    if blobs.is_valid_sha(sha):
        try:
            await blobs.fetch_blob(
                sha,
                target,
                preferred=made_on,
                expected_size=size_bytes,
                limit=store.MAX_BYTES,
                ref_table='artifact_versions',
                ref_id=vid,
                kind='artifact_page',
                svc=svc,
            )
            return True
        except CallError as exc:
            if exc.code != 'missing':
                return False
            logger.debug('CAS fetch for page version %s fell back to legacy RPC: %s', vid, exc.message)
    return bool(await fetch_page_version_legacy(
        pid, vid, int(getattr(version, 'number', 1) or 1), made_on, target, sha=sha, svc=svc,
    ))


@op('artifact_page_source')
async def _artifact_page_source(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    from cognitrix.artifact_pages import store
    from cognitrix.devices import blobs

    svc = _sync()
    if svc is None or svc.engine is None:
        raise CallError('missing', 'No such artifact version here.')
    pid = str(args.get('page_id') or '')
    vid = str(args.get('version_id') or '')
    number = args.get('number')

    def resolve_local() -> Path | None:
        with blobs._open_db(svc) as conn:  # noqa: SLF001
            if conn is None or not ({'artifact_versions', 'artifact_pages'} <= blobs._tables(conn)):  # noqa: SLF001
                return None
            row = None
            if vid:
                row = conn.execute(
                    'SELECT av.id, av.page_id, av.number, av.sha256, ap.owner_id '
                    'FROM artifact_versions av JOIN artifact_pages ap ON ap.id = av.page_id '
                    'WHERE av.id = ?',
                    (vid,),
                ).fetchone()
            elif pid and isinstance(number, int) and not isinstance(number, bool):
                row = conn.execute(
                    'SELECT av.id, av.page_id, av.number, av.sha256, ap.owner_id '
                    'FROM artifact_versions av JOIN artifact_pages ap ON ap.id = av.page_id '
                    'WHERE av.page_id = ? AND av.number = ? ORDER BY av.created DESC, av.id DESC LIMIT 1',
                    (pid, number),
                ).fetchone()
            if row is None or str(row['owner_id'] or '') != str(svc.engine.owner):
                return None
            rvid, rpid, rnum = str(row['id']), str(row['page_id']), int(row['number'] or 1)
            rsha = str(row['sha256'] or '')
            if not blobs._row_syncs(svc.engine, conn, 'artifact_versions', rvid):  # noqa: SLF001
                return None
            p = blobs._version_path(rpid, rvid, svc)  # noqa: SLF001
            if p is not None and p.is_file():
                return p
            leg = blobs._legacy_version_path(rpid, rnum, svc)  # noqa: SLF001
            if leg is not None and leg.is_file():
                if not rsha:
                    return leg
                with contextlib.suppress(OSError):
                    if blobs.file_sha256(leg) == rsha:
                        return leg
            return None

    path = await asyncio.to_thread(resolve_local)
    if path is None:
        raise CallError('missing', 'No such artifact version here.')
    return await _send_file(path, send, store.MAX_BYTES)


# -- files agents made ------------------------------------------------------------


async def fetch_produced_thumb_into(file_id: str, made_on: str, dest: Path, *, svc: Any = None) -> bool:
    """Fetch a ``ProducedFile`` thumbnail from a mirror or online peer into ``dest``."""
    from cognitrix.devices import blobs

    svc = svc or _sync()
    if svc is None or _serving.get():
        return False
    for peer in await blobs.rank_peers_async(svc, preferred=made_on, require_blobs=False):
        try:
            await _receive(peer, 'produced_thumb', {'id': str(file_id)}, dest, blobs.THUMB_MAX_BYTES, svc=svc)
            return True
        except CallError:
            continue
        except OSError:
            return False
    return False


async def fetch_produced_thumb(row: Any, *, svc: Any = None) -> bool:
    """Fetch and store a local thumbnail copy for a synced ``ProducedFile``."""
    from cognitrix.devices import blobs
    from cognitrix.produced_files import storage
    from cognitrix.produced_files.models import ProducedFile

    svc = svc or _sync()
    if svc is None or _serving.get():
        return False
    if row.thumb_key:
        existing = await asyncio.to_thread(
            lambda: blobs._resolve_under(blobs._produced_root(svc), str(row.thumb_key)),  # noqa: SLF001
        )
        if existing is not None and await asyncio.to_thread(existing.is_file):
            return True
    thumb_key = f'{storage.folder_key(row.owner_id, str(row.id))}/thumb.jpg'
    dest = await asyncio.to_thread(
        lambda: blobs._resolve_under(blobs._produced_root(svc), thumb_key),  # noqa: SLF001
    )
    if dest is None:
        return False
    ok = await fetch_produced_thumb_into(str(row.id), str(getattr(row, 'made_on', '') or ''), dest, svc=svc)
    if ok:
        await ProducedFile.update_one({'id': str(row.id)}, {'thumb_key': thumb_key})
        row.thumb_key = thumb_key
    return ok


@op('produced_thumb')
async def _produced_thumb(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    from cognitrix.devices import blobs

    svc = _sync()
    file_id = str(args.get('id') or '')
    if svc is None or svc.engine is None or not file_id:
        raise CallError('missing', 'No thumbnail here.')

    def resolve_thumb() -> Path | None:
        with blobs._open_db(svc) as conn:  # noqa: SLF001
            if conn is None or 'produced_files' not in blobs._tables(conn):  # noqa: SLF001
                return None
            row = conn.execute(
                'SELECT id, owner_id, thumb_key FROM produced_files WHERE id = ?',
                (file_id,),
            ).fetchone()
            if row is None or str(row['owner_id'] or '') != str(svc.engine.owner):
                return None
            if not blobs._row_syncs(svc.engine, conn, 'produced_files', file_id):  # noqa: SLF001
                return None
            if not row['thumb_key']:
                return None
            p = blobs._resolve_under(blobs._produced_root(svc), str(row['thumb_key']))  # noqa: SLF001
            return p if p is not None and p.is_file() else None

    path = await asyncio.to_thread(resolve_thumb)
    if path is None:
        raise CallError('missing', 'No thumbnail here.')
    return await _send_file(path, send, blobs.THUMB_MAX_BYTES)


def produced_fetcher(row: Any, device: str):
    """A fetch(dest) -> size for produced_files.service._store_from.

    Uses resumable multi-peer CAS ``blob_get`` when ``row.sha256`` is known
    (preferring online mirrors, then ``made_on``, then any peer confirming
    ``blob_have``), with legacy ``produced_file`` RPC fallback.
    """
    from cognitrix.produced_files import storage

    async def fetch(dest: Path) -> int:
        from cognitrix.devices import blobs, turns
        from cognitrix.produced_files.sources import SourceError

        svc = _sync()
        limit = storage.max_file_bytes()
        sha = str(getattr(row, 'sha256', '') or '')
        if svc is not None and blobs.is_valid_sha(sha):
            try:
                return await blobs.fetch_blob(
                    sha,
                    dest,
                    preferred=device,
                    expected_size=int(getattr(row, 'size_bytes', 0) or 0),
                    limit=limit,
                    ref_table='produced_files',
                    ref_id=str(row.id),
                    kind=str(getattr(row, 'kind', '') or ''),
                    svc=svc,
                )
            except CallError as exc:
                if exc.code == 'corrupt':
                    raise SourceError(f'{row.name} failed its integrity check.') from exc
                if exc.code != 'missing':
                    dev_name = await asyncio.to_thread(turns.name_of, device)
                    if exc.code in ('offline', 'interrupted'):
                        raise SourceError(
                            f'{row.name} is on {dev_name}, which is offline. '
                            'Open it again once that device is back.'
                        ) from exc
                    raise SourceError(f'{row.name} couldn\'t be fetched from {dev_name}: {exc.message}') from exc
                logger.debug('CAS fetch for produced file %s fell back to legacy RPC: %s', row.id, exc.message)

        # Legacy RPC fallback across online mirrors, preferred device, then any online peer
        candidates = await blobs.rank_peers_async(svc, preferred=device, require_blobs=False) if svc is not None else []
        if not candidates:
            # Preserve direct attempt on ``device`` so offline error wording stays exact.
            candidates = [device]
        last_exc: CallError | None = None
        for peer in candidates:
            try:
                got = await _receive(peer, 'produced_file', {'id': str(row.id)}, dest, limit, svc=svc)
                await blobs.cleanup_after_legacy_fetch(dest, sha, ref_table='produced_files', ref_id=str(row.id))
                return got
            except CallError as exc:
                last_exc = exc
                continue
        dev_name = await asyncio.to_thread(turns.name_of, device)
        if last_exc is not None and last_exc.code in ('offline', 'interrupted'):
            raise SourceError(f'{row.name} is on {dev_name}, which is offline. '
                              'Open it again once that device is back.') from last_exc
        if svc is not None and device not in svc.channels:
            raise SourceError(f'{row.name} is on {dev_name}, which is offline. '
                              'Open it again once that device is back.') from last_exc
        msg = last_exc.message if last_exc is not None else 'unreachable'
        raise SourceError(f'{row.name} couldn\'t be fetched from {dev_name}: {msg}') from last_exc
    return fetch


@op('produced_file')
async def _produced_file(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    from cognitrix.produced_files import service, storage
    from cognitrix.produced_files.models import ProducedFile
    from cognitrix.produced_files.sources import SourceError

    svc = _sync()
    file_id = str(args.get('id') or '')
    row = await ProducedFile.get(file_id) if file_id else None
    if svc is None or row is None or str(row.owner_id or '') != str(svc.engine.owner) \
            or not await _syncs(svc, 'produced_files', file_id):
        raise CallError('missing', 'No such file here.')
    token = _serving.set(True)
    try:
        path = await service.local_path(row)
    except SourceError as exc:
        raise CallError('missing', str(exc)) from exc
    finally:
        _serving.reset(token)
    return await _send_file(path, send, storage.max_file_bytes())


# -- copies kept here for rows that changed elsewhere ----------------------------


def _drop_one(table: str, row: dict[str, Any]) -> None:
    from cognitrix.devices import blobs

    is_refresh = bool(row.get('_sync_refresh'))
    if table == 'produced_files':
        from cognitrix.produced_files import storage

        if row.get('owner_id') and row.get('id'):
            storage.remove_folder(str(row['owner_id']), str(row['id']))
            with contextlib.suppress(Exception):
                blobs.forget_blob(
                    sha256=str(row.get('sha256') or ''),
                    ref_table='produced_files',
                    ref_id=str(row['id']),
                    force_unpin=not is_refresh,
                    refresh=is_refresh,
                )
        return
    if table == 'artifacts':
        from cognitrix.artifacts import _resolve_storage_key

        for column in ('storage_key', 'vision_storage_key', 'thumbnail_storage_key'):
            try:
                path = _resolve_storage_key(row.get(column))
            except ValueError:
                continue
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
        if row.get('id'):
            with contextlib.suppress(Exception):
                blobs.forget_blob(
                    ref_table='artifacts',
                    ref_id=str(row['id']),
                    force_unpin=not is_refresh,
                    refresh=is_refresh,
                )
        return
    if table == 'artifact_pages':
        import shutil

        from cognitrix.artifact_pages import store

        if row.get('id'):
            with contextlib.suppress(Exception):
                shutil.rmtree(store.page_dir(str(row['id'])), ignore_errors=True)
            with contextlib.suppress(Exception):
                blobs.forget_blob(
                    ref_table='artifact_pages',
                    ref_id=str(row['id']),
                    force_unpin=not is_refresh,
                    refresh=is_refresh,
                )
        return
    if table == 'artifact_versions':
        from cognitrix.artifact_pages import store

        pid = str(row.get('page_id') or '')
        vid = str(row.get('id') or '')
        if pid and vid:
            with contextlib.suppress(Exception):
                store.version_source_path(pid, vid).unlink(missing_ok=True)
            with contextlib.suppress(Exception):
                blobs.forget_blob(
                    sha256=str(row.get('sha256') or ''),
                    ref_table='artifact_versions',
                    ref_id=vid,
                    force_unpin=not is_refresh,
                    refresh=is_refresh,
                )


async def drop_copies(dropped: list[tuple[str, dict[str, Any]]]) -> None:
    """Remove the files kept here for rows another device deleted (or, for a
    file an agent made, made again: it is fetched anew when next opened)."""
    for table, row in dropped:
        try:
            await asyncio.to_thread(_drop_one, table, row)
        except OSError:
            logger.warning('Could not remove the local copy of %s %s', table, row.get('id'), exc_info=True)
        if table == 'artifacts':
            _MISSES.pop((str(row.get('id')), 'original'), None)


# -- pictures and files sent with a message that runs elsewhere -----------------

# token -> (the device running the turn, the files' bytes as accepted here)
_OFFERS: dict[str, tuple[str, list[bytes]]] = {}


@contextlib.contextmanager
def offer(device: str, snapshots: list[bytes]) -> Iterator[str]:
    """Make the attachments of a message (the bytes checked when they were
    uploaded, media/staging.py) fetchable by ``device`` while its turn is set
    up. Yields the token it asks with."""
    token = secrets.token_hex(16)
    _OFFERS[token] = (device, list(snapshots))
    try:
        yield token
    finally:
        _OFFERS.pop(token, None)


@op('attachment_file')
async def _attachment_file(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    offered = _OFFERS.get(str(args.get('token') or ''))
    index = args.get('index')
    if offered is None or offered[0] != peer or not isinstance(index, int) or isinstance(index, bool) \
            or not 0 <= index < len(offered[1]):
        raise CallError('missing', 'That attachment is no longer offered.')
    return await _send_bytes(offered[1][index], send)
