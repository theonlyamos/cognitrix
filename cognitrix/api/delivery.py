"""Getting the app's files and answers to a browser quickly.

Two things, both for a browser that is not on the same computer as the engine
(a server someone hosts, or the app reached over Tailscale):

- The built app's files in ``/assets`` have a fingerprint of their content in
  their name, so a browser may keep them for good. Without being told so it
  asked the server about each of them again on most visits.
- Text is sent compressed. The app's main script is 1.4 MB and the agents
  list can be most of a megabyte; both shrink to under a third of that.

The desktop app's window talks to an engine on the same computer, where
compressing only costs time, so answers there are sent as they are.
"""
from __future__ import annotations

import asyncio
import gzip
import ipaddress
import mimetypes
from collections import OrderedDict

ASSET_CACHE = b'public, max-age=31536000, immutable'
FONT_CACHE = b'public, max-age=604800'

MIN_BYTES = 1024
# Above this a compressed answer is not worth holding in memory to build.
MAX_BYTES = 16 * 1024 * 1024
LEVEL = 6
# Compressing more than this runs on a worker thread, so other requests carry on.
THREAD_BYTES = 64 * 1024

COMPRESSIBLE = (
    b'application/json', b'text/javascript', b'application/javascript', b'text/css', b'text/html',
    b'text/plain', b'image/svg+xml', b'application/manifest+json', b'text/markdown', b'text/csv',
)

# Compressed copies of the app's own files, which never change under a name.
# Least recently used first, so the files still being asked for stay.
_KEPT_MAX_BYTES = 48 * 1024 * 1024
_kept: OrderedDict[tuple[str, bytes], bytes] = OrderedDict()
_kept_bytes = 0


def _header(headers: list[tuple[bytes, bytes]], name: bytes) -> bytes:
    for key, value in headers:
        if key.lower() == name:
            return value
    return b''


def _tokens(headers: list[tuple[bytes, bytes]], name: bytes) -> list[bytes]:
    """The comma-separated items of every header called ``name``, in order."""
    return [item.strip() for key, value in headers if key.lower() == name
            for item in value.split(b',') if item.strip()]


def _accepts_gzip(request_headers: list[tuple[bytes, bytes]]) -> bool:
    """Whether the browser takes gzip: named (or x-gzip) with a weight above 0."""
    for item in _tokens(request_headers, b'accept-encoding'):
        coding, *params = item.split(b';')
        if coding.strip().lower() not in (b'gzip', b'x-gzip'):
            continue
        weight = 1.0
        for param in params:
            key, _, value = param.partition(b'=')
            if key.strip().lower() == b'q':
                try:
                    weight = float(value.strip())
                except ValueError:
                    weight = 0.0
        if weight > 0:
            return True
    return False


def _directives(headers: list[tuple[bytes, bytes]]) -> set[bytes]:
    """The directive names of every Cache-Control header, lower case."""
    return {item.split(b'=')[0].strip().lower() for item in _tokens(headers, b'cache-control')}


def _loopback(host: str) -> bool:
    if host == 'localhost':
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(address, 'ipv4_mapped', None)
    return address.is_loopback or bool(mapped and mapped.is_loopback)


def _far_away(scope: dict, request_headers: list[tuple[bytes, bytes]]) -> bool:
    """Whether the browser is on another computer than the engine."""
    if scope.get('cognitrix.door') in ('tailnet', 'public'):
        return True
    if _header(request_headers, b'x-forwarded-for') or _header(request_headers, b'forwarded'):
        return True  # a proxy on this computer passing on someone else's request
    client = scope.get('client')
    return bool(client) and not _loopback(str(client[0]))


def _keep(key: tuple[str, bytes], body: bytes) -> None:
    global _kept_bytes
    old = _kept.pop(key, None)
    if old is not None:
        _kept_bytes -= len(old)  # two requests compressed the same file at once
    if len(body) > _KEPT_MAX_BYTES // 4:
        return
    _kept[key] = body
    _kept_bytes += len(body)
    while _kept_bytes > _KEPT_MAX_BYTES and _kept:
        _, dropped = _kept.popitem(last=False)
        _kept_bytes -= len(dropped)


def _kept_copy(key: tuple[str, bytes] | None) -> bytes | None:
    packed = _kept.get(key) if key else None
    if packed is not None:
        _kept.move_to_end(key)
    return packed


def _cache_rule(path: str) -> bytes:
    if path.startswith('/assets/'):
        return ASSET_CACHE
    if path.startswith(('/fonts/', '/webfonts/')):
        return FONT_CACHE
    return b''


