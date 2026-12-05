"""A chat's own files, fetched from the device of the group that has them.

Files don't sync. What they are does (a chat's pictures, the files its agents
made, see devices/tables.py), and the file itself is fetched the first time it
is opened on another device, then kept there like one made there:

- a chat's pictures (``Artifact``): from the device the chat runs on, else
  any device of the group that is online and has it;
- a file an agent made (``ProducedFile``): from the device it was made on
  (``made_on``), which gets it from its own sandbox or paired PC if need be.

The bytes come back as events of a call (devices/calls.py), a piece at a time.
Pictures and files sent with a message that runs on another device go with
the message itself (devices/turns.py).
"""
from __future__ import annotations

import base64
import contextvars
import logging
import os
import uuid
from pathlib import Path
from typing import Any

from cognitrix.devices.calls import CallError, op

logger = logging.getLogger('cognitrix.devices')

CHUNK = 512 * 1024
IDLE_S = 60  # a fetch gives up when the other device says nothing this long

# Set while this device serves a file to another: it never asks a third one
# for it in turn.
_serving: contextvars.ContextVar[bool] = contextvars.ContextVar('cognitrix_device_file_serving', default=False)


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


async def _send_file(path: Path, send, limit: int) -> dict[str, Any]:
    import asyncio

    size = await asyncio.to_thread(lambda: path.stat().st_size)
    if size > limit:
        raise CallError('refused', 'That file is too big to send.')
    sent = 0
    with path.open('rb') as handle:
        while True:
            piece = await asyncio.to_thread(handle.read, CHUNK)
            if not piece:
                break
            sent += len(piece)
            await send({'d': base64.b64encode(piece).decode('ascii')})
    return {'size': sent}


async def _receive(device: str, op_name: str, args: dict[str, Any], dest: Path, limit: int) -> int:
    """Fetch a file from ``device`` into ``dest`` (written whole or not at all)."""
    import asyncio

    svc = _sync()
    if svc is None:
        raise CallError('offline', 'This device is no longer in a device group.')
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp = dest.with_name(f'.{dest.name}.{uuid.uuid4().hex}.part')
    got = 0
    handle = temp.open('wb')
    try:
        async def on_event(event: Any) -> None:
            nonlocal got
            data = event.get('d') if isinstance(event, dict) else None
            if not isinstance(data, str):
                return
            piece = base64.b64decode(data)
            got += len(piece)
            if got > limit:
                raise CallError('refused', 'That file is too big.')
            await asyncio.to_thread(handle.write, piece)

        result = await svc.call(device, op_name, args, on_event=on_event, timeout=IDLE_S)
        handle.close()
        if not isinstance(result, dict) or int(result.get('size') or -1) != got:
            raise CallError('failed', 'The file arrived incomplete.')
        os.replace(temp, dest)
        return got
    finally:
        if not handle.closed:
            handle.close()
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


async def _candidates(session_id: str | None) -> list[str]:
    """Devices to ask: the one the chat runs on first, then the others online."""
    from cognitrix.devices import turns

    svc = _sync()
    if svc is None:
        return []
    members = turns.members()
    online = [d for d in svc.channels if d != svc.home.identity().id and d in members]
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
    False when none could (this one isn't in a group, they're offline...)."""
    if _sync() is None or _serving.get():
        return False
    from cognitrix.media.staging import MAX_UPLOAD_FILE_BYTES

    limit = max(int(getattr(artifact, 'size_bytes', 0) or 0), MAX_UPLOAD_FILE_BYTES) * 2
    for device in await _candidates(getattr(artifact, 'session_id', None)):
        try:
            await _receive(device, 'artifact_file', {'id': str(artifact.id), 'variant': variant}, dest, limit)
            return True
        except CallError as exc:
            logger.debug('Picture %s not fetched from %s: %s', artifact.id, device, exc.message)
        except OSError:
            logger.warning('Could not keep picture %s fetched from another device', artifact.id, exc_info=True)
            return False
    return False


@op('artifact_file')
async def _artifact_file(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    from cognitrix.artifacts import Artifact
    from cognitrix.media import MediaError, MediaOwnership, media_assets
    from cognitrix.media.staging import MAX_UPLOAD_FILE_BYTES

    svc = _sync()
    variant = args.get('variant') if args.get('variant') in ('original', 'vision', 'thumbnail') else 'original'
    artifact = await Artifact.get(str(args.get('id') or ''))
    if svc is None or artifact is None or artifact.run_id is not None \
            or str(artifact.user_id or '') != str(svc.engine.owner):
        raise CallError('missing', 'No such picture here.')
    token = _serving.set(True)
    try:
        resolved = await media_assets.resolve_variant_file(
            str(artifact.id),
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
            if exc.code == 'offline':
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
    row = await ProducedFile.get(str(args.get('id') or ''))
    if svc is None or row is None or str(row.owner_id or '') != str(svc.engine.owner):
        raise CallError('missing', 'No such file here.')
    token = _serving.set(True)
    try:
        path = await service.local_path(row)
    except SourceError as exc:
        raise CallError('missing', str(exc)) from exc
    finally:
        _serving.reset(token)
    return await _send_file(path, send, storage.max_file_bytes())
