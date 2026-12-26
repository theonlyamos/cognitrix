"""The connection between two devices: signed, then encrypted.

Both sides prove they hold their device key (Ed25519 signatures over the whole
opening exchange), agree a fresh key with X25519, and from then on every
message is a compressed JSON object sealed with ChaCha20-Poly1305. So plain
``ws://`` on a home network or a tailnet is as private as https, and a
machine in the middle can't read or change anything.

Two openings:

- ``sync``: between devices already in the group. Each side checks the other
  against the group's device list (its public key pinned at pairing).
- ``pair``: a new device joining with a short code. The code never crosses
  the wire: the two devices run SPAKE2 with it, a password-authenticated key
  exchange, so a device that doesn't know the code (or a machine listening or
  pretending to be either side) learns nothing it could guess the code from
  offline: each try costs one live attempt. Both sides then prove they hold
  the SPAKE2 key, the joiner first, with an HMAC over the whole exchange, and
  that key is mixed into the channel key. The joiner trusts nothing from the
  other side, and deletes nothing, until that proof checks out. Both screens also show a check number worked out from the
  exchange; the person compares them before allowing the device.

A refusal that changes what a device does for good (``removed``) is signed
by the refusing device over the exchange, so only a real group member can
send it.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import secrets
import zlib
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from cognitrix.common.lazy import lazy_module
from cognitrix.devices.identity import Identity, b64, device_id_for, unb64, verify

# Loaded on first use: only pairing a device needs it.
_spake2 = lazy_module('spake2')
_spake2_core = lazy_module('spake2.spake2')

# 2: tables renamed and values stored differently (odbms 0.6), so a device on
# 1 can't apply these changes and is told to update.
PROTO = 'cognitrix-devices/2'
CALLS_CAPABILITY = 'calls-v1'
BLOBS_CAPABILITY = 'blobs-v1'
MAX_MESSAGE = 64 * 1024 * 1024
HANDSHAKE_TIMEOUT_S = 20
WRITE_TIMEOUT_S = 30


class WireError(Exception):
    """The other side isn't who it should be, or broke the protocol. ``code``
    is for the program, the message for the person."""

    def __init__(self, code: str, message: str = '', detail: Any = None):
        super().__init__(message or code)
        self.code = code
        self.detail = detail


def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(',', ':')).encode('utf-8')


def _eph() -> tuple[X25519PrivateKey, str]:
    key = X25519PrivateKey.generate()
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return key, b64(raw)


def _shared(key: X25519PrivateKey, other: str) -> bytes:
    try:
        return key.exchange(X25519PublicKey.from_public_bytes(unb64(other)))
    except Exception as exc:  # noqa: BLE001
        raise WireError('bad_key', 'The other device sent a broken key.') from exc


def _keys(shared: bytes, salt: bytes) -> tuple[bytes, bytes]:
    out = HKDF(algorithm=hashes.SHA256(), length=64, salt=salt, info=PROTO.encode()).derive(shared)
    return out[:32], out[32:]


class Channel:
    """Sealed JSON messages over an aiohttp WebSocket (client or server)."""

    def __init__(self, ws, send_key: bytes, recv_key: bytes, peer: dict[str, Any]):
        self.ws = ws
        self._send = ChaCha20Poly1305(send_key)
        self._recv = ChaCha20Poly1305(recv_key)
        self._sent = 0
        self._got = 0
        self.peer = peer
        # Several tasks send on one connection (sync, live changes, calls):
        # messages go out one at a time, in the order of their numbers.
        self._sending = asyncio.Lock()

    @property
    def supports_calls(self) -> bool:
        caps = self.peer.get('caps')
        return isinstance(caps, list) and CALLS_CAPABILITY in caps

    @property
    def supports_blobs(self) -> bool:
        caps = self.peer.get('caps')
        return isinstance(caps, list) and BLOBS_CAPABILITY in caps

    async def send(self, obj: dict[str, Any], *, compress: bool = True) -> None:
        raw = json.dumps(obj, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
        # Pre-compressed/blob frames skip zlib when both sides advertise blobs-v1.
        # Uncompressed JSON objects always start with '{' (0x7b), which never
        # collides with a valid RFC 1950 zlib header (low nibble 0x8).
        data = raw if (not compress and self.supports_blobs) else zlib.compress(raw, 6)
        try:
            async with asyncio.timeout(WRITE_TIMEOUT_S):
                async with self._sending:
                    nonce = self._sent.to_bytes(12, 'big')
                    self._sent += 1
                    try:
                        await self.ws.send_bytes(self._send.encrypt(nonce, data, None))
                    except asyncio.CancelledError:
                        # The frame may have partially left the socket. The next
                        # nonce is safe only on a freshly negotiated channel.
                        await self.close()
                        raise
        except TimeoutError as exc:
            raise ConnectionError('Timed out sending to the other device.') from exc

    async def recv(self) -> dict[str, Any] | None:
        """The next message, or None when the connection closed."""
        import aiohttp

        msg = await self.ws.receive()
        if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.ERROR):
            return None
        if msg.type != aiohttp.WSMsgType.BINARY:
            raise WireError('protocol', 'Unexpected message.')
        nonce = self._got.to_bytes(12, 'big')
        self._got += 1
        try:
            plaintext = self._recv.decrypt(nonce, msg.data, None)
            if self.supports_blobs and plaintext[:1] == b'{':
                data = plaintext
            else:
                data = zlib.decompress(plaintext, bufsize=1 << 20)
        except Exception as exc:  # noqa: BLE001
            raise WireError('tampered', 'A message failed its check.') from exc
        obj = json.loads(data)
        if not isinstance(obj, dict):
            raise WireError('protocol', 'Unexpected message.')
        return obj

    async def close(self) -> None:
        try:
            async with asyncio.timeout(5):
                await self.ws.close()
        except Exception:  # noqa: BLE001
            pass


async def _recv_json(ws, refusals: bool = True) -> dict[str, Any]:
    import aiohttp

    msg = await asyncio.wait_for(ws.receive(), HANDSHAKE_TIMEOUT_S)
    if msg.type != aiohttp.WSMsgType.TEXT:
        raise WireError('closed', 'The other device closed the connection.')
    try:
        obj = json.loads(msg.data)
    except ValueError as exc:
        raise WireError('protocol', 'Unexpected message.') from exc
    if not isinstance(obj, dict):
        raise WireError('protocol', 'Unexpected message.')
    if refusals and obj.get('t') == 'refused':
        code = str(obj.get('code') or 'refused')
        # Removal is only ever believed signed (dial_sync); an unsigned one
        # is just a refusal.
        raise WireError('refused' if code == 'removed' else code,
                        str(obj.get('message') or 'The other device said no.'))
    return obj


def _hello(me: Identity, extra: dict[str, Any]) -> tuple[dict[str, Any], X25519PrivateKey]:
    key, eph = _eph()
    hello = {**extra, 't': 'hello', 'proto': PROTO, 'device': me.id, 'pub': me.public_key, 'eph': eph,
             'nonce': secrets.token_hex(16), 'name': me.name}
    return hello, key


def _check_peer(hello: dict[str, Any]) -> None:
    if hello.get('proto') != PROTO:
        raise WireError('version', 'The other device runs a Cognitrix version that syncs differently. Update both.')
    pub = str(hello.get('pub') or '')
    if not pub or device_id_for(pub) != hello.get('device'):
        raise WireError('identity', "The other device's id doesn't match its key.")


# ---------------------------------------------------------------------------
# sync: two devices already in the group

async def accept_sync(ws, me: Identity, group_id: str, members: dict[str, dict[str, Any]], *,
                      extra: dict[str, Any] | None = None) -> Channel:
    """Server side. ``members``: device id -> its row in the devices list."""
    hello, key = _hello(me, {**(extra or {}), 'group': group_id, 'mode': 'sync',
                             'caps': [CALLS_CAPABILITY, BLOBS_CAPABILITY]})
    await ws.send_str(json.dumps(hello))
    theirs = await _recv_json(ws)
    _check_peer(theirs)
    member = members.get(str(theirs.get('device')))
    if not member or member.get('public_key') != theirs.get('pub') or theirs.get('group') != group_id:
        await _refuse(ws, 'unknown', "This device isn't in that device group.")
        raise WireError('unknown', 'A device outside the group tried to sync.')
    if theirs.get('to') != me.id:
        await _refuse(ws, 'wrong_device', 'Reached a different device than expected.')
        raise WireError('wrong_device', 'The other device expected someone else.')
    sig = str(theirs.pop('sig', ''))
    transcript = _canon(['sync', hello, theirs])
    if not verify(theirs['pub'], b'c' + transcript, sig):
        await _refuse(ws, 'signature', 'Bad signature.')
        raise WireError('signature', "The other device couldn't prove who it is.")
    if member.get('removed_at'):
        # Signed over this exchange (and so this group) and the removal time:
        # the removed device can trust it, nobody else can make it stop
        # syncing, and it can tell a removal older than its latest admission.
        removed_at = str(member['removed_at'])
        await ws.send_str(json.dumps({'t': 'refused', 'code': 'removed', 'removed_at': removed_at,
                                      'message': 'This device was removed from the group.',
                                      'sig': me.sign(b'r' + transcript + removed_at.encode('utf-8'))}))
        with contextlib.suppress(Exception):
            await ws.close()
        raise WireError('removed', 'A removed device tried to sync.')
    await ws.send_str(json.dumps({'t': 'ok', 'sig': me.sign(b's' + transcript)}))
    c2s, s2c = _keys(_shared(key, theirs['eph']), hashlib.sha256(transcript).digest())
    return Channel(ws, s2c, c2s, theirs)


async def dial_sync(ws, me: Identity, group_id: str, expect: dict[str, Any], *,
                    extra: dict[str, Any] | None = None) -> Channel:
    """Client side, reaching ``expect`` (its row in the devices list)."""
    theirs = await _recv_json(ws)
    _check_peer(theirs)
    if theirs.get('device') != expect.get('id') or theirs.get('pub') != expect.get('public_key'):
        raise WireError('wrong_device', 'That address answers as a different device.')
    if theirs.get('group') != group_id:
        raise WireError('unknown', 'That device is in a different group.')
    hello, key = _hello(me, {**(extra or {}), 'group': group_id, 'mode': 'sync',
                             'caps': [CALLS_CAPABILITY, BLOBS_CAPABILITY], 'to': theirs['device']})
    transcript = _canon(['sync', theirs, hello])
    await ws.send_str(json.dumps({**hello, 'sig': me.sign(b'c' + transcript)}))
    ok = await _recv_json(ws, refusals=False)
    if ok.get('t') == 'refused':
        removed_at = str(ok.get('removed_at') or '')
        if ok.get('code') == 'removed' and removed_at and verify(
                theirs['pub'], b'r' + transcript + removed_at.encode('utf-8'), str(ok.get('sig') or '')):
            raise WireError('removed', 'This device was removed from the group.', detail=removed_at)
        raise WireError('refused', str(ok.get('message') or 'The other device said no.'))
    if ok.get('t') != 'ok' or not verify(theirs['pub'], b's' + transcript, str(ok.get('sig') or '')):
        raise WireError('signature', "The other device couldn't prove who it is.")
    c2s, s2c = _keys(_shared(key, theirs['eph']), hashlib.sha256(transcript).digest())
    return Channel(ws, c2s, s2c, theirs)


async def _refuse(ws, code: str, message: str, sig: str = '') -> None:
    body = {'t': 'refused', 'code': code, 'message': message}
    if sig:
        body['sig'] = sig
    try:
        await ws.send_str(json.dumps(body))
        await ws.close()
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# pair: a new device joining with a code

def check_number(transcript: bytes) -> str:
    digest = hashlib.sha256(b'check' + transcript).digest()
    return f'{int.from_bytes(digest[:4], "big") % 10000:04d}'


# SPAKE2 names each side; both must use the same two names.
_PAKE_JOINER = b'cognitrix-pair-joiner'
_PAKE_SHOWER = b'cognitrix-pair-shower'


def _pake(side, code: str) -> tuple[Any, str]:
    """A SPAKE2 side for the code and its first message (hex)."""
    pake = side(code.encode('utf-8'), idA=_PAKE_JOINER, idB=_PAKE_SHOWER)
    return pake, pake.start().hex()


def _pake_key(pake: Any, message: Any) -> bytes:
    try:
        return pake.finish(bytes.fromhex(str(message or '')))
    except (_spake2_core.SPAKEError, ValueError, TypeError) as exc:
        raise WireError('protocol', 'The other device sent a broken pairing message.') from exc


def _proof(key: bytes, role: bytes, transcript: bytes) -> str:
    return hmac.new(key, role + transcript, hashlib.sha256).hexdigest()


class Pairing:
    """One side of a pairing exchange after the opening: the sealed channel,
    the other device's details and the check number both screens show."""

    def __init__(self, channel: Channel, peer: dict[str, Any], check: str):
        self.channel = channel
        self.peer = peer
        self.check = check


