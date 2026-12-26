"""Sharing files, finding the files a turn made, and keeping copies."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import time
import weakref
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cognitrix.produced_files import kinds, previews, sources, storage
from cognitrix.produced_files.models import PC, SANDBOX, SERVER, ProducedFile
from cognitrix.produced_files.sources import SourceError

logger = logging.getLogger('cognitrix.log')

MAX_SHARE = 10
"""Files one Share File call takes."""
MAX_SHELF = 40
"""Files one turn's shelf lists."""
MAX_PICKED = 6
"""When the agent shared nothing, results are shown as cards only when at most this many turned up."""
MAX_ROWS_PER_OWNER = 5000
SCAN_TIMEOUT_S = 45

# Card details sent to the chat (the rest stays for the viewer).
_CARD_INFO = ('width', 'height', 'duration', 'pages', 'rows', 'sheets', 'preview', 'peaks', 'count',
              'unpacked_size', 'first', 'slides', 'titles', 'excerpt')


def now() -> str:
    return datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%S')


def ref(row: ProducedFile) -> dict[str, Any]:
    """What a chat card needs to show a file."""
    info = row.info
    card_info = {k: info[k] for k in _CARD_INFO if k in info}
    if isinstance(card_info.get('excerpt'), str):
        card_info['excerpt'] = card_info['excerpt'][:600]
    return {
        'id': str(row.id), 'name': row.name, 'kind': row.kind, 'mime_type': row.mime_type,
        'size': int(row.size_bytes or 0), 'source': row.source, 'shared': bool(row.shared),
        'shown': bool(row.shown), 'caption': row.caption, 'thumb': bool(row.thumb_key), 'info': card_info,
    }


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


async def _notify_web_sync(row: ProducedFile) -> None:
    """Best-effort wake for device sync / eager mirroring when a task worker
    saves a synced deliverable (``task_id`` + ``shared``/``shown``)."""
    if not row.task_id or not (row.shared or row.shown):
        return
    try:
        from cognitrix.devices import blobs, turns

        svc = turns.sync()
        if svc is not None:
            svc.sync_now()
            blobs.schedule_mirror(svc)
            return
        from cognitrix.computer.paired import relay

        await relay.send('sync_notify', {'reason': 'produced_file', 'file_id': str(row.id)}, timeout=3.0)
    except Exception:  # noqa: BLE001
        logger.debug('Best-effort web sync notify skipped', exc_info=True)


# ---------------------------------------------------------------- storing a copy

def _is_regular_file(path: str | Path) -> bool:
    p = Path(path)
    try:
        return p.is_file() and not p.is_symlink()
    except OSError:
        return False


def _cleanup_failed_store(owner_id: str, file_id: str, dest: Path) -> None:
    """Remove only ``dest`` after a failed/interrupted fetch, preserving any
    ``.part`` files (for range-resume) and ``thumb.jpg``. Remove empty folders
    only when nothing remains inside them."""
    with contextlib.suppress(OSError):
        dest.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        if dest.parent.is_dir() and not any(dest.parent.iterdir()):
            dest.parent.rmdir()
    try:
        folder_path = storage.resolve(storage.folder_key(owner_id, file_id))
    except ValueError:
        return
    with contextlib.suppress(OSError):
        if folder_path.is_dir() and not any(folder_path.iterdir()):
            folder_path.rmdir()


def _existing_thumb_key(thumb_key: str) -> str:
    if not thumb_key:
        return ''
    try:
        p = storage.resolve(thumb_key)
        return thumb_key if p.is_file() else ''
    except ValueError:
        return ''


