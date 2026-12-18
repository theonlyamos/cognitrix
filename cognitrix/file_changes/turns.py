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


def _looks_binary(value: str | None) -> bool:
    return isinstance(value, str) and '\x00' in value[:8192]


def _is_oversized(value: str | None) -> bool:
    return isinstance(value, str) and len(value) > snapshots.MAX_TEXT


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
        is_binary = bool(change.binary) or _looks_binary(change.before) or _looks_binary(change.after)
        is_too_big = bool(change.too_big) or _is_oversized(change.before) or _is_oversized(change.after)
        strip_bodies = is_binary or is_too_big
        fields: dict[str, Any] = {
            'after': '' if strip_bodies else (change.after or ''),
            'deleted': change.after is None,
            'binary': is_binary,
            'too_big': is_too_big,
            'updated': now(),
        }
        if row is None:
            if change.before is None and change.after is None:
                continue
            await FileChange(session_id=snap.session_id, user_id=snap.user_id, agent_id=snap.agent_id,
                             task_id=snap.task_id, location=snap.where, device_id=snap.device_id,
                             path=change.path,
                             before='' if strip_bodies else (change.before or ''),
                             existed=change.before is not None,
                             **fields).save()
            continue
        if not row.existed and change.after is None:
            # Made and deleted again in this chat: nothing is left to review.
            await FileChange.delete_many({'id': row.id})
            continue
        # Preserve an already-captured small `before` body across temporary
        # oversized/binary turns so Undo can still restore the real original text.
        # If `before` was never captured (or stripped on a previously binary/too_big
        # existing file, or a legacy row still held corrupt/oversized `before`),
        # keep binary/too_big sticky so Undo refuses instead of blanking the file.
        row_before_corrupt = _looks_binary(row.before) or _is_oversized(row.before)
        if row_before_corrupt:
            is_binary = is_binary or _looks_binary(row.before)
            is_too_big = is_too_big or _is_oversized(row.before)
            fields['before'] = ''
        elif row.existed and not row.before and (row.binary or row.too_big):
            is_binary = is_binary or bool(row.binary)
            is_too_big = is_too_big or bool(row.too_big)
        if is_binary or is_too_big:
            fields['after'] = ''
            fields['binary'] = is_binary
            fields['too_big'] = is_too_big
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
