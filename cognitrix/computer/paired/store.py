"""Pairing codes, pairing requests and paired PC records (server side).

A pairing code is made on the web by a signed-in person, lives 10 minutes in
this process, and is used once: the PC shows the person's name from it, then
sends it back with the folders and powers its owner chose and gets a token.

A pairing request goes the other way and needs no code. A PC on the tailnet
asks through the Tailscale private address, where Tailscale says which login
it is. When that login is linked to an account (Settings > Sign-ins), the
request shows on that account's Computers page; once approved there, the PC
sends its folders and powers and gets its token. Requests live 10 minutes too.
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from cognitrix.computer.paired import (
    BROWSER,
    BROWSER_POWERS,
    CODE_TTL_S,
    IDLE_DAYS,
    clean_folders,
    clean_powers,
    hash_token,
    is_browser,
    new_code,
    new_token,
    normalize_code,
)

FMT = '%Y-%m-%d %H:%M:%S'
MAX_CODES_PER_USER = 5
MAX_DEVICES_PER_USER = 20
MAX_REQUESTS_PER_USER = 5
# Wrong or used codes one address may try before it has to wait.
CLAIM_TRIES = 20
CLAIM_WINDOW_S = 600


class PairingError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass
class PairCode:
    code: str
    user_id: str
    account: str  # "Name · email", shown on the PC
    expires: float
    device_id: str | None = None


@dataclass
class PairRequest:
    """A PC on the tailnet asking to pair, waiting for its owner's yes on the web."""
    id: str
    secret_hash: str    # only the PC that asked has the secret
    user_id: str
    account: str
    login: str          # the Tailscale login the PC is signed in as
    node: str           # its machine name on the tailnet, '' when unknown
    address: str
    name: str
    platform: str
    client: str
    expires: float
    status: str = 'pending'   # pending | approved | denied | used
    approved_by_sid: str = ''
    approved_at: float = 0.0


_codes: dict[str, PairCode] = {}
_requests: dict[str, PairRequest] = {}
_tries: dict[str, list[float]] = {}
_lock = threading.Lock()


def now_stamp(when: datetime | None = None) -> str:
    return (when or datetime.now(UTC)).replace(tzinfo=None).strftime(FMT)


def _parse(stamp: Any) -> datetime | None:
    try:
        return datetime.strptime(str(stamp)[:19].replace('T', ' '), FMT)
    except (TypeError, ValueError):
        return None


def _prune(now: float) -> None:
    for key, item in list(_codes.items()):
        if item.expires < now - 3600:  # kept an hour past expiry for the web's status check
            _codes.pop(key, None)


def make_code(user_id: str, account: str) -> PairCode:
    now = time.time()
    with _lock:
        _prune(now)
        mine = [c for c in _codes.values() if c.user_id == user_id and c.expires > now and not c.device_id]
        for old in sorted(mine, key=lambda c: c.expires)[:max(0, len(mine) - MAX_CODES_PER_USER + 1)]:
            _codes.pop(old.code, None)
        code = new_code()
        while code in _codes:
            code = new_code()
        item = PairCode(code=code, user_id=user_id, account=account, expires=now + CODE_TTL_S)
        _codes[code] = item
        return item


def code_status(user_id: str, code: str) -> dict[str, Any]:
    item = _codes.get(normalize_code(code))
    if item is None or item.user_id != user_id:
        return {'status': 'expired'}
    if item.device_id:
        return {'status': 'paired', 'device_id': item.device_id}
    if item.expires < time.time():
        return {'status': 'expired'}
    return {'status': 'waiting', 'expires_in': int(item.expires - time.time())}


def _count_try(address: str) -> None:
    now = time.time()
    with _lock:
        recent = [t for t in _tries.get(address, []) if t > now - CLAIM_WINDOW_S]
        if len(recent) >= CLAIM_TRIES:
            raise PairingError('too_many', 'Too many pairing tries from this address. Wait 10 minutes.', 429)
        recent.append(now)
        _tries[address] = recent


def _live(code: str, address: str) -> PairCode:
    _count_try(address)
    item = _codes.get(normalize_code(code))
    if item is None or item.expires < time.time():
        raise PairingError('bad_code', "That code isn't right or has expired. Make a new one on the web.", 404)
    if item.device_id:
        raise PairingError('used_code', 'That code was already used. Make a new one on the web.', 409)
    return item


