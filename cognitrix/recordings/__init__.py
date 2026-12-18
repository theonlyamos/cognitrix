"""Video recordings of what an agent did on a computer.

A task run a person started is recorded while it goes (a scheduler or system
run with no person behind it is not); a chat turn only when its chat has ``record``
on (the chat settings PATCH, or the Record Screen tool when the person asks
the agent). The recorder (the browser extension, the desktop app, or the
sandbox's ffmpeg on the server) calls ``start``, sends the video in pieces
(``append``) and calls ``finish``; over HTTP that is
cognitrix/api/routes/recordings.py, and a server-side recorder calls these
functions directly. A run or turn that ends finishes any recording still open
(``finish_open``). Starting and stopping are told on the chat's or run's live
stream as ``{"type": "recording", "id", "state": "started"|"stopped"}``.

Files: ``settings.workdir/recordings/<safe user id>/<id>.<webm|mp4>``. Kept for
``KEEP_DAYS`` (``prune``, run by the attachment maintenance sweep) and deleted
with their task, chat or account.

Persistence rule: ``save()`` once at creation; later writes are partial
``update_one`` calls (``save()`` writes the whole row).
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cognitrix.db import Model

logger = logging.getLogger('cognitrix.recordings')

KEEP_DAYS = 14
MAX_SECONDS = 3600
"""Longest recording a recorder should make (told to it by ``start``)."""
DESKTOP_STALE_AFTER = timedelta(seconds=MAX_SECONDS) + timedelta(minutes=10)
"""How long a desktop (or browser) recording may stay open before it is taken
as abandoned: the longest recording plus time to upload."""
BROWSER_FLUSH = timedelta(minutes=3)
"""How long a browser recording may go without a piece once its run or turn
has ended before the server closes it. The extension keeps a run's tabs for 90 s
between steps, waits up to 10 s for its recorder to stop and then sends the
last piece and finishes the recording itself."""
MAX_BYTES = 500 * 1024 * 1024
"""Most one recording may grow to; pieces past it are refused (413)."""
MAX_CHUNK_BYTES = 16 * 1024 * 1024
MAX_BYTES_PER_PERSON = 5 * 1024 * 1024 * 1024
"""Most all of one person's kept recordings may take together; pieces past it
are refused (413) until older ones are deleted or pruned."""
SOURCES = ('browser', 'desktop', 'sandbox')
SCREEN_SOURCES = ('desktop', 'sandbox')
"""Recorded by ffmpeg where the screen is and uploaded whole after it stops
(computer/run_video.py): 'desktop' a paired computer, 'sandbox' the sandbox desktop."""
_ID = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
_EXT = {'video/webm': 'webm', 'video/mp4': 'mp4'}


class Recording(Model):
    user_id: str
    source: str
    """'browser' | 'desktop' | 'sandbox'."""
    run_id: str = ''
    task_id: str = ''
    chat_id: str = ''
    started_at: str = ''
    ended_at: str = ''
    """Naive UTC 'YYYY-MM-DD HH:MM:SS'; '' while recording."""
    status: str = 'recording'
    """'recording' | 'ready' | 'failed'."""
    duration_s: float = 0.0
    size: int = 0
    chunks: int = 0
    """Pieces received: the next piece's number."""
    mime: str = ''
    """'video/webm' or 'video/mp4', from the first piece."""
    path: str = ''
    """The file's name in the person's recordings folder."""
    touched_at: str = ''
    """When the last piece came (naive UTC, like ``started_at``)."""
    stop_at: str = ''
    """When recording was turned off for its chat: its recorder is told to
    stop (``wants_stop``) and pieces still on their way are taken until it
    finishes or ``BROWSER_FLUSH`` passes."""
    incomplete: bool = False
    """Ready, but not all of the video reached the server."""


MODELS = (Recording,)


class Refused(Exception):
    """``status``: the HTTP status the routes answer with."""

    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status, self.reason = status, reason


def _now(delta: timedelta = timedelta()) -> str:
    return (datetime.now(UTC).replace(tzinfo=None) + delta).strftime('%Y-%m-%d %H:%M:%S')


def _iso(stamp: str) -> str:
    return stamp.replace(' ', 'T') + 'Z' if stamp else ''


def _root() -> Path:
    from cognitrix.config import settings
    return Path(settings.workdir) / 'recordings'