async def accept_pair(ws, me: Identity, codes: list[str]) -> tuple[Pairing, str]:
    """The device that showed the code. Returns the pairing and which code
    was used. Raises WireError('code') when the joiner doesn't know one.
    ``codes`` holds the one open code (a list so a caller can't mix them up)."""
    used = codes[0] if codes else secrets.token_hex(16)
    pake, pake_msg = _pake(_spake2.SPAKE2_B, used)
    hello, key = _hello(me, {'mode': 'pair', 'pake': pake_msg})
    await ws.send_str(json.dumps(hello))
    theirs = await _recv_json(ws)
    _check_peer(theirs)
    if theirs.get('t') != 'join':
        raise WireError('protocol', 'Unexpected message.')
    proof = str(theirs.pop('proof', ''))
    sig = str(theirs.pop('sig', ''))
    transcript = _canon(['pair', hello, theirs])
    code_key = _pake_key(pake, theirs.get('pake'))
    if not codes or not hmac.compare_digest(_proof(code_key, b'j', transcript), proof):
        await _refuse(ws, 'code', "That code is wrong or has expired. Make a new one on the other device.")
        raise WireError('code', 'Wrong code.')
    if not verify(theirs['pub'], b'j' + transcript, sig):
        await _refuse(ws, 'signature', 'Bad signature.')
        raise WireError('signature', "The joining device couldn't prove who it is.")
    await ws.send_str(json.dumps({'t': 'ok', 'sig': me.sign(b'a' + transcript),
                                  'proof': _proof(code_key, b'a', transcript)}))
    salt = hmac.new(code_key, transcript, hashlib.sha256).digest()
    j2a, a2j = _keys(_shared(key, theirs['eph']), salt)
    channel = Channel(ws, a2j, j2a, theirs)
    return Pairing(channel, theirs, check_number(transcript)), used