def claim(code: str, address: str) -> dict[str, Any]:
    """What the PC shows before its owner allows anything: whose account."""
    item = _live(code, address)
    return {'account': item.account, 'expires_in': int(item.expires - time.time())}


def _kind(client: str) -> str:
    return 'desktop' if client == 'desktop' else 'cli'


def _pc_label(name: str, client: str) -> str:
    return f"{name} ({'desktop app' if client == 'desktop' else 'cognitrix connect'})"[:80]


async def _make_device(user_id: str, *, name: str, platform: str, folders: Any, powers: Any,
                       version: str, sign_in_sid: str, tailnet_node: str = '',
                       client: str = '') -> tuple[Any, str]:
    from cognitrix.models.paired_device import PairedDevice

    existing = await PairedDevice.find({'user_id': user_id}) or []
    if len(existing) >= MAX_DEVICES_PER_USER:
        raise PairingError('too_many_devices', f'This account already has {MAX_DEVICES_PER_USER} paired PCs '
                           'and browsers. Unpair one on the web first.', 409)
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


async def pair(code: str, address: str, *, name: str, platform: str, folders: Any, powers: Any,
               version: str = '', client: str = '', tailnet_node: str = '') -> tuple[Any, str]:
    """Use the code: make the device record and return (device, token).

    The PC also shows in Settings, Sign-ins as a linked device, so it can be
    signed out (unpaired) from there like any other device."""
    from types import SimpleNamespace

    from cognitrix import signins

    item = _live(code, address)
    with _lock:
        if item.device_id:
            raise PairingError('used_code', 'That code was already used. Make a new one on the web.', 409)
        item.device_id = 'pending'
    try:
        pc_name = (str(name or '').strip() or 'My PC')[:80]
        sid = await signins.start(SimpleNamespace(id=item.user_id), method='pairing', address=address,
                                  name=_pc_label(pc_name, client), kind=_kind(client))
        device, token = await _make_device(item.user_id, name=pc_name, platform=platform, folders=folders,
                                           powers=powers, version=version, sign_in_sid=sid, tailnet_node=tailnet_node)
    except BaseException:
        item.device_id = None
        raise
    item.device_id = str(device.id)
    return device, token


async def pair_with_sign_in_code(code: str, address: str, *, name: str, platform: str, folders: Any, powers: Any,
                                 version: str = '', client: str = '', tailnet_node: str = '') -> tuple[Any, str]:
    """A code from Settings, Sign-ins signs the PC in and pairs it in one go."""
    from cognitrix import signins

    pc_name = (str(name or '').strip() or 'My PC')[:80]
    try:
        user, sid = await signins.redeem_code(code, address=address, name=_pc_label(pc_name, client),
                                              kind=_kind(client))
    except signins.SignInError as exc:
        raise PairingError(exc.code, exc.message, exc.status) from None
    try:
        return await _make_device(str(user.id), name=pc_name, platform=platform, folders=folders, powers=powers,
                                  version=version, sign_in_sid=sid, tailnet_node=tailnet_node)
    except BaseException:
        await signins.end(str(user.id), sid)
        raise


# ---------------------------------------------------------------------------
# Pairing without a code: a PC on the tailnet asks, its owner says yes on the web
# ---------------------------------------------------------------------------

async def link_browser(user_id: str, sid: str, *, name: str, platform: str, version: str,
                       powers: Any) -> tuple[Any, str]:
    """Make the device record of a browser whose extension is already signed in
    (with a sign-in code): (device, token). One browser per sign-in: linking
    again replaces the old record, so its old token stops working."""
    from cognitrix.models.paired_device import PairedDevice

    if not sid:
        raise PairingError('no_sign_in', 'Sign the extension in with a code first.', 400)
    for old in await PairedDevice.find({'sign_in_sid': sid}) or []:
        if str(old.user_id) != str(user_id):
            continue
        if not is_browser(old):
            raise PairingError('is_a_pc', 'This sign-in belongs to a paired PC.', 409)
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


