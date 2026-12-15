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
_KEPT_MAX_BYTES = 48 * 1024 * 1024
_kept: OrderedDict[tuple[str, bytes], bytes] = OrderedDict()
_kept_bytes = 0

_LOOPBACK = ('127.0.0.1', '::1', 'localhost')


def _header(headers: list[tuple[bytes, bytes]], name: bytes) -> bytes:
    for key, value in headers:
        if key.lower() == name:
            return value
    return b''


def _far_away(scope: dict, request_headers: list[tuple[bytes, bytes]]) -> bool:
    """Whether the browser is on another computer than the engine."""
    if scope.get('cognitrix.door') in ('tailnet', 'public'):
        return True
    if _header(request_headers, b'x-forwarded-for') or _header(request_headers, b'forwarded'):
        return True  # a proxy on this computer passing on someone else's request
    client = scope.get('client')
    return bool(client) and str(client[0]) not in _LOOPBACK


def _keep(key: tuple[str, bytes], body: bytes) -> None:
    global _kept_bytes
    if len(body) > _KEPT_MAX_BYTES // 4:
        return
    _kept[key] = body
    _kept_bytes += len(body)
    while _kept_bytes > _KEPT_MAX_BYTES and _kept:
        _, dropped = _kept.popitem(last=False)
        _kept_bytes -= len(dropped)


def _cache_rule(path: str) -> bytes:
    if path.startswith('/assets/'):
        return ASSET_CACHE
    if path.startswith(('/fonts/', '/webfonts/')):
        return FONT_CACHE
    return b''


class FastDelivery:
    """Plain ASGI middleware: long-lived caching for fingerprinted files, and
    compression of whole text answers for browsers on another computer.

    Only answers that say how long they are get compressed. Streams (a chat
    reply as it is written, event streams, downloads in pieces) have no length
    up front and pass through untouched, message by message."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or scope.get('method') != 'GET':
            return await self.app(scope, receive, send)
        path = scope.get('path', '')
        cache_rule = _cache_rule(path)
        request_headers = list(scope.get('headers') or [])
        may_compress = (
            b'gzip' in _header(request_headers, b'accept-encoding').lower()
            and not _header(request_headers, b'range')
            and _far_away(scope, request_headers)
        )
        if not cache_rule and not may_compress:
            return await self.app(scope, receive, send)
        if may_compress and 'http.response.pathsend' in (scope.get('extensions') or {}):
            # Have files sent as bytes we can compress, not as a path for the server to send.
            extensions = {k: v for k, v in scope['extensions'].items() if k != 'http.response.pathsend'}
            scope = {**scope, 'extensions': extensions}

        start: dict | None = None
        compressing = False
        chunks: list[bytes] = []

        async def deliver(message):
            nonlocal start, compressing
            if message['type'] == 'http.response.start':
                headers = list(message.get('headers') or [])
                status = message.get('status')
                if cache_rule and status in (200, 206) and not _header(headers, b'cache-control'):
                    headers.append((b'cache-control', cache_rule))
                    message = {**message, 'headers': headers}
                length = _header(headers, b'content-length')
                content_type = _header(headers, b'content-type').split(b';')[0].strip().lower()
                compressing = (
                    may_compress and status == 200 and content_type in COMPRESSIBLE
                    and not _header(headers, b'content-encoding')
                    and length.isdigit() and MIN_BYTES <= int(length) <= MAX_BYTES
                )
                if compressing:
                    start = message  # sent once the body is here and compressed
                    return
                return await send(message)
            if message['type'] != 'http.response.body' or not compressing:
                return await send(message)
            chunks.append(message.get('body', b''))
            if message.get('more_body'):
                return
            body = b''.join(chunks)
            headers = list(start.get('headers') or [])
            key = (path, _header(headers, b'etag')) if cache_rule and _header(headers, b'etag') else None
            packed = _kept.get(key) if key else None
            if packed is None:
                if len(body) >= THREAD_BYTES:
                    packed = await asyncio.to_thread(gzip.compress, body, LEVEL)
                else:
                    packed = gzip.compress(body, LEVEL)
                if key:
                    _keep(key, packed)
            if len(packed) >= len(body):
                await send(start)
                return await send({'type': 'http.response.body', 'body': body})
            headers = [(k, v) for k, v in headers if k.lower() not in (b'content-length', b'accept-ranges')]
            headers += [(b'content-encoding', b'gzip'), (b'content-length', str(len(packed)).encode())]
            vary = _header(headers, b'vary')
            if b'accept-encoding' not in vary.lower():
                headers = [(k, v) for k, v in headers if k.lower() != b'vary']
                headers.append((b'vary', (vary + b', ' if vary else b'') + b'Accept-Encoding'))
            await send({**start, 'headers': headers})
            await send({'type': 'http.response.body', 'body': packed})

        await self.app(scope, receive, deliver)
