"""Before and after each turn: compare the chat's folders on a real computer
with their baseline (snapshots.py) and keep what changed as ``FileChange``
rows, so the changes view shows every change made on this machine or a
paired PC, not only the ones Write and Edit made: shell commands and coding
agent CLIs (Claude Code, Codex, Gemini...) included.

The sandbox keeps its own record (service._sandbox_source), so sandbox turns
are left out here. Any problem only skips the comparison: it never gets in
the way of the turn.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any

from cognitrix.file_changes import snapshots
from cognitrix.file_changes.models import LOCAL, PC, FileChange

logger = logging.getLogger('cognitrix.log')

PC_TEXT_CALLS = 80   # files whose texts a PC is asked for after one turn
BEGIN_WAIT = 15      # seconds a turn waits for its baseline before it goes on without one
FINISH_WAIT = 90     # seconds the end of a turn waits for the comparison


@dataclass
class TurnSnapshot:
    session_id: str
    user_id: str = ''
    agent_id: str = ''
    task_id: str = ''
    where: str = LOCAL
    device_id: str = ''
    roots: list[str] = field(default_factory=list)
    device_ctx: dict[str, Any] = field(default_factory=dict)
    started: str = ''


def _writable_roots(folders: Any) -> list[str]:
    roots = []
    for f in folders or ():
        if getattr(f, 'writable', getattr(f, 'access', '') == 'write'):
            path = str(getattr(f, 'path', '') or '')
            if path:
                roots.append(path)
    return roots


async def start(session: Any, agent: Any, interface: str, tool_context: Any, turn_folders: list,
                inherited_folders: tuple, turn_sandbox: bool, turn_device: Any) -> TurnSnapshot | None:
    """Take (or bring up to date) the baseline of the folders this turn works
    in on a real computer. None when the turn isn't compared."""
    try:
        if interface not in ('web', 'ws', 'task') or not getattr(session, 'id', None):
            return None
        if getattr(tool_context, 'restricted', False) or getattr(tool_context, 'sandbox', False) \
                or getattr(tool_context, 'device_host', False):
            return None
        # The last turn's comparison first: a new baseline taken before it
        # ends would take that turn's changes in as if they were always there.
        await settled(str(session.id))
        from cognitrix.file_changes.record import now
        snap = TurnSnapshot(
            session_id=str(session.id),
            user_id=str(getattr(tool_context, 'user_id', None) or session.user_id or ''),
            agent_id=str(getattr(agent, 'id', '') or ''),
            task_id=str(getattr(tool_context, 'task_id', None) or getattr(session, 'task_id', '') or ''),
            started=now(),
        )
        if isinstance(turn_device, dict) and turn_device.get('id'):
            if turn_device.get('read_only') or getattr(tool_context, 'device_read_only', False):
                return None
            from cognitrix.computer.paired.turn import _project_folders
            snap.where = PC
            snap.device_id = str(turn_device['id'])
            snap.device_ctx = {'session_id': snap.session_id, 'agent_id': snap.agent_id,
                               'task_id': snap.task_id or None, **_project_folders()}
            out = await asyncio.wait_for(_pc_call(snap, {'action': 'begin'}), timeout=BEGIN_WAIT)
            return snap if out is not None else None
        if turn_sandbox:
            return None
        snap.roots = _writable_roots(inherited_folders or turn_folders)
        if not snap.roots:
            return None
        # The baseline keeps being taken in the background when it is slow;
        # this turn just isn't compared, and the next one is.
        await asyncio.wait_for(asyncio.shield(asyncio.to_thread(snapshots.begin, snap.session_id, snap.roots)),
                               timeout=BEGIN_WAIT)
        return snap
    except TimeoutError:
        logger.info('The chat folders baseline is taking long; this turn goes on without it')
        return None
    except Exception:
        logger.debug('Could not take the baseline of the chat folders', exc_info=True)
        return None


# Comparisons still running after their turn ended, by chat. The turn no
# longer waits for its comparison (seconds of git on big folders showed as
# "Still working…" under a finished reply); the chat's next turn and its
# changes view wait for it instead (settled).
_PENDING: dict[str, asyncio.Task] = {}


def finish_later(snap: TurnSnapshot | None) -> None:
    """Compare after the turn has ended, off the turn."""
    if snap is None:
        return
    task = asyncio.get_running_loop().create_task(finish(snap))
    _PENDING[snap.session_id] = task

    def done(t: asyncio.Task) -> None:
        if _PENDING.get(snap.session_id) is t:
            _PENDING.pop(snap.session_id, None)

    task.add_done_callback(done)


async def settled(session_id: str, wait: float = FINISH_WAIT * 3) -> None:
    """Wait (up to ``wait`` seconds) for the chat's last comparison."""
    task = _PENDING.get(str(session_id))
    if task is None or task.done():
        return
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=wait)
    except Exception:  # noqa: BLE001 - a slow or failed comparison only skips
        logger.debug('The last folder comparison of chat %s did not finish in time', session_id)