def _request_view(item: PairRequest) -> dict[str, Any]:
    return {'id': item.id, 'name': item.name, 'platform': item.platform, 'login': item.login, 'node': item.node,
            'address': item.address, 'client': item.client, 'status': item.status,
            'expires_in': max(0, int(item.expires - time.time()))}


def _prune_requests(now: float) -> None:
    for key in [k for k, r in _requests.items() if r.expires < now]:
        _requests.pop(key, None)


def make_request(user_id: str, account: str, *, login: str, node: str, address: str, name: str, platform: str,
                 client: str) -> tuple[PairRequest, str]:
    """A PC asks to pair with the account its Tailscale login is linked to.
    Returns the request and the secret only that PC gets."""
    import secrets

    _count_try(address)
    now = time.time()
    with _lock:
        _prune_requests(now)
        # One open request per machine: asking again replaces the earlier one.
        for key in [k for k, r in _requests.items()
                    if r.user_id == user_id and r.address == address and r.status in ('pending', 'approved')]:
            _requests.pop(key, None)
        waiting = [r for r in _requests.values() if r.user_id == user_id and r.status == 'pending']
        if len(waiting) >= MAX_REQUESTS_PER_USER:
            raise PairingError('too_many', 'This account already has several PCs waiting to be approved. '
                               'Approve or decline them on the web first (Settings, Computers).', 429)
        secret = secrets.token_urlsafe(24)
        item = PairRequest(
            id=secrets.token_urlsafe(9), secret_hash=hash_token(secret), user_id=user_id, account=account,
            login=login, node=str(node or '')[:80], address=address,
            name=(str(name or '').strip() or 'My PC')[:80], platform=str(platform or '')[:80],
            client='desktop' if client == 'desktop' else 'cli', expires=now + CODE_TTL_S)
        _requests[item.id] = item
    return item, secret


def requests_of(user_id: str) -> list[dict[str, Any]]:
    """PCs waiting for this person's yes."""
    now = time.time()
    with _lock:
        _prune_requests(now)
        waiting = [r for r in _requests.values() if r.user_id == str(user_id) and r.status == 'pending']
    return [_request_view(r) for r in sorted(waiting, key=lambda r: r.expires)]


async def decide_request(user_id: str, request_id: str, approve: bool, sid: str = '') -> dict[str, Any]:
    """The owner's answer on the web. A device that itself came in by a code
    less than a day ago can't approve a PC, like it can't make a code."""
    from cognitrix import signins

    item = _requests.get(str(request_id))
    if item is None or item.user_id != str(user_id) or item.expires < time.time() or item.status != 'pending':
        raise PairingError('gone', 'That request is no longer waiting. Ask again from the PC.', 404)
    if approve and await signins.new_from_a_code(sid):
        raise PairingError('too_new', "This device signed in with a code less than a day ago, so it can't approve "
                           'a PC yet. Approve it on a device you signed in to with your password.', 403)
    if approve and not await _still_linked(item):
        with _lock:
            _requests.pop(item.id, None)
        raise PairingError('gone', 'The Tailscale login that asked is no longer linked to your account. Link it '
                           'again in Settings, Sign-ins, then ask again from the PC.', 404)
    with _lock:
        if item.status != 'pending':
            raise PairingError('gone', 'That request is no longer waiting. Ask again from the PC.', 404)
        item.status = 'approved' if approve else 'denied'
        item.approved_by_sid = sid if approve else ''
        item.approved_at = time.time() if approve else 0.0
    return _request_view(item)


async def _still_approved(item: PairRequest) -> bool:
    """A yes only counts while the device that gave it is still signed in, and only if it was
    given after the account's last sign-out everywhere (a new password signs out everywhere too)."""
    from cognitrix.models import User
    from cognitrix.models.sign_in import SignIn

    user = await User.find_one({'id': item.user_id})
    if user is None or getattr(user, 'disabled', None):
        return False
    try:
        cutoff = int(getattr(user, 'tokens_valid_after', None) or 0)
    except (TypeError, ValueError):
        return False
    if cutoff and int(item.approved_at) <= cutoff:
        return False
    if item.approved_by_sid:
        row = await SignIn.find_one({'sid': item.approved_by_sid})
        if row is None or row.ended_at or str(row.user_id) != str(item.user_id):
            return False
    return await _still_linked(item)