def _folder(user_id: str) -> Path:
    safe = re.sub(r'[^A-Za-z0-9_-]', '_', str(user_id))[:80] or '_'
    return _root() / safe


def file_of(rec: Recording) -> Path | None:
    """The recording's file, built from its id (never from a stored path)."""
    if not _ID.match(str(rec.id or '')) or rec.mime not in _EXT:
        return None
    return _folder(rec.user_id) / f'{rec.id}.{_EXT[rec.mime]}'


def view(rec: Recording) -> dict[str, Any]:
    return {'id': rec.id, 'source': rec.source, 'run_id': rec.run_id, 'chat_id': rec.chat_id,
            'started_at': _iso(rec.started_at), 'duration_s': rec.duration_s, 'size': rec.size,
            'mime': rec.mime, 'status': rec.status, 'incomplete': bool(rec.incomplete)}


def wants_stop(rec: Recording) -> bool:
    """Should its recorder stop taking video now (finished, or turned off)?"""
    return rec.status != 'recording' or bool(rec.stop_at)


def _mime(data: bytes) -> str:
    if data[:4] == b'\x1a\x45\xdf\xa3':
        return 'video/webm'
    if data[4:8] == b'ftyp':
        return 'video/mp4'
    return ''


# ---------------------------------------------------------------- who records what

_ACTIVE_RUN = ('queued', 'running')


async def _run_of(user_id: str, run_id: str) -> Any:
    """The person's task run while it is going, or None (unknown, not theirs,
    ended, or its task deleted): nothing new is recorded for it then."""
    from cognitrix.tasks.base import Task
    from cognitrix.tasks.run import TaskRun

    run = await TaskRun.get(run_id)
    if run is None:
        return None
    task = await Task.get(run.task_id)
    if task is None or getattr(task, 'deleted_at', None):
        return None
    if str(getattr(run.status, 'value', run.status) or '') not in _ACTIVE_RUN:
        return None
    owners = {str(run.requested_by or ''), str(getattr(task, 'owner_id', '') or '')} - {''}
    return run if str(user_id) in owners else None


async def _task_records(run: Any) -> bool:
    """Is recording on for the run's task (its ``record`` switch)?"""
    from cognitrix.tasks.base import Task

    task = await Task.get(run.task_id)
    return getattr(task, 'record', True) is not False


async def _chat_of(user_id: str, chat_id: str) -> Any:
    from cognitrix.sessions.base import Session

    session = await Session.get(chat_id)
    return session if session is not None and str(getattr(session, 'user_id', '') or '') == str(user_id) else None


async def should_record(user_id: str, run_id: str | None = None, chat_id: str | None = None) -> bool:
    """Task runs record while they are going; a chat when its ``record`` is
    on. False for anything that isn't this person's."""
    if not user_id:
        return False
    if run_id:
        run = await _run_of(user_id, run_id)
        return run is not None and await _task_records(run)
    if chat_id:
        session = await _chat_of(user_id, chat_id)
        return bool(session is not None and getattr(session, 'record', False))
    return False


async def whole_screen_allowed(user_id: str, chat_id: str | None = None) -> bool:
    """Did the person allow (on the Record Screen card) recording a paired
    computer's whole screen in this chat? Its own Record the screen switch
    allows it otherwise (computer/paired/connector.py)."""
    if not user_id or not chat_id:
        return False
    session = await _chat_of(user_id, chat_id)
    return bool(session is not None and getattr(session, 'record', False)
                and getattr(session, 'record_whole_screen', False))


# ---------------------------------------------------------------- recording

async def start(user_id: str, *, source: str, run_id: str | None = None, chat_id: str | None = None) -> Recording:
    """Start a recording of a run or chat. Raises ``Refused`` (404 not theirs,
    409 recording is off, 400 a bad request)."""
    if source not in SOURCES or bool(run_id) == bool(chat_id):
        raise Refused(400, 'Give a source and one of run_id or chat_id.')
    task_id = ''
    if run_id:
        run = await _run_of(user_id, run_id)
        if run is None:
            raise Refused(404, 'Run not found.')
        if not await _task_records(run):
            raise Refused(409, 'Recording is off for this task.')
        task_id = str(run.task_id)
    else:
        session = await _chat_of(user_id, chat_id or '')
        if session is None:
            raise Refused(404, 'Chat not found.')
        if not getattr(session, 'record', False):
            raise Refused(409, 'Recording is off for this chat.')
    rec = Recording(user_id=str(user_id), source=source, run_id=str(run_id or ''), task_id=task_id,
                    chat_id=str(chat_id or ''), started_at=_now())
    await rec.save()
    await announce(rec, 'started')
    return rec