async def _store_from(row: ProducedFile, fetch) -> None:
    """Copy the file in with ``fetch(dest_path)``, then make its preview."""
    folder = storage.folder_key(row.owner_id, str(row.id))
    # The copy sits in its own folder so no file name can collide with the thumbnail.
    key = f'{folder}/file/{storage.safe_name(row.name)}'
    dest = await asyncio.to_thread(storage.resolve, key)
    await asyncio.to_thread(dest.parent.mkdir, parents=True, exist_ok=True)
    try:
        size = await fetch(dest)
    except BaseException:
        await asyncio.to_thread(_cleanup_failed_store, row.owner_id, str(row.id), dest)
        raise
    digest = await asyncio.to_thread(_file_sha256, dest)
    info, thumb = await asyncio.to_thread(previews.make, dest, row.kind)
    thumb_key = ''
    if thumb:
        thumb_key = f'{folder}/thumb.jpg'
        thumb_dest = await asyncio.to_thread(storage.resolve, thumb_key)
        await asyncio.to_thread(thumb_dest.write_bytes, thumb)
    elif row.thumb_key:
        thumb_key = await asyncio.to_thread(_existing_thumb_key, str(row.thumb_key))
    fields = {'stored': True, 'storage_key': key, 'thumb_key': thumb_key, 'size_bytes': int(size),
              'sha256': digest, 'info_json': json.dumps(info)}
    await ProducedFile.update_one({'id': str(row.id)}, fields)
    for name, value in fields.items():
        setattr(row, name, value)
    with contextlib.suppress(Exception):
        from cognitrix.devices import blobs

        await asyncio.to_thread(
            blobs.record_local_blob, digest, int(size), state='ready', kind=str(row.kind or ''),
            ref_table='produced_files', ref_id=str(row.id),
        )
    await _keep_within_quota(row.owner_id, keep=str(row.id))
    await _notify_web_sync(row)


def _db_has_sync_triggers() -> bool:
    """True when the local SQLite database has device-sync tables/triggers active,
    even inside a task worker process where ``devices.service`` is not running."""
    from cognitrix.devices import blobs

    try:
        with blobs._open_db(None) as conn:  # noqa: SLF001
            if conn is None:
                return False
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE (type='trigger' AND name='sync_del_producedfiles') "
                "OR (type='table' AND name='syncdevices') LIMIT 1"
            ).fetchone()
            return row is not None
    except Exception:
        return False


async def _keep_within_quota(owner_id: str, keep: str = '') -> None:
    from cognitrix.devices import blobs, files as group_files

    rows = [r for r in await ProducedFile.find({'owner_id': owner_id}) or [] if r.stored]
    total = sum(int(r.size_bytes or 0) for r in rows)
    limit = storage.quota_bytes()
    if total <= limit:
        return
    pinned_ids, pinned_shas = await asyncio.to_thread(blobs.pinned_ref_ids, 'produced_files', owner_id=owner_id)
    me = group_files.this_device()
    # Deprioritize sole-holder blobs made on this device (including uncaptured local/task files);
    # evict oldest copies made elsewhere first.
    rows.sort(key=lambda r: (1 if (not r.made_on or (me and str(r.made_on) == me)) else 0, r.created or '', str(r.id)))
    for r in rows:
        if total <= limit:
            break
        rid = str(r.id)
        sha = str(getattr(r, 'sha256', '') or '')
        if rid == keep or rid in pinned_ids or (sha and sha in pinned_shas):
            continue
        await asyncio.to_thread(storage.remove_folder, owner_id, rid)
        await ProducedFile.update_one({'id': rid}, {'stored': False, 'storage_key': '', 'thumb_key': ''})
        if sha:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(blobs.forget_blob, sha256=sha, ref_table='produced_files', ref_id=rid)
        total -= int(r.size_bytes or 0)


def _sqlite_db_path() -> str | None:
    from odbms import DBMS

    database = DBMS.Database
    if getattr(database, 'dbms', '') != 'sqlite':
        return None
    path = str((getattr(database, 'config', {}) or {}).get('database') or '')
    if not path or path == ':memory:' or path.startswith('file::memory:'):
        return None
    return path


def _remove_folders(owner_id: str, file_ids: list[str]) -> None:
    for file_id in file_ids:
        storage.remove_folder(owner_id, file_id)


