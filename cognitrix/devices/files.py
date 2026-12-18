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
            close()  # the file, when the receiver stopped the call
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
                on_piece: Callable[[], Awaitable[None]] | None = None) -> int:
    """Ask ``device`` for a file; each piece goes to ``write``. The size the
    sender reports must match what arrived. Raises ``CallError``."""
    svc = _sync()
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


async def _receive(device: str, op_name: str, args: dict[str, Any], dest: Path, limit: int) -> int:
    """Fetch a file from ``device`` into ``dest`` (written whole or not at all)."""
    await asyncio.to_thread(dest.parent.mkdir, parents=True, exist_ok=True)
    temp = dest.with_name(f'.{dest.name}.{uuid.uuid4().hex}.part')
    handle = await asyncio.to_thread(temp.open, 'wb')
    try:
        async def write(piece: bytes) -> None:
            await asyncio.to_thread(handle.write, piece)

        got = await _pull(device, op_name, args, limit, write)
        await asyncio.to_thread(handle.close)
        await asyncio.to_thread(os.replace, temp, dest)
        return got
    finally:
        if not handle.closed:
            await asyncio.to_thread(handle.close)
        with contextlib.suppress(FileNotFoundError):
            await asyncio.to_thread(temp.unlink)


receive_file = _receive


async def receive_bytes(device: str, op_name: str, args: dict[str, Any], limit: int,
                        on_piece: Callable[[], Awaitable[None]] | None = None) -> bytes:
    """Fetch a small file (an attachment, within the upload limits) into memory."""
    parts: list[bytes] = []

    async def write(piece: bytes) -> None:
        parts.append(piece)

    await _pull(device, op_name, args, limit, write, on_piece)
    return b''.join(parts)


async def _candidates(session_id: str | None) -> list[str]:
    """Devices to ask: the one the chat runs on first, then the others online."""
    from cognitrix.devices import turns

    svc = _sync()
    if svc is None:
        return []
    members = turns.members()
    me = svc.home.identity().id
    online = [d for d, channel in svc.channels.items()
              if d != me and d in members and getattr(channel, 'supports_calls', True)]
    runs_on = ''
    if session_id:
        from cognitrix.sessions.base import Session

        try:
            row = await Session.get(session_id)
        except Exception:  # noqa: BLE001
            row = None
        runs_on = str(getattr(row, 'runs_on', '') or '')
    return sorted(online, key=lambda d: d != runs_on)


# -- a chat's pictures -----------------------------------------------------------


async def fetch_artifact(artifact: Any, variant: str, dest: Path) -> bool:
    """Bring a picture's file here from a device of the group that has it.
    False when none could (this one isn't in a group, they're offline...).
    A picture no device had isn't asked for again for a minute."""
    if _sync() is None or _serving.get():
        return False
    from cognitrix.media.staging import MAX_UPLOAD_FILE_BYTES

    key = (str(artifact.id), variant)
    missed = _MISSES.get(key)
    if missed is not None and time.monotonic() - missed < MISS_S:
        return False
    limit = max(int(getattr(artifact, 'size_bytes', 0) or 0), MAX_UPLOAD_FILE_BYTES) * 2
    for device in await _candidates(getattr(artifact, 'session_id', None)):
        try:
            await _receive(device, 'artifact_file', {'id': str(artifact.id), 'variant': variant}, dest, limit)
            _MISSES.pop(key, None)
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


# -- files agents made ------------------------------------------------------------


def produced_fetcher(row: Any, device: str):
    """A fetch(dest) -> size for produced_files.service._store_from."""
    from cognitrix.produced_files import storage

    async def fetch(dest: Path) -> int:
        from cognitrix.devices import turns
        from cognitrix.produced_files.sources import SourceError

        try:
            return await _receive(device, 'produced_file', {'id': str(row.id)}, dest, storage.max_file_bytes())
        except CallError as exc:
            if exc.code in ('offline', 'interrupted'):
                raise SourceError(f'{row.name} is on {turns.name_of(device)}, which is offline. '
                                  'Open it again once that device is back.') from exc
            raise SourceError(f'{row.name} couldn\'t be fetched from {turns.name_of(device)}: {exc.message}') from exc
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
    if table == 'produced_files':
        from cognitrix.produced_files import storage

        if row.get('owner_id') and row.get('id'):
            storage.remove_folder(str(row['owner_id']), str(row['id']))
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