def _with_vary(headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    """``headers`` saying the answer depends on Accept-Encoding, every Vary merged into one."""
    names = _tokens(headers, b'vary')
    lowered = [name.lower() for name in names]
    if b'*' in lowered or b'accept-encoding' in lowered:
        return headers
    headers = [(k, v) for k, v in headers if k.lower() != b'vary']
    headers.append((b'vary', b', '.join([*names, b'Accept-Encoding'])))
    return headers


def _guessed_type(path: str) -> bytes:
    if path.endswith('/'):
        return b'text/html'  # a folder's index page
    return (mimetypes.guess_type(path)[0] or '').encode().lower()


class FastDelivery:
    """Plain ASGI middleware: long-lived caching for fingerprinted files, and
    compression of whole text answers for browsers on another computer.

    Only answers that say how long they are get compressed. Streams (a chat
    reply as it is written, event streams, downloads in pieces) have no length
    up front and pass through untouched, message by message. Answers that ask
    not to be changed (``no-transform``) or kept (``no-store``) are not
    compressed, nor are hosted apps' own pages, which may mix a secret with
    what a visitor typed (BREACH)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        method = scope.get('method')
        if scope['type'] != 'http' or method not in ('GET', 'HEAD'):
            return await self.app(scope, receive, send)
        path = scope.get('path', '')
        cache_rule = _cache_rule(path)
        request_headers = list(scope.get('headers') or [])
        may_compress = (
            method == 'GET'
            and _accepts_gzip(request_headers)
            and not _header(request_headers, b'range')
            and _far_away(scope, request_headers)
        )
        guessed = _guessed_type(path)
        if (may_compress and 'http.response.pathsend' in (scope.get('extensions') or {})
                and (not guessed or guessed in COMPRESSIBLE)):
            # Have files that may be text sent as bytes we can compress, not as a
            # path for the server to send. Pictures and downloads keep the fast way.
            extensions = {k: v for k, v in scope['extensions'].items() if k != 'http.response.pathsend'}
            scope = {**scope, 'extensions': extensions}

        start: dict | None = None
        compressing = False
        chunks: list[bytes] = []
        held = 0

        async def let_go():
            """Stop compressing: send what was held back as it is."""
            nonlocal start, compressing, held
            compressing = False
            await send(start)
            start = None
            if chunks:
                body = b''.join(chunks)
                chunks.clear()
                held = 0
                await send({'type': 'http.response.body', 'body': body, 'more_body': True})

        async def deliver(message):
            nonlocal start, compressing, held
            if message['type'] == 'http.response.start':
                chunks.clear()
                held = 0
                headers = list(message.get('headers') or [])
                status = message.get('status')
                content_type = _header(headers, b'content-type').split(b';')[0].strip().lower()
                kind = content_type or (guessed if status == 304 else b'')
                directives = _directives(headers)
                if (cache_rule and status in (200, 206, 304) and kind != b'text/html'
                        and not _header(headers, b'cache-control')):
                    # Never on a page: a missing file answered with the app's
                    # index.html must not be kept for a year under that name.
                    headers.append((b'cache-control', cache_rule))
                    directives = _directives(headers)
                length = _header(headers, b'content-length')
                varies = (
                    status in (200, 304) and kind in COMPRESSIBLE
                    and not _header(headers, b'content-encoding')
                    and not directives & {b'no-store', b'no-transform'}
                    and not (kind == b'text/html' and path.startswith('/a/'))
                )
                compressing = (
                    may_compress and varies and status == 200
                    and length.isdigit() and MIN_BYTES <= int(length) <= MAX_BYTES
                )
                if varies and (compressing or b'public' in directives):
                    # Caches between here and the browser keep one copy per Accept-Encoding.
                    headers = _with_vary(headers)
                message = {**message, 'headers': headers}
                if compressing:
                    start = message  # sent once the body is here and compressed
                    return
                return await send(message)
            if not compressing:
                return await send(message)
            if message['type'] != 'http.response.body':
                await let_go()  # e.g. a file sent by path after all
                return await send(message)
            piece = message.get('body', b'')
            chunks.append(piece)
            held += len(piece)
            if held > MAX_BYTES:
                await let_go()  # longer than it said: no longer worth compressing
                if message.get('more_body'):
                    return
                return await send({'type': 'http.response.body', 'body': b''})
            if message.get('more_body'):
                return
            body = b''.join(chunks)
            chunks.clear()
            held = 0
            headers = list(start.get('headers') or [])
            etag = _header(headers, b'etag')
            key = (path, etag) if cache_rule and etag else None
            packed = _kept_copy(key)
            if packed is None:
                if len(body) >= THREAD_BYTES:
                    packed = await asyncio.to_thread(gzip.compress, body, LEVEL)
                else:
                    packed = gzip.compress(body, LEVEL)
                if len(packed) < len(body) and key:
                    _keep(key, packed)
            if len(packed) >= len(body):
                await send(start)
                return await send({'type': 'http.response.body', 'body': body})
            drop = (b'content-length', b'accept-ranges', b'etag')
            headers = [(k, v) for k, v in headers if k.lower() not in drop]
            headers += [(b'content-encoding', b'gzip'), (b'content-length', str(len(packed)).encode())]
            if etag:
                # Weak: the compressed bytes are not the ones a byte range of
                # this file (If-Range) would be cut from. Still matches for a 304.
                headers.append((b'etag', etag if etag[:2] in (b'W/', b'w/') else b'W/' + etag))
            await send({**start, 'headers': headers})
            await send({'type': 'http.response.body', 'body': packed})

        await self.app(scope, receive, deliver)
