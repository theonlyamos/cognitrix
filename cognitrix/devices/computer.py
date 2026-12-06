"""Use another device of the group as a computer.

A device of the person's group can lend itself as a computer to the others,
like a paired PC (cognitrix/computer/paired): a chat on the laptop picks the
VPS in the computer chip, and Bash, Read, Write, Edit, Glob, Grep (and the
window tools, if allowed) run on the VPS, inside the folders it shares.

The limits live on the device that lends itself, in its own settings
(``computer`` in the devices folder's settings.json, never synced): which
folders, which powers (files, commands, apps), paused or not. Off until the
person shares a folder there.

On the device that uses it, an online group device that lends itself is a
connection in the paired-PC hub (``dev:<device id>``), so everything built
for paired PCs (the chip, approvals, undo, the screen, task runs waiting for
it) works the same. Its calls go over the group's sync connection
(devices/calls.py) instead of a PC's own socket.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from cognitrix.devices.calls import CallError, op

logger = logging.getLogger('cognitrix.devices')

PREFIX = 'dev:'
# What a group device can lend: no terminal, no tasks power (tasks have their
# home device), no linked-browser powers.
LENDABLE = ('files', 'commands', 'apps')
OFFER_TIMEOUT_S = 15.0
CALL_SLACK_S = 30.0

_tasks: set[asyncio.Task] = set()


def is_group_device(device_id: Any) -> bool:
    return str(device_id or '').startswith(PREFIX)


def peer_of(device_id: Any) -> str:
    return str(device_id)[len(PREFIX):] if is_group_device(device_id) else ''


def _svc():
    from cognitrix.devices import service as service_module

    return service_module._service  # noqa: SLF001 - None when sync never started


# -- on the device that lends itself ----------------------------------------------


def _home(svc: Any = None) -> Any:
    if svc is not None:
        return svc.home
    svc = _svc()
    if svc is not None:
        return svc.home
    from cognitrix.devices.identity import home

    return home()


def settings(svc: Any = None) -> dict[str, Any]:
    """This device's offer: {folders: [{path, writable}], powers: [...], paused}."""
    from cognitrix.computer.paired import clean_folders

    raw = _home(svc).settings().get('computer')
    raw = raw if isinstance(raw, dict) else {}
    return {'folders': clean_folders(raw.get('folders')),
            'powers': [p for p in LENDABLE if p in set(raw.get('powers') or [])],
            'paused': bool(raw.get('paused'))}


def save_settings(*, folders: Any = None, powers: Any = None, paused: Any = None, svc: Any = None) -> dict[str, Any]:
    """Change this device's offer. Folders must exist here. Returns the new offer."""
    from cognitrix.computer.paired import clean_folders

    svc = svc or _svc()
    current = settings(svc)
    if folders is not None:
        cleaned = []
        for item in clean_folders(folders):
            path = Path(item['path']).expanduser()
            if not path.is_absolute() or not path.is_dir():
                raise ValueError(f"{item['path']} isn't a folder on this device.")
            cleaned.append({'path': str(path.resolve()), 'writable': item['writable']})
        current['folders'] = cleaned
    if powers is not None:
        current['powers'] = [p for p in LENDABLE if p in {str(v) for v in powers or []}]
    if paused is not None:
        current['paused'] = bool(paused)
    data = _home(svc).settings()
    data['computer'] = current
    _home(svc).save_settings(data)
    _tell_peers(svc)
    return current


def offer(svc: Any = None) -> dict[str, Any]:
    """What the other devices see: nothing usable without a shared folder."""
    import platform

    out = settings(svc)
    if not out['folders']:
        out['powers'] = []
    return {**out, 'platform': platform.system() or ''}


def _config(svc: Any = None) -> dict[str, Any]:
    """The offer as the paired-PC connector's config (connector.run_call)."""
    out = settings(svc)
    return {**out, 'device_id': PREFIX + _home(svc).identity().id}