async def _still_linked(item: PairRequest) -> bool:
    """The Tailscale login that asked is still linked to the account it asked for."""
    from cognitrix.tailscale import identity

    if not identity.signin_on():
        return False
    link = await identity.link_of_login(item.login)
    return link is not None and str(link.user_id) == str(item.user_id)


def drop_requests(user_id: str) -> None:
    """Forget the account's open pairing requests (its Tailscale login was unlinked or changed)."""
    with _lock:
        for key in [k for k, r in _requests.items() if r.user_id == str(user_id) and r.status in ('pending', 'approved')]:
            _requests.pop(key, None)


async def prove(device_id: str, nonce: str, address: str) -> str:
    """Show a paired PC that this is the server it paired with (see ``proof_of``)."""
    from cognitrix.computer.paired import proof_of
    from cognitrix.models.paired_device import PairedDevice

    device = await PairedDevice.find_one({'id': str(device_id)}) if device_id else None
    if device is None or not device.token_hash:
        raise PairingError('gone', 'That PC is not known here.', 404)
    return proof_of(device.token_hash, str(device.id), nonce, address)


def _own_request(request_id: str, secret: str, login: str, address: str) -> PairRequest:
    _count_try(address)
    item = _requests.get(str(request_id))
    if item is None or item.secret_hash != hash_token(secret) or item.login != login:
        raise PairingError('gone', 'That pairing request is not known here. Ask again.', 404)
    return item


def request_status(request_id: str, secret: str, login: str, address: str) -> dict[str, Any]:
    """What the PC that asked is told while it waits."""
    item = _own_request(request_id, secret, login, address)
    with _lock:
        # Asking how it stands is not a wrong guess: don't count it against the address.
        tries = _tries.get(address)
        if tries:
            tries.pop()
    expired = item.expires < time.time()
    status = 'expired' if expired and item.status in ('pending', 'approved') else item.status
    return {'status': status, 'account': item.account, 'expires_in': max(0, int(item.expires - time.time()))}


async def pair_approved(request_id: str, secret: str, login: str, address: str, *, name: str, platform: str,
                        folders: Any, powers: Any, version: str = '', client: str = '') -> tuple[Any, str]:
    """Use an approved request: make the device record and return (device, token)."""
    from types import SimpleNamespace

    from cognitrix import signins

    item = _own_request(request_id, secret, login, address)
    if item.expires < time.time():
        raise PairingError('expired', 'That request ran out of time. Ask again.', 410)
    if item.status == 'approved' and not await _still_approved(item):
        with _lock:
            if item.status == 'approved':
                item.status = 'denied'
        raise PairingError('gone', 'That approval no longer stands: the device that gave it was signed out, or the '
                           'Tailscale login was unlinked. Ask again.', 404)
    with _lock:
        if item.status == 'used':
            raise PairingError('gone', 'That request was already used to pair a PC. Ask again.', 404)
        if item.status != 'approved':
            raise PairingError('not_approved', "That request hasn't been approved on the web.", 409)
        item.status = 'used'
    try:
        pc_name = (str(name or '').strip() or item.name)[:80]
        approver = ''
        if item.approved_by_sid:
            from cognitrix.models.sign_in import SignIn

            row = await SignIn.find_one({'sid': item.approved_by_sid})
            approver = row.name if row is not None else ''
        sid = await signins.start(SimpleNamespace(id=item.user_id), method='pairing', address=address,
                                  name=_pc_label(pc_name, client or item.client), kind=_kind(client or item.client),
                                  approved_by=approver, approved_by_sid=item.approved_by_sid)
        return await _make_device(item.user_id, name=pc_name, platform=platform or item.platform, folders=folders,
                                  powers=powers, version=version, sign_in_sid=sid, tailnet_node=item.node)
    except BaseException:
        item.status = 'approved'
        raise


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


async def devices_of(user_id: str) -> list[Any]:
    from cognitrix.models.paired_device import PairedDevice

    rows = await PairedDevice.find({'user_id': str(user_id)}) or []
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
    if device is None or str(device.user_id) != str(user_id):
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
    """Give the person's own PC a new name; None when it isn't theirs."""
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
    """Forget the person's own PC (or linked browser): the PC is told and forgets its token.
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
