"""This device's identity and the device group it belongs to.

Kept in ``~/.cognitrix/devices/`` (``COGNITRIX_DEVICES_DIR`` moves it), which
never syncs:

- ``device.json``: this device's Ed25519 key pair (file readable by this user
  only), its id (from the public key) and its name.
- ``group.json``: the group this device is in, the local person whose things
  sync, and whether this device was removed from the group.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import platform as _platform
import secrets
import socket
import threading
import time
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

_lock = threading.Lock()


def folder() -> Path:
    custom = os.environ.get('COGNITRIX_DEVICES_DIR', '').strip()
    path = Path(custom).expanduser() if custom else Path.home() / '.cognitrix' / 'devices'
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_private(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix('.tmp')
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        json.dump(data, handle, indent=1)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


class RunLock:
    """Held by the one process that runs this install's device sync: the app,
    or ``cognitrix pair`` while the app is stopped. A lock on a file in the
    devices folder, so it is let go when the process ends however it ends.

    The sync port can't tell the two apart: an app that isn't in a group yet
    doesn't listen on it."""

    def __init__(self, path: Path):
        self.path = path
        self._handle: Any = None

    @property
    def held(self) -> bool:
        return self._handle is not None

    def acquire(self) -> bool:
        """True when this process holds the lock now (or it can't be told:
        a folder that can't be written must not stop the app)."""
        if self._handle is not None:
            return True
        try:
            handle = open(self.path, 'a+b')  # noqa: SIM115 - kept open while held
        except OSError:
            return True
        try:
            if os.name == 'nt':
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            if os.name == 'nt':
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        finally:
            handle.close()


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode('ascii').rstrip('=')


def unb64(text: str) -> bytes:
    text = str(text or '')
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


def device_id_for(public_key: str) -> str:
    """A device's id is worked out from its public key, so it can't be claimed
    by a device without that key."""
    digest = hashlib.sha256(unb64(public_key)).digest()
    return base64.b32encode(digest).decode('ascii').lower()[:20]


def default_name() -> str:
    name = (socket.gethostname() or '').split('.')[0].strip()
    return name[:60] or f'{_platform.system() or "This"} device'


class Identity:
    def __init__(self, key: Ed25519PrivateKey, name: str):
        self.key = key
        self.name = name
        raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        self.public_key = b64(raw)
        self.id = device_id_for(self.public_key)

    def sign(self, message: bytes) -> str:
        return b64(self.key.sign(message))


def verify(public_key: str, message: bytes, signature: str) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(unb64(public_key)).verify(unb64(signature), message)
        return True
    except Exception:  # noqa: BLE001 - any bad key, signature or encoding
        return False


class Home:
    """One device's folder of sync files (``device.json``, ``group.json``,
    ``settings.json``). The app uses ``home()``; tests make their own."""

    def __init__(self, path: Path | None = None):
        self._path = path
        self._identity: Identity | None = None

    def folder(self) -> Path:
        if self._path is None:
            return folder()
        self._path.mkdir(parents=True, exist_ok=True)
        return self._path

    def identity(self) -> Identity:
        """This device's identity, made the first time it is needed."""
        with _lock:
            path = self.folder() / 'device.json'
            data = _read(path)
            if self._identity is not None and data.get('public_key') == self._identity.public_key:
                self._identity.name = str(data.get('name') or self._identity.name)
                return self._identity
            key = None
            if data.get('private_key'):
                try:
                    key = Ed25519PrivateKey.from_private_bytes(unb64(data['private_key']))
                except Exception:  # noqa: BLE001 - a damaged file makes a new identity
                    key = None
            if key is None:
                key = Ed25519PrivateKey.generate()
                raw = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                        serialization.NoEncryption())
                data = {'private_key': b64(raw), 'name': default_name(), 'made_at': int(time.time())}
            self._identity = Identity(key, str(data.get('name') or default_name()))
            data['public_key'] = self._identity.public_key
            data['id'] = self._identity.id
            _write_private(path, data)
            return self._identity

    def rename(self, name: str) -> str:
        name = ' '.join(str(name or '').split())[:60]
        if not name:
            raise ValueError('Give this device a name.')
        me = self.identity()
        with _lock:
            path = self.folder() / 'device.json'
            data = _read(path)
            data['name'] = name
            _write_private(path, data)
            me.name = name
        return name

    def group(self) -> dict[str, Any]:
        """{} when this device isn't in a group, else {id, owner, joined_at,
        removed?}. ``owner`` is the local person (users.id here) whose things sync."""
        return _read(self.folder() / 'group.json')

    def save_group(self, data: dict[str, Any]) -> None:
        with _lock:
            _write_private(self.folder() / 'group.json', data)

    def leave_group(self) -> None:
        with _lock:
            try:
                (self.folder() / 'group.json').unlink()
            except FileNotFoundError:
                pass

    def new_group(self, owner: str) -> dict[str, Any]:
        data = {'id': secrets.token_hex(8), 'owner': str(owner), 'joined_at': int(time.time())}
        self.save_group(data)
        return data

    def settings(self) -> dict[str, Any]:
        """Device-local sync settings: {port, public_address, routes:{device: [..]}, peers:{device:{...}}}."""
        return _read(self.folder() / 'settings.json')

    def save_settings(self, data: dict[str, Any]) -> None:
        with _lock:
            _write_private(self.folder() / 'settings.json', data)


_home: Home | None = None


def home() -> Home:
    global _home
    if _home is None:
        _home = Home()
    return _home


def reset_cache() -> None:
    global _home
    _home = None