async def dial_pair(ws, me: Identity, code: str, extra: dict[str, Any]) -> Pairing:
    """The joining device, which typed the code."""
    theirs = await _recv_json(ws)
    _check_peer(theirs)
    if theirs.get('mode') != 'pair':
        raise WireError('protocol', "That address isn't waiting for a device to pair.")
    pake, pake_msg = _pake(_spake2.SPAKE2_A, code)
    code_key = _pake_key(pake, theirs.get('pake'))
    hello, key = _hello(me, {'mode': 'pair', 'pake': pake_msg, **extra})
    hello['t'] = 'join'
    transcript = _canon(['pair', theirs, hello])
    await ws.send_str(json.dumps({**hello, 'proof': _proof(code_key, b'j', transcript),
                                  'sig': me.sign(b'j' + transcript)}))
    ok = await _recv_json(ws)
    if ok.get('t') != 'ok' or not verify(theirs['pub'], b'a' + transcript, str(ok.get('sig') or '')):
        raise WireError('signature', "The other device couldn't prove who it is.")
    # The device that showed the code proves it knows it too: without this a
    # device at the typed address could pull this one into its own group.
    if not hmac.compare_digest(_proof(code_key, b'a', transcript), str(ok.get('proof') or '')):
        raise WireError('code', "The device at that address doesn't know this code. Check the address.")
    salt = hmac.new(code_key, transcript, hashlib.sha256).digest()
    j2a, a2j = _keys(_shared(key, theirs['eph']), salt)
    channel = Channel(ws, j2a, a2j, theirs)
    return Pairing(channel, theirs, check_number(transcript))