def _forget_pruned_blobs(entries: list[tuple[str, str]]) -> None:
    from cognitrix.devices import blobs

    for rid, sha in entries:
        with contextlib.suppress(Exception):
            blobs.forget_blob(sha256=sha, ref_table='produced_files', ref_id=rid, force_unpin=True)


def _prune_key(row: ProducedFile) -> tuple[bool, bool, str, str]:
    deliverable = bool(row.shared or row.shown)
    # Within unshared shelf rows, evict local-only task clutter before chat
    # shelf rows. Once pruning reaches shared/shown deliverables, evict oldest
    # first so newer task outputs are not evicted ahead of older chat files.
    return (deliverable, deliverable or not bool(row.task_id), row.created or '', str(row.id))


async def _prune_rows(owner_id: str, keep: Iterable[str] = ()) -> None:
    from cognitrix.devices import blobs, files as group_files, turns

    rows = await ProducedFile.find({'owner_id': owner_id}) or []
    extra = len(rows) - MAX_ROWS_PER_OWNER
    if extra <= 0:
        return
    protected = {str(rid) for rid in keep if rid}
    pinned_ids, pinned_shas = await asyncio.to_thread(blobs.pinned_ref_ids, 'produced_files', owner_id=owner_id)
    candidates = [
        r for r in rows
        if str(r.id) not in protected
        and str(r.id) not in pinned_ids
        and not (getattr(r, 'sha256', '') and str(r.sha256) in pinned_shas)
    ]
    if not candidates:
        return

    me = group_files.this_device()
    grouped = bool(me) or await asyncio.to_thread(_db_has_sync_triggers)
    if grouped:
        # Protect stored local-origin sole-holder copies (e.g. ephemeral sandbox
        # files) that are neither backed by a still-present local path nor
        # confirmed on a paired peer.
        local_stored_ids: set[str] = set()
        backed_local_ids: set[str] = set()
        shas_to_confirm: list[str] = []
        for r in candidates:
            if not r.stored:
                continue
            made_on = str(getattr(r, 'made_on', '') or '')
            is_local = (not made_on) or (bool(me) and made_on == me) or (not me and bool(getattr(r, 'path', '')))
            if not is_local:
                continue
            rid = str(r.id)
            local_stored_ids.add(rid)
            if r.source in (SERVER, PC) and r.path and await asyncio.to_thread(_is_regular_file, str(r.path)):
                backed_local_ids.add(rid)
            else:
                sha = str(getattr(r, 'sha256', '') or '')
                if blobs.is_valid_sha(sha):
                    shas_to_confirm.append(sha)
        svc = turns.sync()
        peer_confirmed = (
            await blobs.shas_confirmed_on_peers(svc, shas_to_confirm)
            if (svc is not None and shas_to_confirm)
            else set()
        )
        candidates = [
            r for r in candidates
            if not (
                str(r.id) in local_stored_ids
                and str(r.id) not in backed_local_ids
                and str(getattr(r, 'sha256', '') or '') not in peer_confirmed
            )
        ]
        if not candidates:
            return

    candidates.sort(key=_prune_key)
    to_prune = candidates[:extra]
    ids = [str(r.id) for r in to_prune]
    sha_by_id = {str(r.id): str(getattr(r, 'sha256', '') or '') for r in to_prune}
    db_path = _sqlite_db_path()
    if db_path is not None:
        # Local retention pruning must never emit SQLite sync tombstones, even
        # when triggered from a task worker where devices.service is inactive.
        from cognitrix.devices.engine import delete_local_rows

        deleted = await asyncio.to_thread(delete_local_rows, db_path, 'produced_files', ids)
        if deleted:
            await asyncio.to_thread(_remove_folders, owner_id, deleted)
            await asyncio.to_thread(_forget_pruned_blobs, [(rid, sha_by_id.get(rid, '')) for rid in deleted])
        return
    deleted_ids: list[str] = []
    try:
        for r in to_prune:
            await ProducedFile.delete_many({'id': str(r.id)})
            deleted_ids.append(str(r.id))
    finally:
        if deleted_ids:
            await asyncio.to_thread(_remove_folders, owner_id, deleted_ids)
            await asyncio.to_thread(_forget_pruned_blobs, [(rid, sha_by_id.get(rid, '')) for rid in deleted_ids])


