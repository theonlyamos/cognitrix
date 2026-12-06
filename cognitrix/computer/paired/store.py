"""Records of linked browsers (server side), and the person's computers.

A linked browser (the Cognitrix extension) is a PairedDevice row with a token.
A chat's computer is one of the person's group devices that lends itself
(cognitrix/devices/computer.py): it has no row here. Rows of PCs paired the
old way (``cognitrix connect``, before device groups) are ignored, and removed
when the server starts (``forget_old_pcs``).
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from cognitrix.computer.paired import (
    BROWSER,
    BROWSER_POWERS,
    IDLE_DAYS,
    clean_folders,
    clean_powers,
    hash_token,
    is_browser,
    new_token,
)

FMT = '%Y-%m-%d %H:%M:%S'
MAX_DEVICES_PER_USER = 20


class PairingError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def now_stamp(when: datetime | None = None) -> str:
    return (when or datetime.now(UTC)).replace(tzinfo=None).strftime(FMT)


def _parse(stamp: Any) -> datetime | None:
    try:
        return datetime.strptime(str(stamp)[:19].replace('T', ' '), FMT)
    except (TypeError, ValueError):
        return None


async def _make_device(user_id: str, *, name: str, platform: str, folders: Any, powers: Any,
                       version: str, sign_in_sid: str, tailnet_node: str = '',
                       client: str = '') -> tuple[Any, str]:
    from cognitrix.models.paired_device import PairedDevice

    existing = [d for d in await PairedDevice.find({'user_id': user_id}) or [] if is_browser(d)]
    if len(existing) >= MAX_DEVICES_PER_USER:
        raise PairingError('too_many_devices', f'This account already has {MAX_DEVICES_PER_USER} linked browsers. '
                           'Unlink one first.', 409)
    token = new_token()
    stamp = now_stamp()
    device = PairedDevice(
        user_id=user_id,
        name=(str(name or '').strip() or 'My PC')[:80],
        platform=str(platform or '')[:80],
        token_hash=hash_token(token),
        folders_json=json.dumps(clean_folders(folders)),
        powers=','.join(clean_powers(powers)),
        version=str(version or '')[:40],
        paired_at=stamp,
        last_seen_at=stamp,
        sign_in_sid=sign_in_sid,
        tailnet_node=str(tailnet_node or '')[:80],
        client=BROWSER if client == BROWSER else '',
    )
    # With its id already set, so the insert works on PostgreSQL and MySQL too.
    from cognitrix.common.rows import insert_new
    await insert_new(device)
    return device, token


async def link_browser(user_id: str, sid: str, *, name: str, platform: str, version: str,
                       powers: Any) -> tuple[Any, str]:
    """Make the device record of a browser whose extension is already signed in
    (with a sign-in code): (device, token). One browser per sign-in: linking
    again replaces the old record (or a PC's from before device groups), so its
    old token stops working."""
    from cognitrix.models.paired_device import PairedDevice

    if not sid:
        raise PairingError('no_sign_in', 'Sign the extension in with a code first.', 400)
    for old in await PairedDevice.find({'sign_in_sid': sid}) or []:
        if str(old.user_id) != str(user_id):
            continue
        await PairedDevice.delete_many({'id': old.id})
        try:
            from cognitrix.computer.paired.hub import hub
            await hub.drop(old.id, code=4000)
        except Exception:  # noqa: BLE001 - not connected here
            pass
    powers = [p for p in clean_powers(powers) if p in BROWSER_POWERS]
    return await _make_device(str(user_id), name=(str(name or '').strip() or 'My browser'), platform=platform,
                              folders=[], powers=powers, version=version, sign_in_sid=sid, client=BROWSER)


async def browser_of(user_id: Any, sid: Any):
    """The linked browser behind a sign-in, or None."""
    from cognitrix.models.paired_device import PairedDevice

    if not user_id or not sid:
        return None
    for device in await PairedDevice.find({'sign_in_sid': str(sid)}) or []:
        if str(device.user_id) == str(user_id) and is_browser(device):
            return device
    return None


async def device_for_token(token: str):
    """The device a PC's token belongs to, or None (unknown, or idle too long)."""
    from cognitrix.models.paired_device import PairedDevice

    if not token or not str(token).startswith('cgxd_'):
        return None
    device = await PairedDevice.find_one({'token_hash': hash_token(token)})
    if device is None:
        return None
    seen = _parse(device.last_seen_at)
    if seen is not None and seen < datetime.now(UTC).replace(tzinfo=None) - timedelta(days=IDLE_DAYS):
        return None
    return device


async def forget_old_pc(device: Any) -> None:
    """Remove the record of a PC paired the old way (``cognitrix connect``): its
    token stops working and the sign-in it was linked with ends."""
    from cognitrix import audit
    from cognitrix.models.paired_device import PairedDevice

    await PairedDevice.delete_many({'id': device.id})
    if getattr(device, 'sign_in_sid', ''):
        from cognitrix import signins
        await signins.end(str(device.user_id), device.sign_in_sid)
    audit.record('settings', f'Removed the old link to the PC {device.name}', user_id=str(device.user_id),
                 actor='Cognitrix', detail='Computers are devices of your group now (Settings, Devices).',
                 outcome='ok')


async def forget_old_pcs() -> int:
    """When the server starts: remove every PC paired the old way. Nothing can
    use one any more, so its token and sign-in are not left to linger. Returns
    how many were removed."""
    from cognitrix.models.paired_device import PairedDevice

    removed = 0
    for device in await PairedDevice.find({}) or []:
        if is_browser(device):
            continue
        try:
            await forget_old_pc(device)
            removed += 1
        except Exception:  # noqa: BLE001 - one bad row doesn't keep the rest
            continue
    return removed


async def devices_of(user_id: str) -> list[Any]:
    from cognitrix.models.paired_device import PairedDevice

    rows = [d for d in await PairedDevice.find({'user_id': str(user_id)}) or [] if is_browser(d)]
    from cognitrix.devices import computer as group_computer

    # Online devices of the person's device group that lend themselves.
    return sorted(rows, key=lambda d: str(d.paired_at or '')) + group_computer.records(user_id)


async def device_of(user_id: Any, device_id: Any):
    """The person's own device by id, or None."""
    from cognitrix.models.paired_device import PairedDevice

    if not user_id or not device_id:
        return None
    from cognitrix.devices import computer as group_computer

    if group_computer.is_group_device(device_id):
        return await group_computer.lookup(user_id, device_id)
    device = await PairedDevice.find_one({'id': str(device_id)})
    if device is None or str(device.user_id) != str(user_id) or not is_browser(device):
        return None
    return device


def folders_of(device: Any) -> list[dict[str, Any]]:
    try:
        return clean_folders(json.loads(device.folders_json or '[]'))
    except (TypeError, ValueError):
        return []


def powers_for(device: Any, value: Any) -> list[str]:
    """The powers a device may have: a browser never gets a PC's (files, commands, apps),
    and a PC never gets a browser's, whatever it reports."""
    browser = is_browser(device)
    return [p for p in clean_powers(value) if (p in BROWSER_POWERS) == browser]


def powers_of(device: Any) -> list[str]:
    return powers_for(device, str(device.powers or '').split(','))


def view(device: Any) -> dict[str, Any]:
    """A device as the web shows it, with live details while it's online."""
    from cognitrix.computer.paired.hub import hub

    conn = hub.get(device.id)
    browser = is_browser(device)
    off = False
    if browser:
        from cognitrix.browser import companion_on
        off = not companion_on()  # linked browsers are switched off on this server: nothing can use one
    return {
        'id': str(device.id),
        'name': device.name,
        'platform': device.platform,
        'online': conn is not None,
        'paused': conn.paused if conn is not None else bool(device.paused),
        'folders': conn.folders if conn is not None else folders_of(device),
        'powers': [] if off else (conn.powers if conn is not None else powers_of(device)),
        'version': device.version,
        'paired_at': device.paired_at,
        'last_seen_at': now_stamp() if conn is not None else device.last_seen_at,
        'tailnet_node': str(getattr(device, 'tailnet_node', '') or ''),
        'client': BROWSER if is_browser(device) else 'pc',
        # One of the person's own devices, lent from Settings › Devices there.
        'group': str(getattr(device, 'client', '') or '') == 'device',
        'sites': _sites(device, conn),
        'any_site': browser and bool(conn.any_site if conn is not None else getattr(device, 'any_site', False)),
    }


def _sites(device: Any, conn: Any) -> list[str]:
    if not is_browser(device):
        return []
    from cognitrix.browser.act import sites_of
    return list(conn.sites) if conn is not None else sites_of(device)


async def rename_device(user_id: Any, device_id: Any, name: str):
    """Give the person's linked browser a new name; None when it isn't theirs."""
    from cognitrix.computer.paired.hub import hub
    from cognitrix.devices import computer as group_computer
    from cognitrix.models.paired_device import PairedDevice

    if group_computer.is_group_device(device_id):
        raise PairingError('group_device', 'That is one of your devices: rename or remove it in Settings › Devices.',
                           409)
    device = await device_of(user_id, device_id)
    if device is None:
        return None
    name = str(name or '').strip()[:80]
    if not name:
        raise PairingError('no_name', 'Give the new name.', 400)
    await PairedDevice.update_one({'id': device.id}, {'name': name})
    device.name = name
    conn = hub.get(device.id)
    if conn is not None:
        conn.name = name
    return device


async def unpair_device(user_id: Any, device_id: Any, actor: str = ''):
    """Forget the person's linked browser: it is told and forgets its token.
    None when it isn't theirs."""
    from cognitrix import audit
    from cognitrix.computer.paired.hub import hub
    from cognitrix.devices import computer as group_computer
    from cognitrix.models.paired_device import PairedDevice

    if group_computer.is_group_device(device_id):
        raise PairingError('group_device', 'That is one of your devices: rename or remove it in Settings › Devices.',
                           409)
    device = await device_of(user_id, device_id)
    if device is None:
        return None
    await PairedDevice.delete_many({'id': device.id})
    await hub.drop(device.id, {'type': 'unpaired'}, code=4401)
    if getattr(device, 'sign_in_sid', ''):
        from cognitrix import signins
        await signins.end(str(user_id), device.sign_in_sid)
    what = 'Unlinked the browser' if is_browser(device) else 'Unpaired the PC'
    audit.record('settings', f'{what} {device.name}', user_id=str(user_id), actor=actor, outcome='ok')
    return device
