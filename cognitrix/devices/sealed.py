"""Secrets that travel between a person's devices, sealed with the group key.

Saved sign-ins and the provider keys of Settings › Models and keys sync like
anything else, but their values never travel or rest in the sync log as they
are. On this device a value is sealed with this install's own secret box
(``common/secret_box.py``), which no other device can open. On its way out it
is opened and sealed again with the group key, the key every device of the
group holds and nothing else does; on its way in the other way round. So the
log (which keeps entries for devices that are away, and passes them on from
one device to the next) only ever holds values sealed for the group.

The group key list lives in ``group_keys.json`` beside ``group.json`` (each key
sealed with this install's secret box, the file readable by its owner only).
The newest key seals; every key opens, so entries made before a new key still
open. Devices tell each other every key they have when they connect, and
before any change sealed with a key they learnt since, so a device always
has the key for what it receives. A device that makes the group makes the
first key; removing a device makes a new one that the removed device never
gets (it is refused from then on), so what is saved or changed after that
is out of its reach. What it had before, it keeps.

A new key names the devices it must never go to (``not``: device id -> when
it was removed), so a device that hears of the key before it hears of the
removal still never passes it on to the removed one. A device that joins
gets the keys with its welcome; one added back after it was removed (a later
``added_at``) may have keys again.

The key list belongs to one group: ``group_keys.json`` names the group it
was made for, and a device that finds keys of another group there (it left
one and the cleanup was cut short) drops them before it starts syncing.

Each device keeps its own key list (``Keyring``, one per devices folder).

Values travel as ``grp:v1:<key id>:<Fernet token>``.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

PREFIX = 'grp:v1:'
FILE = 'group_keys.json'
MAX_KEYS = 64
MAX_BARRED = 256

_lock = threading.Lock()


class Unreadable(Exception):
    """A value sealed with a group key this device doesn't have (yet)."""


class LocalUnreadable(Exception):
    """A value stored here that this install's own secret box can't open (the
    data folder was restored without its secrets key, say). Never sent as if
    it were empty."""


def _open_local(text: str) -> str:
    from cognitrix.common.secret_box import SecretBoxError, unseal

    try:
        return unseal(text)
    except SecretBoxError as exc:
        raise LocalUnreadable(str(exc)) from exc


def _open_local_or_empty(text: str) -> str:
    from cognitrix.common.secret_box import unseal_or_empty

    return unseal_or_empty(text)


def _seal_local(text: str) -> str:
    from cognitrix.common.secret_box import seal

    return seal(text)


def _clean(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, dict):
        return None
    key_id, key = str(entry.get('id') or ''), str(entry.get('key') or '')
    try:
        at = float(entry.get('at') or 0)
        raw = base64.urlsafe_b64decode(key.encode('ascii'))
    except (TypeError, ValueError):
        return None
    if not key_id or len(key_id) > 32 or len(raw) != 32:
        return None
    barred = entry.get('not') if isinstance(entry.get('not'), dict) else {}
    barred = {str(d)[:64]: str(t)[:32] for d, t in list(barred.items())[:MAX_BARRED] if d and isinstance(t, str)}
    return {'id': key_id, 'at': at, 'key': key, 'not': barred}


def _barred(key: dict[str, Any], device: str, added_at: str) -> bool:
    """Whether ``key`` never goes to ``device`` (added to the group at
    ``added_at`` as far as this device knows): it was removed after that."""
    removed = (key.get('not') or {}).get(device)
    return removed is not None and (not added_at or removed >= added_at)