def _fetcher(row: ProducedFile, path: str, *, ws: Any = None, device_ctx: dict[str, Any] | None = None):
    max_bytes = storage.max_file_bytes()
    if row.source == SANDBOX:
        if ws is not None:
            async def fetch_in_turn(dest: Path) -> int:
                return await asyncio.to_thread(sources.sandbox_fetch, ws, path, dest, max_bytes)
            return fetch_in_turn

        async def fetch(dest: Path) -> int:
            # Outside the turn (a later download): pick the sandbox user the
            # way the turn did, which for a project's shared sandbox is the
            # project's user, not the agent's.
            from cognitrix.common.sandbox_work import SandboxWork
            from cognitrix.projects.context import scope_for
            async with scope_for(await _origin(row), row.owner_id):
                box = SandboxWork(row.owner_id, row.agent_id)
                return await asyncio.to_thread(sources.sandbox_fetch, box, path, dest, max_bytes)
        return fetch
    if row.source == PC:
        ctx = device_ctx or {'session_id': row.session_id or None, 'agent_id': row.agent_id or None,
                             'task_id': row.task_id or None}

        async def fetch(dest: Path) -> int:
            return await sources.pc_fetch(row.device_id, ctx, path, dest, storage.max_pc_file_bytes())
        return fetch

    async def fetch(dest: Path) -> int:
        return await asyncio.to_thread(sources.server_fetch, path, dest, max_bytes)
    return fetch


async def _origin(row: ProducedFile) -> Any:
    """The chat (or task) a file came from, enough for its project scope."""
    from types import SimpleNamespace
    if row.session_id:
        try:
            from cognitrix.sessions.base import Session
            session = await Session.get(row.session_id)
            if session is not None:
                return session
        except Exception:
            logger.debug('Could not load the chat a file came from', exc_info=True)
    return SimpleNamespace(user_id=row.owner_id, project_id='', task_id=row.task_id or None)


_COPYING: weakref.WeakValueDictionary = weakref.WeakValueDictionary()


async def local_path(row: ProducedFile) -> Path:
    """A local copy to serve: the stored copy, the file itself on this
    machine, or a copy fetched now from the sandbox, the PC or the device of
    the person's group it was made on. One copy is made at a time per file,
    so a failed one never removes another's."""
    stored = await asyncio.to_thread(_stored_path, row)
    if stored is not None:
        return stored
    file_id = str(row.id)
    lock = _COPYING.get(file_id)
    if lock is None:
        lock = _COPYING[file_id] = asyncio.Lock()
    async with lock:
        fresh = await ProducedFile.get(file_id)
        if fresh is not None:
            for name in ('stored', 'storage_key', 'thumb_key', 'info_json', 'made_on', 'path', 'sha256'):
                if hasattr(fresh, name):
                    setattr(row, name, getattr(fresh, name))
        stored = await asyncio.to_thread(_stored_path, row)
        if stored is not None:
            return stored
        return await _copy_in(row)


def _stored_path(row: ProducedFile) -> Path | None:
    if row.stored and row.storage_key:
        try:
            path = storage.resolve(row.storage_key)
            if path.is_file():
                return path
        except ValueError:
            pass
    return None