async def owned(user_id: str, recording_id: str) -> Recording | None:
    if not user_id or not _ID.match(str(recording_id or '')):
        return None
    rec = await Recording.get(recording_id)
    return rec if rec is not None and rec.user_id == str(user_id) else None


async def append(rec: Recording, n: int, data: bytes) -> Recording:
    """Add piece ``n`` (0, 1, ...) to the file. A piece already taken is
    accepted again without writing it twice (a resend after a lost answer).

    The piece is claimed (only while the recording is open), written, and only
    then counted in ``size``; a recording finished or deleted while the piece
    was being written is left as it was (the file cut back to what it counts)."""
    fresh = await Recording.get(rec.id)
    if fresh is None:
        raise Refused(404, 'Recording not found.')
    rec = fresh
    if rec.status != 'recording':
        raise Refused(409, 'This recording has finished.')
    if n < rec.chunks:
        return rec
    if n != rec.chunks:
        raise Refused(409, f'Expected piece {rec.chunks}.')
    if not data:
        raise Refused(400, 'Empty piece.')
    if len(data) > MAX_CHUNK_BYTES or rec.size + len(data) > MAX_BYTES:
        raise Refused(413, 'This recording is full.')
    # ponytail: sums the person's rows on each piece; keep a running total if that gets slow.
    used = sum(int(r.size or 0) for r in await Recording.find({'user_id': rec.user_id}) or [])
    if used + len(data) > MAX_BYTES_PER_PERSON:
        raise Refused(413, 'Your recordings are using all the space they may; delete some to record more.')
    mime = rec.mime or _mime(data)
    if not mime:
        raise Refused(415, 'Send WebM or MP4 video.')
    # Claim the piece first, so two senders can't both write it, and a finished
    # recording takes nothing.
    if not await Recording.update_one({'id': rec.id, 'chunks': n, 'status': 'recording'},
                                      {'chunks': n + 1, 'mime': mime}):
        raise Refused(409, 'Piece already taken, or the recording finished; ask again.')
    before = rec.size
    rec.chunks, rec.mime = n + 1, mime
    path = file_of(rec)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'ab') as out:
            out.seek(before)
            out.truncate(before)  # anything past what is counted is from a piece that didn't finish
            out.write(data)
    except OSError:
        # The count moved on without the bytes: the file can't be trusted now.
        logger.exception('Could not write recording %s', rec.id)
        await Recording.update_one({'id': rec.id, 'status': 'recording'}, {'status': 'failed', 'ended_at': _now()})
        raise Refused(500, 'Could not store the video.') from None
    touched = _now()
    changes: dict[str, Any] = {'size': before + len(data), 'touched_at': touched}
    if n == 0:
        changes['path'] = path.name
    if not await Recording.update_one({'id': rec.id, 'chunks': n + 1, 'status': 'recording'}, changes):
        # Finished (or deleted) while this piece was written: it isn't part of it.
        current = await Recording.get(rec.id)
        _cut(path, current.size if current is not None else None)
        raise Refused(409, 'This recording has finished.')
    rec.size, rec.touched_at = before + len(data), touched
    if n == 0:
        rec.path = path.name
    return rec


def _cut(path: Path, size: int | None) -> None:
    """Cut the file back to ``size`` bytes, or delete it (None: its record is gone)."""
    try:
        if size is None or size <= 0:
            path.unlink(missing_ok=True)
        else:
            with open(path, 'r+b') as fh:
                fh.truncate(size)
    except OSError:
        logger.debug('Could not cut back %s', path, exc_info=True)


