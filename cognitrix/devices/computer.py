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
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from cognitrix.devices.calls import CallError, op

logger = logging.getLogger('cognitrix.devices')

PREFIX = 'dev:'
# What a group device can lend: no terminal, no tasks power (tasks have their
# home device), no linked-browser powers.
LENDABLE = ('files', 'commands', 'apps', 'record')
# Powers that don't require a shared folder (screen/apps and screen recording).
FOLDERLESS_POWERS = ('apps', 'record')
OFFER_TIMEOUT_S = 15.0
CALL_SLACK_S = 30.0
# An ask that got no answer (the other device was busy sending a long sync) is
# made again after these waits, while the same connection is up.
RETRY_AFTER_S = (5.0, 15.0, 45.0, 120.0)
# How long "may this install be lent" is trusted before the accounts are read again.
MAY_LEND_TTL_S = 15.0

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


def _protected(path: Path) -> bool:
    """Keys, sign-ins, system files, this install's own data or a whole
    drive: never lent, like on a paired PC (connector.check_folders). Shared
    as a folder, such a place would lose the per-file block inside it."""
    from cognitrix.common.folders import is_blocked

    try:
        return is_blocked(path)
    except Exception:  # noqa: BLE001 - a place that can't be judged isn't lent
        return True


def settings(svc: Any = None) -> dict[str, Any]:
    """This device's offer: {folders: [{path, writable}], powers: [...], paused}."""
    from cognitrix.computer.paired import clean_folders

    raw = _home(svc).settings().get('computer')
    raw = raw if isinstance(raw, dict) else {}
    # A saved folder that is a protected place now (the list of them grew, or
    # the file was edited by hand) is not lent either.
    folders = [f for f in clean_folders(raw.get('folders')) if not _protected(Path(f['path']))]
    from cognitrix.computer.paired import connector

    eligible = LENDABLE if folders else FOLDERLESS_POWERS
    return {'folders': folders,
            'powers': [p for p in eligible if p in set(raw.get('powers') or [])],
            'paused': bool(raw.get('paused')),
            # An agent's screen video is being made here right now (shown with a Stop).
            'recording': connector.screen_recording()}


def check_folders(folders: Any) -> list[dict[str, Any]]:
    """Folders to share as full, existing, allowed paths on this device, each
    once. Raises ValueError saying which one can't be shared."""
    from cognitrix.computer.paired import clean_folders

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in clean_folders(folders):
        path = Path(item['path']).expanduser()
        if not path.is_absolute():
            raise ValueError(f"{item['path']} isn't a full path.")
        try:
            real = path.resolve()
        except OSError:
            raise ValueError(f"{item['path']} can't be opened.") from None
        if not real.is_dir():
            raise ValueError(f"{item['path']} isn't a folder on this device.")
        if _protected(real):
            raise ValueError(f"{item['path']} is a protected place (keys, sign-ins, system files, Cognitrix's own "
                             "data or a whole drive), so it can't be shared.")
        key = os.path.normcase(str(real))
        if key not in seen:
            seen.add(key)
            out.append({'path': str(real), 'writable': bool(item.get('writable', True))})
    return out


def save_settings(*, folders: Any = None, powers: Any = None, paused: Any = None, stop_recording: bool = False,
                  svc: Any = None) -> dict[str, Any]:
    """Change this device's offer. Folders must exist here and not be
    protected places. Returns the new offer. A pause, the apps or record power
    switched off, or ``stop_recording`` ends any screen video here at once and
    deletes it."""
    from cognitrix.computer.paired import connector

    svc = svc or _svc()
    current = settings(svc)
    current.pop('recording', None)
    if folders is not None:
        current['folders'] = check_folders(folders)
    if powers is not None:
        current['powers'] = [p for p in LENDABLE if p in {str(v) for v in powers or []}]
    if not current['folders']:
        # Files and commands need a shared folder, and sharing one later must not
        # switch them back on by itself; apps and record don't need a folder.
        current['powers'] = [p for p in current['powers'] if p in FOLDERLESS_POWERS]
    if paused is not None:
        current['paused'] = bool(paused)
    data = _home(svc).settings()
    data['computer'] = current
    _home(svc).save_settings(data)
    if stop_recording or current['paused'] or not {'apps', 'record'} <= set(current['powers']):
        connector.stop_screen_video()
    _tell_peers(svc)
    return {**current, 'recording': connector.screen_recording()}