async def _try_peer_cas_recovery(row: ProducedFile) -> Path | None:
    """When an evicted local file's original source is temporarily unreachable,
    recover its exact bytes by SHA-256 from an online group peer if available."""
    from cognitrix.devices import blobs, files as group_files, turns

    if group_files._serving.get():  # noqa: SLF001
        return None
    sha = str(getattr(row, 'sha256', '') or '')
    svc = turns.sync()
    if svc is None or not svc.channels or not blobs.is_valid_sha(sha):
        return None

    async def fetch_from_peer(dest: Path) -> int:
        return await blobs.fetch_blob(
            sha,
            dest,
            expected_size=int(getattr(row, 'size_bytes', 0) or 0),
            limit=storage.max_file_bytes(),
            ref_table='produced_files',
            ref_id=str(row.id),
            kind=str(getattr(row, 'kind', '') or ''),
            svc=svc,
        )

    try:
        await _store_from(row, fetch_from_peer)
    except Exception:
        return None
    return await asyncio.to_thread(storage.resolve, row.storage_key)


async def _copy_in(row: ProducedFile) -> Path:
    # Made on another of the person's devices: copied in from there
    # (devices/files.py). Its path means nothing here.
    from cognitrix.devices import files as group_files

    made_on = group_files.made_elsewhere(row)
    if made_on:
        await _store_from(row, group_files.produced_fetcher(row, made_on))
        return await asyncio.to_thread(storage.resolve, row.storage_key)
    if group_files.is_elsewhere(row):
        raise SourceError(f'{row.name} was made on another device, and this one can\'t reach it.')
    if row.source == SERVER and not row.path:
        raise SourceError(f'{row.name} is no longer kept (older files are removed to save space).')
    if row.source == SERVER:
        path = Path(row.path)
        if await asyncio.to_thread(_is_regular_file, path):
            st = await asyncio.to_thread(path.stat)
            changed = (
                (bool(row.mtime) and abs(float(row.mtime) - float(st.st_mtime)) > 1e-6)
                or int(row.size_bytes or 0) != int(st.st_size)
            )
            if changed or not row.info_json or not row.sha256:
                await _describe_in_place(row, path)
            return path
        recovered = await _try_peer_cas_recovery(row)
        if recovered is not None:
            return recovered
        raise SourceError(f'{row.name} was moved or deleted.')
    from cognitrix.common.sandbox_work import SandboxWorkError

    try:
        await _store_from(row, _fetcher(row, row.path))
    except (SourceError, SandboxWorkError):
        recovered = await _try_peer_cas_recovery(row)
        if recovered is not None:
            return recovered
        raise
    return await asyncio.to_thread(storage.resolve, row.storage_key)


def made_elsewhere(row: ProducedFile) -> bool:
    """Made on another device: its bytes are fetched only when opened."""
    from cognitrix.devices import files as group_files

    return group_files.is_elsewhere(row)


async def _describe_in_place(row: ProducedFile, path: Path) -> None:
    """Preview details and SHA-256 for a file on this machine that isn't copied in."""
    old_sha = str(getattr(row, 'sha256', '') or '')
    info, thumb = await asyncio.to_thread(previews.make, path, row.kind)
    digest = await asyncio.to_thread(_file_sha256, path)
    st = await asyncio.to_thread(path.stat)
    fields: dict[str, Any] = {
        'info_json': json.dumps(info),
        'sha256': digest,
        'size_bytes': int(st.st_size),
        'mtime': float(st.st_mtime),
    }
    if thumb:
        folder = storage.folder_key(row.owner_id, str(row.id))
        thumb_key = f'{folder}/thumb.jpg'
        target = await asyncio.to_thread(storage.resolve, thumb_key)
        await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(target.write_bytes, thumb)
        fields['thumb_key'] = thumb_key
    await ProducedFile.update_one({'id': str(row.id)}, fields)
    for name, value in fields.items():
        setattr(row, name, value)
    with contextlib.suppress(Exception):
        from cognitrix.devices import blobs

        if old_sha and old_sha != digest:
            await asyncio.to_thread(
                blobs.forget_blob,
                sha256=old_sha,
                ref_table='produced_files',
                ref_id=str(row.id),
                force_unpin=False,
            )
        await asyncio.to_thread(
            blobs.record_local_blob, digest, int(st.st_size), state='ready', kind=str(row.kind or ''),
            ref_table='produced_files', ref_id=str(row.id),
        )