class Keyring:
    """One device's group keys, kept in ``<folder>/group_keys.json``."""

    def __init__(self, folder: Path | str | None = None):
        self._folder = Path(folder) if folder is not None else None

    def folder(self) -> Path:
        if self._folder is not None:
            self._folder.mkdir(parents=True, exist_ok=True)
            return self._folder
        from cognitrix.devices.identity import home

        return home().folder()

    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads((self.folder() / FILE).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write(self, data: dict[str, Any]) -> None:
        from cognitrix.devices.identity import _write_private

        _write_private(self.folder() / FILE, data)

    def group(self) -> str:
        """The group these keys were made or learnt for ('' when none)."""
        return str(self._read().get('group') or '')

    def keys(self) -> list[dict[str, Any]]:
        """Every group key this device has, oldest first: [{id, at, key, not}],
        ``key`` a urlsafe base64 Fernet key, ``not`` the devices it never goes
        to."""
        out = []
        for entry in self._read().get('keys') or []:
            if not isinstance(entry, dict):
                continue
            opened = _clean({**entry, 'key': _open_local_or_empty(str(entry.get('key') or ''))})
            if opened:
                out.append(opened)
        return sorted(out, key=lambda k: (k['at'], k['id']))

    def keys_for(self, device: str, added_at: str) -> list[dict[str, Any]]:
        """The keys that may go to ``device``."""
        return [k for k in self.keys() if not _barred(k, device, added_at)]

    def barred(self, device: str, added_at: str) -> bool:
        """Whether some key says ``device`` was taken out of the group."""
        return any(_barred(k, device, added_at) for k in self.keys())

    def _save(self, entries: list[dict[str, Any]], group: str | None = None) -> None:
        data = self._read()
        if group is not None:
            data['group'] = group
        data['keys'] = [{'id': k['id'], 'at': k['at'], 'key': _seal_local(k['key']), 'not': k.get('not') or {}}
                        for k in sorted(entries, key=lambda k: (k['at'], k['id']))[-MAX_KEYS:]]
        self._write(data)

    def new_key(self, devices: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Add a fresh key: it seals from now on. Returns it. It never goes to
        the devices ``devices`` (the group's device rows) lists as removed,
        nor to any an earlier key bars that weren't added back since."""
        with _lock:
            have = self.keys()
            last = have[-1]['at'] if have else 0
            rows = {str(d.get('id')): d for d in devices or [] if isinstance(d, dict) and d.get('id')}
            barred_: dict[str, str] = {}
            for key in have:
                for device, removed in (key.get('not') or {}).items():
                    if _barred(key, device, str((rows.get(device) or {}).get('added_at') or '')):
                        barred_[device] = max(removed, barred_.get(device, ''))
            for device, row in rows.items():
                if row.get('removed_at'):
                    barred_[device] = max(str(row['removed_at']), barred_.get(device, ''))
            entry = {'id': secrets.token_hex(6), 'at': max(time.time(), last + 0.001),
                     'key': Fernet.generate_key().decode('ascii'),
                     'not': dict(sorted(barred_.items(), key=lambda kv: kv[1])[-MAX_BARRED:])}
            self._save([*have, entry])
            return entry

    def ensure(self, group: str) -> None:
        """Make the first key for ``group``. Keys left from another group (a
        departure cut short) are dropped first: they never reach this one."""
        self._belong(group)
        with _lock:
            if self.keys():
                return
        self.new_key()

    def _belong(self, group: str) -> None:
        group = str(group or '')
        with _lock:
            if self.group() != group:
                self._save([], group=group)

    def join(self, group: str, entries: Any) -> None:
        """Joining ``group``: its keys came with the welcome, so this device
        makes none of its own."""
        self._belong(group)
        self.learn(entries)

    def learn(self, entries: Any) -> bool:
        """Add keys another device of the group told this one (or what they
        add about devices a key is not for). True when anything was new."""
        if not isinstance(entries, list):
            return False
        with _lock:
            have = {k['id']: k for k in self.keys()}
            added = False
            for entry in entries[:MAX_KEYS]:
                clean = _clean(entry)
                if not clean:
                    continue
                known = have.get(clean['id'])
                if known is None:
                    have[clean['id']] = clean
                    added = True
                elif any(known['not'].get(d, '') < t for d, t in clean['not'].items()):
                    merged = dict(known['not'])
                    for device, removed in clean['not'].items():
                        merged[device] = max(removed, merged.get(device, ''))
                    known['not'] = dict(sorted(merged.items(), key=lambda kv: kv[1])[-MAX_BARRED:])
                    added = True
            if added:
                self._save(list(have.values()))
            return added

    def forget(self) -> None:
        """Drop every group key (this device left its group). The key that
        tells whether a secret changed stays: it isn't the group's."""
        with _lock:
            data = self._read()
            data.pop('keys', None)
            data.pop('group', None)
            self._write(data)

    def _mac_key(self) -> bytes:
        """A key of this device's own for telling whether a secret changed,
        without keeping a plain hash of it (a short password could be guessed
        back from one)."""
        with _lock:
            data = self._read()
            mac = _open_local_or_empty(str(data.get('mac') or ''))
            if not mac:
                mac = secrets.token_urlsafe(32)
                data['mac'] = _seal_local(mac)
                self._write(data)
            return mac.encode('ascii')

    def digest(self, plain: str) -> str:
        return 'm:' + hmac.new(self._mac_key(), plain.encode('utf-8'), hashlib.sha256).hexdigest()[:32]

    def seal(self, plain: str) -> str:
        """``plain`` sealed with the newest group key."""
        have = self.keys()
        if not have:
            self.new_key()
            have = self.keys()
        key = have[-1]
        token = Fernet(key['key'].encode('ascii')).encrypt(plain.encode('utf-8')).decode('ascii')
        return f'{PREFIX}{key["id"]}:{token}'

    def open_(self, value: str) -> str:
        """A value sealed with a group key, opened. Raises Unreadable."""
        if not isinstance(value, str) or not value.startswith(PREFIX):
            raise Unreadable('not sealed for the group')
        key_id, _, token = value[len(PREFIX):].partition(':')
        for key in self.keys():
            if key['id'] == key_id:
                try:
                    return Fernet(key['key'].encode('ascii')).decrypt(token.encode('ascii')).decode('utf-8')
                except (InvalidToken, ValueError) as exc:
                    raise Unreadable('damaged') from exc
        raise Unreadable(f'no group key {key_id}')

    # -- columns -------------------------------------------------------------
    # A sealed column holds this install's sealed text (``enc:v1:...``) or ''.

    def outgoing(self, stored: Any) -> Any:
        """A stored sealed column as it travels. Raises LocalUnreadable when
        this install can't open it: it never goes out as an empty value."""
        if not stored:
            return stored
        plain = _open_local(str(stored))
        return self.seal(plain) if plain else ''

    def incoming(self, value: Any) -> Any:
        """A travelling sealed value as it is stored here. Raises Unreadable."""
        if not value:
            return value
        return _seal_local(self.open_(str(value)))

    def stored_digest(self, stored: Any) -> str:
        """What says whether a stored sealed column changed. Raises
        LocalUnreadable."""
        return self.digest(_open_local(str(stored)) if stored else '')

    def wire_digest(self, value: Any) -> str:
        """The same, from a travelling value. Raises Unreadable."""
        return self.digest(self.open_(str(value)) if value else '')


def default() -> Keyring:
    """The keyring of this install's devices folder."""
    return Keyring()


# This install's own keyring, for callers that have no service at hand.

def keys() -> list[dict[str, Any]]:
    return default().keys()


def new_key(devices: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return default().new_key(devices)


def keys_for(device: str, added_at: str) -> list[dict[str, Any]]:
    return default().keys_for(device, added_at)


def barred(device: str, added_at: str) -> bool:
    return default().barred(device, added_at)


def ensure(group: str = '') -> None:
    default().ensure(group)


def learn(entries: Any) -> bool:
    return default().learn(entries)


def forget() -> None:
    default().forget()


def digest(plain: str) -> str:
    return default().digest(plain)


def seal(plain: str) -> str:
    return default().seal(plain)


def open_(value: str) -> str:
    return default().open_(value)