def offer(svc: Any = None) -> dict[str, Any]:
    """What the other devices see: files/commands need a shared folder; apps/record don't."""
    import platform

    out = settings(svc)
    if not out['folders']:
        out['powers'] = [p for p in out['powers'] if p in FOLDERLESS_POWERS]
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
    """Tell a connected device the offer changed. One that didn't hear (it was
    busy) is told again; one that reconnects asks by itself."""
    channel = svc.channels.get(peer)
    for wait in (0.0, *RETRY_AFTER_S):
        if wait:
            await asyncio.sleep(wait)
        if channel is None or svc.channels.get(peer) is not channel:
            return
        try:
            await svc.call(peer, 'computer_changed', {}, timeout=OFFER_TIMEOUT_S)
            return
        except CallError as exc:
            if exc.code in ('unknown', 'offline'):
                return  # an older device, or gone
        except Exception:  # noqa: BLE001
            logger.debug('Could not tell %s what this device lends', peer, exc_info=True)
            return


def _serving() -> Any:
    from cognitrix.devices.calls import serving_device

    return serving_device.get()


# (when asked, owner) -> answer, so a run of tool calls reads the accounts once.
_may_lend_seen: dict[str, tuple[float, bool]] = {}


async def may_lend(svc: Any) -> bool:
    """Whether this install may be lent to its group right now: the group's
    person is still here, enabled, and alone on the install or its admin.
    Asked every time something is lent, not only when the switches are saved:
    a person demoted or disabled since then stops lending."""
    import time

    if svc is None or svc.engine is None:
        return False
    if getattr(svc, '_db_path', None) is not None:
        return True  # a service on a database file of its own (tests): no accounts to ask
    owner = str(svc.engine.owner or '')
    seen = _may_lend_seen.get(owner)
    now = time.monotonic()
    if seen is not None and now - seen[0] < MAY_LEND_TTL_S:
        return seen[1]
    from cognitrix.devices import provider_keys

    try:
        allowed = bool(owner) and await provider_keys.may_share(owner)
    except Exception:  # noqa: BLE001 - not known: not lent
        logger.debug('Could not check who may lend this install', exc_info=True)
        allowed = False
    _may_lend_seen.clear()
    _may_lend_seen[owner] = (now, allowed)
    return allowed