# ---------------------------------------------------------------- Share File

def _where() -> tuple[str, Any]:
    """Where this turn's files are: (source, sandbox work or device id)."""
    from cognitrix.common import sandbox_work as sw
    from cognitrix.tools.utils import current_execution_context
    ctx = current_execution_context()
    ws = sw.for_turn()
    if ws is not None:
        return SANDBOX, ws
    if getattr(ctx, 'device', None):
        return PC, str(ctx.device)
    return SERVER, None


def _device_ctx(ctx: Any) -> dict[str, Any]:
    out = {'session_id': ctx.session_id, 'agent_id': ctx.agent_id, 'task_id': ctx.task_id}
    try:
        from cognitrix.computer.paired.turn import _project_folders
        out.update(_project_folders())
    except Exception:
        pass
    return out


async def share(paths: list[str], caption: str = '') -> tuple[list[ProducedFile], list[str]]:
    """Copy files the agent names into Cognitrix and return their rows, plus
    one line per file that couldn't be shared."""
    from cognitrix.tools.utils import current_execution_context
    ctx = current_execution_context()
    if ctx.restricted or not ctx.user_id:
        return [], ['Files can only be shared in a chat or task that belongs to a person.']
    source, where = _where()
    rows: list[ProducedFile] = []
    errors: list[str] = []
    seen: set[str] = set()
    turn_at = _turn_started.get(turn_key(ctx.session_id, ctx.task_id), time.time())
    for raw in [str(p).strip() for p in paths if str(p or '').strip()][:MAX_SHARE]:
        try:
            path, size, mtime = await _locate(source, where, raw, ctx)
        except SourceError as exc:
            errors.append(f'{raw}: {exc}')
            continue
        except Exception as exc:
            errors.append(f'{raw}: {exc}')
            continue
        if path in seen:
            continue
        seen.add(path)
        mime, kind = kinds.kind_of(path)
        row = ProducedFile(
            owner_id=str(ctx.user_id), agent_id=str(ctx.agent_id or ''),
            session_id='' if ctx.task_id else str(ctx.session_id or ''), task_id=str(ctx.task_id or ''),
            run_id=str(ctx.run_id or ''), name=storage.safe_name(os.path.basename(path.replace('\\', '/'))),
            path=path, source=source, device_id=str(where) if source == PC else '', mime_type=mime, kind=kind,
            size_bytes=int(size), mtime=float(mtime), shared=True, shown=True, caption=str(caption or '')[:300],
            turn_at=turn_at, created=now(),
        )
        await row.save()
        try:
            await _store_from(row, _fetcher(row, path, ws=where if source == SANDBOX else None,
                                            device_ctx=_device_ctx(ctx) if source == PC else None))
        except Exception as exc:
            await ProducedFile.delete_many({'id': str(row.id)})
            errors.append(f'{raw}: {exc}')
            continue
        rows.append(row)
    if rows:
        await _prune_rows(str(ctx.user_id), keep=[str(r.id) for r in rows])
    return rows, errors


async def share_image(data: bytes, name: str, caption: str = '') -> ProducedFile:
    """Keep an image made in memory (a screenshot) and return its row, shown
    as a card like a shared file."""
    from cognitrix.tools.utils import current_execution_context
    ctx = current_execution_context()
    if ctx.restricted or not ctx.user_id:
        raise SourceError('Screenshots can only be shown in a chat or task that belongs to a person.')
    if len(data) > storage.max_file_bytes():
        raise SourceError('The screenshot is too big to keep.')
    mime, kind = kinds.kind_of(name)
    row = ProducedFile(
        owner_id=str(ctx.user_id), agent_id=str(ctx.agent_id or ''),
        session_id='' if ctx.task_id else str(ctx.session_id or ''), task_id=str(ctx.task_id or ''),
        run_id=str(ctx.run_id or ''), name=storage.safe_name(name), path='', source=SERVER, mime_type=mime,
        kind=kind, size_bytes=len(data), mtime=time.time(), shared=True, shown=True,
        caption=str(caption or '')[:300], turn_at=_turn_started.get(turn_key(ctx.session_id, ctx.task_id), time.time()),
        created=now(),
    )
    await row.save()

    async def write(dest: Path) -> int:
        await asyncio.to_thread(dest.write_bytes, data)
        return len(data)
    try:
        await _store_from(row, write)
    except BaseException:
        await ProducedFile.delete_many({'id': str(row.id)})
        raise
    await _prune_rows(str(ctx.user_id), keep=[str(row.id)])
    return row