async def finish(rec: Recording, duration_s: float | None = None, complete: bool = True) -> Recording:
    """End a recording: 'ready' with video, 'failed' without. ``complete``
    False: the recorder knows part of it never arrived (``incomplete``).
    Repeating it is harmless."""
    rec = await Recording.get(rec.id) or rec  # the counted size, not a copy's
    if rec.status != 'recording':
        return rec
    status = 'ready' if rec.size > 0 else 'failed'
    changes: dict[str, Any] = {'status': status, 'ended_at': _now()}
    if not complete and status == 'ready':
        changes['incomplete'] = True
    if duration_s is not None and duration_s >= 0:
        changes['duration_s'] = min(float(duration_s), float(MAX_SECONDS * 4))
    elif rec.started_at:
        started = datetime.strptime(rec.started_at, '%Y-%m-%d %H:%M:%S')
        changes['duration_s'] = max(0.0, (datetime.now(UTC).replace(tzinfo=None) - started).total_seconds())
    if await Recording.update_one({'id': rec.id, 'status': 'recording'}, changes):
        for key, value in changes.items():
            setattr(rec, key, value)
        await announce(rec, 'stopped')
    return await Recording.get(rec.id) or rec


async def finish_open(*, run_id: str = '', chat_id: str = '', now: bool = False) -> int:
    """Finish what a recorder left open when its run or chat turn ended.

    Browser recorders send their last piece and finish the recording
    themselves a little after the run or turn ends: theirs are closed only once
    they have sent nothing for ``BROWSER_FLUSH`` counted from now. ``now``
    (recording was turned off): browser recorders are told to stop at once
    (``stop_at``), and closed the same way. Screen recorders upload after the
    run ends and finish it themselves (computer/run_video.py); closing one here
    would fail it empty, so only abandoned ones are. Returns how many were
    finished now."""
    scope = {'run_id': str(run_id)} if run_id else {'chat_id': str(chat_id)} if chat_id else None
    if scope is None:
        return 0
    stale = _now(-DESKTOP_STALE_AFTER)
    since = _now()
    rows, later = [], []
    for rec in await Recording.find({**scope, 'status': 'recording'}) or []:
        if rec.source in SCREEN_SOURCES:
            if _abandoned(rec, stale):
                rows.append(rec)
        elif rec.source == 'browser':
            if now and not rec.stop_at:
                await Recording.update_one({'id': rec.id, 'status': 'recording'}, {'stop_at': since})
            later.append(str(rec.id))
        else:
            rows.append(rec)
    for rec in rows:
        await finish(rec, _rescued_duration(rec) if rec.source in SCREEN_SOURCES else None)
    if later:
        _spawn(_finish_when_quiet(later, since))
    return len(rows)


def _quiet(rec: Recording, since: str) -> bool:
    """A browser recording that has sent nothing for ``BROWSER_FLUSH`` since
    ``since`` (its run or turn ending) or its last piece, whichever is later."""
    return max(rec.touched_at or '', since) < _now(-BROWSER_FLUSH)


async def _finish_when_quiet(ids: list[str], since: str) -> None:
    """Close browser recordings whose run or turn ended once their recorder
    has stopped sending, if it never finished them itself. Never raises."""
    try:
        while ids:
            await asyncio.sleep(BROWSER_FLUSH.total_seconds())
            waiting = []
            for rec_id in ids:
                rec = await Recording.get(rec_id)
                if rec is None or rec.status != 'recording':
                    continue
                if _quiet(rec, since):
                    await finish(rec)
                else:
                    waiting.append(rec_id)
            ids = waiting
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug('Could not close browser recordings %s', ids, exc_info=True)


def _abandoned(rec: Recording, stale: str) -> bool:
    """A recording open so long its recorder can't still be recording or uploading."""
    return not rec.started_at or rec.started_at < stale


def _rescued_duration(rec: Recording) -> float | None:
    """Start-until-now for a recording its recorder never finished, capped at the
    longest one it could have made (``MAX_SECONDS``)."""
    if not rec.started_at:
        return None
    started = datetime.strptime(rec.started_at, '%Y-%m-%d %H:%M:%S')
    return min(float(MAX_SECONDS), max(0.0, (datetime.now(UTC).replace(tzinfo=None) - started).total_seconds()))


async def finish_abandoned() -> int:
    """Finish desktop and browser recordings of any run or chat left open past
    ``DESKTOP_STALE_AFTER``. A run calls ``finish_open`` only once, as it ends,
    when such a recording is still fresh (and a server restart loses the wait
    for a browser one); the maintenance sweep calls this."""
    stale = _now(-DESKTOP_STALE_AFTER)
    rows = [rec for rec in await Recording.find({'status': 'recording'}) or [] if _abandoned(rec, stale)]
    for rec in rows:
        await finish(rec, _rescued_duration(rec))
    return len(rows)