async def finish(snap: TurnSnapshot | None) -> int:
    """Compare again and keep what changed. The number of changed files."""
    if snap is None:
        return 0
    import time
    began = time.monotonic()
    try:
        if snap.where == PC:
            changes = await asyncio.wait_for(_pc_changes(snap), timeout=FINISH_WAIT * 3)
        else:
            changes = await asyncio.wait_for(
                asyncio.shield(asyncio.to_thread(snapshots.finish, snap.session_id, True, snap.roots)),
                timeout=FINISH_WAIT)
        await keep(snap, changes)
        took = time.monotonic() - began
        if took > 20:
            logger.warning('Comparing the folders of chat %s after its turn took %.0fs', snap.session_id, took)
        return sum(1 for c in changes if not c.same)
    except Exception:
        logger.debug('Could not compare the chat folders with their baseline', exc_info=True)
        return 0


def _key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


async def keep(snap: TurnSnapshot, changes: list[snapshots.Change]) -> None:
    """Changes as ``FileChange`` rows: the text from before stays the first
    one the chat saw; a file that went back to how it was has no row."""
    from cognitrix.file_changes.record import now
    rows = list(await FileChange.find({'session_id': snap.session_id, 'location': snap.where,
                                       'device_id': snap.device_id}) or [])
    by_path = {_key(r.path): r for r in rows}
    seen: set[str] = set()
    for change in changes:
        key = _key(change.path)
        seen.add(key)
        row = by_path.get(key)
        if change.same:
            if row is not None:
                await FileChange.delete_many({'id': row.id})
            continue
        fields = {
            'after': change.after or '',
            'deleted': change.after is None,
            'binary': bool(change.binary),
            'too_big': bool(change.too_big),
            'updated': now(),
        }
        if row is None:
            if change.before is None and change.after is None:
                continue
            await FileChange(session_id=snap.session_id, user_id=snap.user_id, agent_id=snap.agent_id,
                             task_id=snap.task_id, location=snap.where, device_id=snap.device_id,
                             path=change.path, before=change.before or '', existed=change.before is not None,
                             **fields).save()
            continue
        if not row.existed and change.after is None:
            # Made and deleted again in this chat: nothing is left to review.
            await FileChange.delete_many({'id': row.id})
            continue
        await FileChange.update_one({'id': row.id}, fields)
    if snap.where == LOCAL:
        # A file Write made this turn that a command deleted again.
        for row in rows:
            key = _key(row.path)
            if key in seen or row.existed or (row.updated or '') < snap.started:
                continue
            if snapshots._under(os.path.normpath(row.path), [os.path.normpath(r) for r in snap.roots]) \
                    and not os.path.exists(row.path):
                await FileChange.delete_many({'id': row.id})


# ---------------------------------------------------------------------------
# A paired PC
# ---------------------------------------------------------------------------

async def _pc_call(snap: TurnSnapshot, args: dict[str, Any]) -> dict[str, Any] | None:
    """One FILE_SNAPSHOT call on the PC. None when the PC can't (offline,
    files switched off, or an older desktop app)."""
    from cognitrix.computer.paired import FILES
    from cognitrix.computer.paired.hub import DeviceUnavailable, hub
    try:
        text = await hub.call(snap.device_id, snapshots.FILE_SNAPSHOT, args, power=FILES, ctx=snap.device_ctx,
                              timeout=180)
    except DeviceUnavailable:
        return None
    if not isinstance(text, str) or text.startswith('Error'):
        return None
    try:
        out = json.loads(text)
    except ValueError:
        return None
    return out if isinstance(out, dict) else None


def _change(row: dict[str, Any]) -> snapshots.Change | None:
    path = row.get('path')
    if not isinstance(path, str) or not path:
        return None
    return snapshots.Change(path=path, before=row.get('before'), after=row.get('after'), same=bool(row.get('same')),
                            binary=bool(row.get('binary')), too_big=bool(row.get('too_big')))


async def _pc_changes(snap: TurnSnapshot) -> list[snapshots.Change]:
    out = await _pc_call(snap, {'action': 'finish'})
    if out is None:
        return []
    changes = [c for c in (_change(r) for r in (out.get('files') or []) if isinstance(r, dict)) if c]
    calls = 0
    for i, change in enumerate(changes):
        if change.same or change.binary or change.too_big:
            continue
        if calls >= PC_TEXT_CALLS:
            change.too_big = True
            continue
        calls += 1
        got = await _pc_call(snap, {'action': 'texts', 'path': change.path})
        full = _change(got) if got and not got.get('gone') else None
        if full is None:
            change.too_big = True
            continue
        changes[i] = full
    return changes