async def _locate(source: str, where: Any, raw: str, ctx: Any) -> tuple[str, int, float]:
    """(full path, size, modified time) of a file the agent named."""
    if source == SANDBOX:
        from cognitrix.common.sandbox_work import to_sandbox_path
        mapped = await asyncio.to_thread(to_sandbox_path, where, raw)
        found = await asyncio.to_thread(sources.sandbox_stat, where, mapped or raw)
        return found.path, found.size, found.mtime
    if source == PC:
        # The PC checks the path against its shared folders when it sends the
        # file; its size comes with the first piece.
        return raw, 0, time.time()
    from cognitrix.common.folders import resolve_path

    def _locate_server() -> tuple[str, int, float]:
        try:
            real = resolve_path(raw)
        except Exception as exc:
            raise SourceError(str(exc)) from None
        if not real.is_file():
            raise SourceError('there is no file there.')
        st = real.stat()
        return str(real), st.st_size, st.st_mtime

    return await asyncio.to_thread(_locate_server)


# ---------------------------------------------------------------- end of a turn

# chat or task id -> when its current turn started (epoch seconds), so
# Share File can mark its files as this turn's.
_turn_started: dict[str, float] = {}


def turn_key(session_id: Any, task_id: Any) -> str:
    return str(task_id or session_id or '')


def turn_started(key: str, at: float) -> None:
    if key:
        _turn_started[key] = at
        if len(_turn_started) > 5000:
            for k in list(_turn_started)[:1000]:
                _turn_started.pop(k, None)