def finish_open_soon(*, chat_id: str) -> None:
    """``finish_open`` from code that can't wait (a chat turn's sync finish)."""
    _spawn(finish_open(chat_id=chat_id))


def _spawn(coro: Any) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        coro.close()
        return
    task = loop.create_task(coro)
    _pending.add(task)
    task.add_done_callback(_pending.discard)


_pending: set[asyncio.Task] = set()


async def turned_off(chat_id: str) -> None:
    """Recording was turned off for a chat: stop its screen videos made in this
    process now (saved in the background, keeping what was recorded; a recorder
    in another process sees the stored chat within a few seconds, see
    computer/run_video.py) and tell its browser recorders to stop (``stop_at``,
    read by the extension with each piece and every few seconds). Never raises."""
    try:
        from cognitrix.computer import run_video
        run_video.end_chat(chat_id, 'recording turned off')
        await finish_open(chat_id=str(chat_id), now=True)
    except Exception:
        logger.debug('Could not stop the recordings of chat %s', chat_id, exc_info=True)


# ---------------------------------------------------------------- live events

# The emitter of each task run executing in this process (tasks/orchestrator.py).
run_emitters: dict[str, Any] = {}


async def announce(rec: Recording, state: str) -> None:
    """``{"type": "recording", "id", "state"}`` on the chat's or run's live stream. Never raises."""
    event = {'type': 'recording', 'id': rec.id, 'state': state}
    try:
        if rec.chat_id:
            from cognitrix.sessions import runs as chat_runs
            run = chat_runs.get_run(rec.user_id, rec.chat_id)
            if run is not None and run.running:
                if run.live_emit is not None:  # the page's stream and the run log, tagged
                    await run.live_emit(event)
                else:
                    run.record({**event, 'session_id': rec.chat_id})
        elif rec.run_id and rec.run_id in run_emitters:
            # ponytail: only when the run executes in this process; a worker elsewhere misses it.
            await run_emitters[rec.run_id].emit('recording', data=event)
    except Exception:
        logger.debug('Could not tell the stream about recording %s', rec.id, exc_info=True)


# ---------------------------------------------------------------- reading, deleting

async def listing(user_id: str, *, run_id: str = '', chat_id: str = '') -> list[Recording]:
    if not user_id or not (run_id or chat_id):
        return []
    scope = {'run_id': str(run_id)} if run_id else {'chat_id': str(chat_id)}
    return list(await Recording.find({**scope, 'user_id': str(user_id)}) or [])


async def _delete(rows: list[Recording]) -> int:
    for rec in rows:
        path = file_of(rec)
        try:
            if path is not None:
                path.unlink(missing_ok=True)
        except OSError:
            logger.debug('Could not delete %s', path, exc_info=True)
        await Recording.delete_many({'id': rec.id})
    return len(rows)


async def remove_for(*, task_id: str = '', run_id: str = '', chat_id: str = '') -> int:
    """Delete the recordings of a task (all its runs), a run or a chat."""
    scope = ({'task_id': str(task_id)} if task_id else {'run_id': str(run_id)} if run_id
             else {'chat_id': str(chat_id)} if chat_id else None)
    return await _delete(list(await Recording.find(scope) or [])) if scope else 0


async def remove_all(user_id: str) -> int:
    """Delete every recording of a person, rows and files (their account is being removed)."""
    if not user_id:
        return 0
    count = await _delete(list(await Recording.find({'user_id': str(user_id)}) or []))
    folder = _folder(user_id)
    try:
        for path in folder.iterdir():
            path.unlink(missing_ok=True)
        folder.rmdir()
    except OSError:
        pass
    return count


async def prune() -> int:
    """Delete recordings started more than ``KEEP_DAYS`` ago, and files that
    old left without a record."""
    # ponytail: reads every row; filter in the query if recordings get numerous.
    cutoff = _now(-timedelta(days=KEEP_DAYS))
    old = [r for r in await Recording.find() or [] if r.started_at and r.started_at < cutoff]
    count = await _delete(old)
    limit = (datetime.now(UTC) - timedelta(days=KEEP_DAYS)).timestamp()
    try:
        for folder in _root().iterdir():
            for path in folder.iterdir():
                if path.is_file() and path.stat().st_mtime < limit:
                    path.unlink(missing_ok=True)
    except OSError:
        pass
    return count