@op('computer_offer')
async def _computer_offer(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    svc = _serving()
    out = offer(svc)
    if not await may_lend(svc):
        out.update(folders=[], powers=[])
    return out


@op('computer_call')
async def _computer_call(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    """One tool call from a device of the group, within this device's offer."""
    from cognitrix.computer.paired import connector

    message = args.get('message') if isinstance(args.get('message'), dict) else {}
    svc = _serving()
    cfg = _config(svc)
    cfg['peer'] = peer
    if not await may_lend(svc):
        cfg['powers'] = []  # nothing is lent by someone who may not lend
    elif not cfg['folders']:
        cfg['powers'] = [p for p in cfg['powers'] if p in FOLDERLESS_POWERS]
    return await connector.run_call(cfg, message)


@op('computer_tell')
async def _computer_tell(peer: str, args: dict[str, Any], send) -> bool:
    message = args.get('message') if isinstance(args.get('message'), dict) else {}
    logger.debug('Received computer notification %r from %s', message.get('type'), peer)
    return True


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
            logger.debug('Forwarding %r notification to %s', message.get('type'), self.peer)
            _spawn(self._tell(message))
            return
        task = _spawn(self._call(message))
        waiting = self.conn.pending.get(str(message.get('id') or '')) if self.conn is not None else None
        if task is not None and waiting is not None:
            # The chat stopped waiting (Stop, the tool's deadline, the device
            # stopped lending): the work stops on the other device too.
            waiting.add_done_callback(
                lambda fut, task=task: task.cancel() if fut.cancelled() or fut.exception() is not None else None)

    async def _tell(self, message: dict[str, Any]) -> None:
        svc = self.svc
        if svc is None or svc.engine is None or self.peer not in svc.channels:
            return
        try:
            await svc.call(self.peer, 'computer_tell', {'message': message}, timeout=OFFER_TIMEOUT_S)
        except CallError as exc:
            logger.debug('Notification %r to %s not delivered (%s)', message.get('type'), self.peer, exc.code)
        except Exception:  # noqa: BLE001
            logger.debug('Could not deliver notification %r to %s', message.get('type'), self.peer, exc_info=True)

    async def _call(self, message: dict[str, Any]) -> None:
        from cognitrix.computer.paired.hub import DeviceUnavailable, hub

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
            if exc.code == 'offline':
                if self.conn is not None:
                    fut = self.conn.pending.pop(str(call_id or ''), None)
                    if fut is not None and not fut.done():
                        fut.set_exception(DeviceUnavailable('offline'))
                return
            text = exc.message
            if exc.code in ('interrupted', 'timeout'):
                # The call's own words are about a chat turn; this was one tool call.
                text = (f'Lost contact with {svc.device_name(self.peer)} while this ran there. It may or may '
                        'not have finished: check there before running it again.')
            reply = {'type': 'result', 'ok': False, 'error': 'failed', 'message': text}
        except Exception as exc:  # noqa: BLE001 - the chat hears now, not at the tool's deadline
            logger.warning('A call to %s failed here', self.peer, exc_info=True)
            reply = {'type': 'result', 'ok': False, 'error': 'failed', 'message': str(exc) or 'The call failed.'}
        if not reply.get('ok') and reply.get('error') == 'offline_now':
            if self.conn is not None:
                fut = self.conn.pending.pop(str(call_id or ''), None)
                if fut is not None and not fut.done():
                    fut.set_exception(DeviceUnavailable('offline'))
            return
        reply['id'] = call_id
        if self.conn is not None:
            hub.answer(self.conn, reply)

    async def close(self, code: int = 1000) -> None:
        return None


# device id -> the newest ask for its offer: an older one still waiting to
# ask again gives way to it.
_asking: dict[str, int] = {}


async def connected(svc: Any, peer: str) -> None:
    """A group device came online (or said its offer changed): if it lends
    itself, it's a computer here. An ask that gets no answer is made again
    while the same connection is up, and until then what was known stays."""
    if svc is None or svc.engine is None:
        return
    channel = svc.channels.get(peer)
    mine = _asking[peer] = _asking.get(peer, 0) + 1
    lent: Any = None
    for wait in (0.0, *RETRY_AFTER_S):
        if wait:
            await asyncio.sleep(wait)
        if _asking.get(peer) != mine:
            return  # a newer ask took over
        if svc.engine is None or channel is None or svc.channels.get(peer) is not channel:
            break  # gone, or on a new connection that asks for itself
        try:
            lent = await svc.call(peer, 'computer_offer', {}, timeout=OFFER_TIMEOUT_S)
        except CallError as exc:
            if exc.code == 'unknown':
                lent = {}  # an older device lends nothing
            elif exc.code == 'offline':
                break
            else:
                logger.debug('No computer offer from %s yet: %s', peer, exc.message)
                continue
        except Exception:  # noqa: BLE001
            logger.debug('Could not ask %s what it lends', peer, exc_info=True)
            continue
        if _asking.get(peer) != mine:
            return
        _apply(svc, peer, lent if isinstance(lent, dict) else {})
        break
    if _asking.get(peer) == mine:
        _asking.pop(peer, None)


def _apply(svc: Any, peer: str, lent: dict[str, Any]) -> None:
    """Make the hub match what ``peer`` lends now."""
    from cognitrix.computer.paired import clean_folders
    from cognitrix.computer.paired.hub import Connection, hub

    device_id = PREFIX + peer
    old = hub.get(device_id)
    folders = clean_folders(lent.get('folders'))
    powers = [p for p in LENDABLE if p in set(lent.get('powers') or [])]
    if not folders:
        powers = [p for p in powers if p in FOLDERLESS_POWERS]
    if svc.engine is None or peer not in svc.channels or not powers:
        if old is not None:
            hub.unregister(old)
        return
    if old is not None:
        old.folders = folders
        old.powers = powers
        old.paused = bool(lent.get('paused'))
        old.platform = str(lent.get('platform') or '')[:40]
        old.name = svc.device_name(peer)
        return
    socket = _Socket(svc, peer)
    conn = Connection(device_id=device_id, user_id=str(svc.engine.owner), name=svc.device_name(peer),
                      socket=socket, loop=asyncio.get_running_loop(),
                      platform=str(lent.get('platform') or '')[:40], folders=folders, powers=powers,
                      paused=bool(lent.get('paused')))
    socket.conn = conn
    replaced = hub.register(conn)
    if replaced is not None and replaced is not conn:
        replaced.closed = True
        replaced.fail_pending(f'{conn.name} reconnected.')


def disconnected(peer: str) -> None:
    from cognitrix.computer.paired import connector
    from cognitrix.computer.paired.hub import hub

    # A screen video this device was making for that one stops here.
    connector.link_lost(peer)
    _asking.pop(peer, None)
    conn = hub.get(PREFIX + peer)
    if conn is not None:
        hub.unregister(conn)


def on_connect(svc: Any, peer: str) -> None:
    _spawn(connected(svc, peer))


@op('computer_changed')
async def _computer_changed(peer: str, args: dict[str, Any], send) -> bool:
    _spawn(connected(_serving(), peer))
    return True


def _spawn(coro) -> asyncio.Task | None:
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:
        coro.close()
        return None
    _tasks.add(task)
    task.add_done_callback(_done)
    return task


def _done(task: asyncio.Task) -> None:
    _tasks.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.warning('A device computer job failed', exc_info=task.exception())


def records(user_id: Any) -> list[Any]:
    """The group's devices that lend themselves to ``user_id`` (its owner),
    as paired-device rows: online ones only, since only they can work."""
    from cognitrix.computer.paired.hub import hub

    svc = _svc()
    if svc is None or svc.engine is None or str(svc.engine.owner) != str(user_id or ''):
        return []
    conns = [conn for conn in (hub.get(PREFIX + peer) for peer in list(svc.channels)) if conn is not None]
    if not conns:
        return []
    rows = {d['id']: d for d in svc.engine.devices()}
    return [_record(conn, rows.get(peer_of(conn.device_id)) or {}) for conn in conns]


async def lookup(user_id: Any, device_id: Any) -> Any:
    """``record``, also from a task worker: device sync runs only in the web
    process, so a worker asks it (signed relay) for the owner's device."""
    from cognitrix.computer.paired.hub import hub

    svc = _svc()
    if hub.serving or (svc is not None and svc.engine is not None):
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
    """One of the owner's other devices as a paired-device row, lending or
    not. None for anyone else's, a removed one, or this device itself (a chat
    here already works on it)."""
    from cognitrix.computer.paired.hub import hub

    svc = _svc()
    if svc is None or svc.engine is None or str(svc.engine.owner) != str(user_id or ''):
        return None
    peer = peer_of(device_id)
    if not peer or peer == svc.home.identity().id:
        return None
    rows = {d['id']: d for d in svc.engine.devices()}
    row = rows.get(peer)
    if row is None or row.get('removed_at'):
        return None
    conn = hub.get(device_id)
    if conn is not None:
        return _record(conn, row)
    # Offline (or lends nothing now): known by name, so a chat set to it says where it is.
    return SimpleNamespace(id=str(device_id), user_id=str(user_id), name=str(row.get('name') or peer),
                           platform=str(row.get('platform') or ''), version=str(row.get('version') or ''),
                           paired_at=str(row.get('added_at') or ''), last_seen_at='', paused=False,
                           folders_json='[]', powers='', client='device', tailnet_node='', any_site=False)


def _record(conn: Any, row: dict[str, Any]) -> Any:
    return SimpleNamespace(id=conn.device_id, user_id=conn.user_id, name=conn.name, platform=conn.platform,
                           version=str(row.get('version') or ''), paired_at=str(row.get('added_at') or ''),
                           last_seen_at='', paused=conn.paused, folders_json=json.dumps(conn.folders),
                           powers=','.join(conn.powers), client='device', tailnet_node='', any_site=False)