def _tell_peers(svc: Any) -> None:
    if svc is None:
        return
    for peer in list(svc.channels):
        _spawn(_notify(svc, peer))


async def _notify(svc: Any, peer: str) -> None:
    with contextlib.suppress(CallError, Exception):
        await svc.call(peer, 'computer_changed', {}, timeout=OFFER_TIMEOUT_S)


def _serving() -> Any:
    from cognitrix.devices.calls import serving_device

    return serving_device.get()


@op('computer_offer')
async def _computer_offer(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    return offer(_serving())


@op('computer_call')
async def _computer_call(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    """One tool call from a device of the group, within this device's offer."""
    from cognitrix.computer.paired import connector

    message = args.get('message') if isinstance(args.get('message'), dict) else {}
    cfg = _config(_serving())
    if not cfg['folders']:
        cfg['powers'] = []  # nothing is lent until a folder is shared
    return await connector.run_call(cfg, message)


# -- on the device that uses it ---------------------------------------------------


class _Socket:
    """Stands in for a paired PC's WebSocket in the hub: each call goes over
    the group's sync connection, and its result comes back to the hub."""

    def __init__(self, svc: Any, peer: str):
        self.svc = svc
        self.peer = peer
        self.conn: Any = None

    async def send_text(self, text: str) -> None:
        message = json.loads(text)
        if message.get('type') != 'call':
            return
        _spawn(self._call(message))

    async def _call(self, message: dict[str, Any]) -> None:
        from cognitrix.computer.paired.hub import hub

        call_id = message.get('id')
        svc = self.svc
        try:
            if svc.engine is None:
                raise CallError('offline', 'This device is no longer in a device group.')
            from cognitrix.computer.paired import DEFAULT_CALL_TIMEOUT_S

            # The hub keeps the tool's own deadline; this one only stops a
            # call the other device stopped answering about.
            reply = await svc.call(self.peer, 'computer_call', {'message': message},
                                   timeout=DEFAULT_CALL_TIMEOUT_S + CALL_SLACK_S)
            if not isinstance(reply, dict):
                raise CallError('failed', 'The device sent an unexpected answer.')
        except CallError as exc:
            reply = {'type': 'result', 'ok': False, 'error': 'failed', 'message': exc.message}
            if exc.code == 'offline':
                reply.update(error='offline_now')
        reply['id'] = call_id
        if self.conn is not None:
            hub.answer(self.conn, reply)

    async def close(self, code: int = 1000) -> None:
        return None


async def connected(svc: Any, peer: str) -> None:
    """A group device came online: if it lends itself, it's a computer here."""
    from cognitrix.computer.paired.hub import Connection, hub

    if svc is None or svc.engine is None:
        return
    try:
        lent = await svc.call(peer, 'computer_offer', {}, timeout=OFFER_TIMEOUT_S)
    except CallError as exc:
        if exc.code != 'unknown':  # an older device lends nothing
            logger.debug('No computer offer from %s: %s', peer, exc.message)
        lent = None
    device_id = PREFIX + peer
    old = hub.get(device_id)
    if not isinstance(lent, dict) or peer not in svc.channels or not lent.get('powers'):
        if old is not None:
            hub.unregister(old)
        return
    from cognitrix.computer.paired import clean_folders

    if old is not None:
        old.folders = clean_folders(lent.get('folders'))
        old.powers = [p for p in LENDABLE if p in set(lent.get('powers') or [])]
        old.paused = bool(lent.get('paused'))
        old.platform = str(lent.get('platform') or '')[:40]
        old.name = svc.device_name(peer)
        return
    socket = _Socket(svc, peer)
    conn = Connection(device_id=device_id, user_id=str(svc.engine.owner), name=svc.device_name(peer),
                      socket=socket, loop=asyncio.get_running_loop(),
                      platform=str(lent.get('platform') or '')[:40],
                      folders=clean_folders(lent.get('folders')),
                      powers=[p for p in LENDABLE if p in set(lent.get('powers') or [])],
                      paused=bool(lent.get('paused')))
    socket.conn = conn
    replaced = hub.register(conn)
    if replaced is not None and replaced is not conn:
        replaced.closed = True
        replaced.fail_pending(f'{conn.name} reconnected.')


def disconnected(peer: str) -> None:
    from cognitrix.computer.paired.hub import hub

    conn = hub.get(PREFIX + peer)
    if conn is not None:
        hub.unregister(conn)


def on_connect(svc: Any, peer: str) -> None:
    _spawn(connected(svc, peer))


@op('computer_changed')
async def _computer_changed(peer: str, args: dict[str, Any], send) -> bool:
    _spawn(connected(_serving(), peer))
    return True


def _spawn(coro) -> None:
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:
        coro.close()
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def records(user_id: Any) -> list[Any]:
    """The group's devices that lend themselves to ``user_id`` (its owner),
    as paired-device rows: online ones only, since only they can work."""
    from cognitrix.computer.paired.hub import hub

    svc = _svc()
    if svc is None or svc.engine is None or str(svc.engine.owner) != str(user_id or ''):
        return []
    out = []
    for peer in list(svc.channels):
        conn = hub.get(PREFIX + peer)
        if conn is not None:
            out.append(_record(conn))
    return out


async def lookup(user_id: Any, device_id: Any) -> Any:
    """``record``, also from a task worker: device sync runs only in the web
    process, so a worker asks it (signed relay) for the owner's device."""
    from cognitrix.computer.paired.hub import hub

    if _svc() is not None or hub.serving:
        return record(user_id, device_id)
    from cognitrix.computer.paired import relay

    try:
        reply = await relay.send('group_device', {'user_id': str(user_id or ''), 'device_id': str(device_id or '')},
                                 timeout=10)
    except Exception:  # noqa: BLE001 - no web process to ask: not known here
        logger.debug('Could not ask the web process about %s', device_id, exc_info=True)
        return None
    row = reply.get('device') if isinstance(reply, dict) else None
    return SimpleNamespace(**row) if isinstance(row, dict) and row.get('id') == str(device_id) else None


def record_fields(row: Any) -> dict[str, Any] | None:
    """A record as plain fields, for the relay."""
    return dict(vars(row)) if row is not None else None


def record(user_id: Any, device_id: Any) -> Any:
    from cognitrix.computer.paired.hub import hub

    svc = _svc()
    if svc is None or svc.engine is None or str(svc.engine.owner) != str(user_id or ''):
        return None
    peer = peer_of(device_id)
    rows = {d['id']: d for d in svc.engine.devices()}
    row = rows.get(peer)
    if row is None or row.get('removed_at'):
        return None
    conn = hub.get(device_id)
    if conn is not None:
        return _record(conn)
    # Offline (or lends nothing now): known by name, so a chat set to it says where it is.
    return SimpleNamespace(id=str(device_id), user_id=str(user_id), name=str(row.get('name') or peer),
                           platform=str(row.get('platform') or ''), version=str(row.get('version') or ''),
                           paired_at=str(row.get('added_at') or ''), last_seen_at='', paused=False,
                           folders_json='[]', powers='', client='device', tailnet_node='', any_site=False)


def _record(conn: Any) -> Any:
    svc = _svc()
    row = next((d for d in svc.engine.devices() if PREFIX + d['id'] == conn.device_id), {}) if svc else {}
    return SimpleNamespace(id=conn.device_id, user_id=conn.user_id, name=conn.name, platform=conn.platform,
                           version=str(row.get('version') or ''), paired_at=str(row.get('added_at') or ''),
                           last_seen_at='', paused=conn.paused, folders_json=json.dumps(conn.folders),
                           powers=','.join(conn.powers), client='device', tailnet_node='', any_site=False)