async def files_made(*, owner_id: str, agent_id: str, session_id: str, task_id: str, run_id: str,
                     since: float, folders: list[Any], sandbox_ws: Any = None, device_id: str = '',
                     device_ctx: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """The files this turn made, for the shelf under the reply: what the
    agent shared plus what turned up where it worked. When it shared nothing,
    likely results are copied in and shown as cards."""
    if not owner_id:
        return []
    scope = {'task_id': task_id} if task_id else {'session_id': session_id}
    if not task_id and not session_id:
        return []
    shared = [r for r in await ProducedFile.find({'owner_id': owner_id, **scope}) or []
              if r.shared and float(r.turn_at or 0) >= since - 1 and (not run_id or r.run_id == run_id)]
    shared_paths = {r.path for r in shared}
    try:
        found = await asyncio.wait_for(_scan(since, folders, sandbox_ws, device_id, device_ctx or {}),
                                       SCAN_TIMEOUT_S)
    except TimeoutError:
        logger.info('Looking for the files a turn made took too long')
        found = []
    except Exception:
        logger.debug('Could not look for the files a turn made', exc_info=True)
        found = []
    source = SANDBOX if sandbox_ws is not None else PC if device_id else SERVER
    if found:
        found = await asyncio.to_thread(
            lambda: [f for f in found if f.path not in shared_paths and not kinds.noise(f.path, f.size)
                     and not _inside_store(f.path)][:MAX_SHELF],
        )
    rows: list[ProducedFile] = []
    existing = {r.path: r for r in await ProducedFile.find({'owner_id': owner_id, **scope}) or []
                if not r.shared and r.source == source}
    for f in found:
        mime, kind = kinds.kind_of(f.path)
        row = existing.get(f.path)
        if row is not None:
            changed = (
                abs(float(row.mtime or 0) - float(f.mtime or 0)) > 1e-6
                or int(row.size_bytes or 0) != int(f.size or 0)
            )
            old_sha = str(getattr(row, 'sha256', '') or '')
            fields: dict[str, Any] = {'size_bytes': f.size, 'mtime': f.mtime, 'turn_at': since, 'run_id': run_id}
            if changed:
                if row.stored or row.thumb_key:
                    await asyncio.to_thread(storage.remove_folder, owner_id, str(row.id))
                fields.update(stored=False, storage_key='', thumb_key='', info_json='', sha256='')
            await ProducedFile.update_one({'id': str(row.id)}, fields)
            for name, value in fields.items():
                setattr(row, name, value)
            if changed and old_sha:
                with contextlib.suppress(Exception):
                    from cognitrix.devices import blobs

                    await asyncio.to_thread(
                        blobs.forget_blob,
                        sha256=old_sha,
                        ref_table='produced_files',
                        ref_id=str(row.id),
                        force_unpin=False,
                    )
        else:
            row = ProducedFile(
                owner_id=owner_id, agent_id=agent_id, session_id='' if task_id else session_id, task_id=task_id,
                run_id=run_id, name=storage.safe_name(os.path.basename(f.path.replace('\\', '/'))), path=f.path,
                source=source, device_id=device_id if source == PC else '', mime_type=mime, kind=kind,
                size_bytes=f.size, mtime=f.mtime, turn_at=since, created=now(),
            )
            await row.save()
        rows.append(row)
    if not shared:
        picked = [r for r in rows if kinds.looks_like_result(r.name, int(r.size_bytes or 0))]
        if 0 < len(picked) <= MAX_PICKED:
            for row in picked:
                try:
                    if source == SERVER:
                        await _describe_in_place(row, Path(row.path))
                    else:
                        await _store_from(row, _fetcher(row, row.path, ws=sandbox_ws, device_ctx=device_ctx))
                except Exception:
                    logger.debug('Could not copy in a file the turn made', exc_info=True)
                    continue
                await ProducedFile.update_one({'id': str(row.id)}, {'shown': True})
                row.shown = True
                await _notify_web_sync(row)
    if rows:
        await _prune_rows(owner_id, keep=[str(r.id) for r in (*shared, *rows)])
    return [ref(r) for r in shared] + [ref(r) for r in rows]


def _inside_store(path: str) -> bool:
    try:
        base = str(storage.root().resolve())
    except OSError:
        return False
    return os.path.realpath(path).startswith(base + os.sep)


async def _scan(since: float, folders: list[Any], sandbox_ws: Any, device_id: str,
                device_ctx: dict[str, Any]) -> list[sources.Found]:
    if sandbox_ws is not None:
        return await asyncio.to_thread(sources.sandbox_scan, sandbox_ws, since)
    if device_id:
        return await sources.pc_scan(device_id, device_ctx, since)
    roots = [str(getattr(f, 'path', f)) for f in folders
             if getattr(f, 'writable', True)]
    return await asyncio.to_thread(sources.walk_new, roots, since)


# ---------------------------------------------------------------- listing

async def for_chat(owner_id: str, *, session_id: str = '', task_id: str = '') -> list[ProducedFile]:
    query: dict[str, Any] = {'owner_id': owner_id}
    if task_id:
        query['task_id'] = task_id
    elif session_id:
        query['session_id'] = session_id
    rows = await ProducedFile.find(query) or []
    rows.sort(key=lambda r: (r.created or '', str(r.id)), reverse=True)
    return rows


async def forget(row: ProducedFile) -> None:
    from cognitrix.devices import blobs

    rid = str(row.id)
    sha = str(getattr(row, 'sha256', '') or '')
    await asyncio.to_thread(storage.remove_folder, row.owner_id, rid)
    await ProducedFile.delete_many({'id': rid})
    with contextlib.suppress(Exception):
        await asyncio.to_thread(
            blobs.forget_blob,
            sha256=sha,
            ref_table='produced_files',
            ref_id=rid,
            force_unpin=True,
        )
