"""Tests for POST /api/v1/media/external-image SSRF-hardened raster image proxy."""
from __future__ import annotations

import asyncio
import gzip
import socket
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from cognitrix.api import main
from cognitrix.api.routes import external_media
from cognitrix.common.security import AuthContext, get_auth_context, jwt_only

_ENDPOINT = '/api/v1/media/external-image'

_PNG_BYTES = (
    b'\x89PNG\r\n\x1a\n'
    b'\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89'
)
_JPEG_BYTES = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9'
_GIF_BYTES = b'GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;'
_WEBP_BYTES = b'RIFF\x14\x00\x00\x00WEBPVP8 \x08\x00\x00\x00\x00\x00\x00\x00'
_AVIF_BYTES = b'\x00\x00\x00\x18ftypavif\x00\x00\x00\x00avifmif1'
_AVIF_MIF1_BYTES = b'\x00\x00\x00\x18ftypmif1\x00\x00\x00\x00miafavif'


def _addrinfo(ip: str, port: int = 443):
    family = socket.AF_INET6 if ':' in ip else socket.AF_INET
    sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', sockaddr)


@pytest.fixture
def authed_client():
    ctx = AuthContext(user=SimpleNamespace(id='u1', email='user@example.com'))
    main.app.dependency_overrides[jwt_only] = lambda: ctx
    try:
        yield TestClient(main.app)
    finally:
        main.app.dependency_overrides.pop(jwt_only, None)


def _patch_dns(monkeypatch, mapping: dict[str, list[str]]):
    def fake_getaddrinfo(host, port, *_args, **_kwargs):
        ips = mapping.get(host)
        if ips is None:
            raise socket.gaierror(f'unmocked host: {host}')
        return [_addrinfo(ip, int(port or 443)) for ip in ips]

    monkeypatch.setattr(external_media.socket, 'getaddrinfo', fake_getaddrinfo)


def _patch_transport(monkeypatch, handler):
    def fake_client():
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            follow_redirects=False,
            trust_env=False,
            timeout=httpx.Timeout(external_media.EXTERNAL_IMAGE_TIMEOUT_SECONDS),
        )

    monkeypatch.setattr(external_media, '_new_http_client', fake_client)


# ---------------------------------------------------------------------------
# Auth & HTTP method enforcement
# ---------------------------------------------------------------------------

def test_external_image_requires_auth():
    client = TestClient(main.app)
    res = client.post(_ENDPOINT, json={'url': 'https://cdn.example.com/a.png'})
    assert res.status_code == 401


def test_external_image_rejects_api_keys_via_jwt_only():
    fake_key = SimpleNamespace(id='k1', scopes=['read', 'write'])
    ctx = AuthContext(user=SimpleNamespace(id='u1', email='user@example.com'), api_key=fake_key)
    main.app.dependency_overrides[get_auth_context] = lambda: ctx
    try:
        client = TestClient(main.app)
        res = client.post(_ENDPOINT, json={'url': 'https://cdn.example.com/a.png'})
        assert res.status_code == 403
    finally:
        main.app.dependency_overrides.pop(get_auth_context, None)


def test_external_image_rejects_get_method_with_405(authed_client):
    res = authed_client.get(_ENDPOINT, params={'url': 'https://cdn.example.com/a.png'})
    assert res.status_code == 405
    # Unauthenticated GET is also 405, and unknown API paths remain 404.
    anon = TestClient(main.app)
    assert anon.get(_ENDPOINT).status_code == 405
    assert authed_client.get('/api/v1/does-not-exist').status_code == 404


# ---------------------------------------------------------------------------
# URL syntax & SSRF guard
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('bad_url', [
    '',
    '   ',
    'file:///etc/passwd',
    'javascript:alert(1)',
    'data:image/png;base64,iVBORw0KGgo=',
    'ftp://cdn.example.com/image.png',
    'https://user:pass@cdn.example.com/image.png',
    'https://user@cdn.example.com/image.png',
    'https://cdn.example.com/a.png\r\nX-Injected: 1',
    'https://cdn.example.com/a.png\x00.jpg',
    'https://cdn.example.com/' + 'a' * 2048,
    'https:///no-host.png',
    'https://[fe80::1%25eth0]/a.png',
    'https://[2001:db8::1%eth0]/a.png',
    'https://[2606:2800:220:1:248:1893:25c8:1946%eth0]/a.png',
    'https://[2606:2800:220:1:248:1893:25c8:1946%25eth0]/a.png',
    'https://cdn%2eexample.com/a.png',
])
def test_external_image_blocks_invalid_urls_before_dns(authed_client, monkeypatch, bad_url):
    called = False

    def fail_dns(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError('DNS should not be called for invalid URLs')

    monkeypatch.setattr(external_media.socket, 'getaddrinfo', fail_dns)
    res = authed_client.post(_ENDPOINT, json={'url': bad_url})
    assert res.status_code == 400
    assert called is False


@pytest.mark.parametrize('resolved_ips', [
    ['127.0.0.1'],
    ['::1'],
    ['::ffff:127.0.0.1'],
    ['10.0.0.5'],
    ['172.16.0.10'],
    ['192.168.1.25'],
    ['100.64.0.1'],
    ['100.127.255.254'],
    ['169.254.169.254'],
    ['fe80::1'],
    ['0.0.0.0'],
    ['224.0.0.1'],
    ['fc00::1'],
    ['93.184.216.34', '127.0.0.1'],  # Mixed public + private must still be rejected
])
def test_external_image_blocks_ssrf_resolved_ips(authed_client, monkeypatch, resolved_ips):
    _patch_dns(monkeypatch, {'target.example.com': resolved_ips})

    def fail_fetch(_request):
        raise AssertionError('Outbound HTTP must never fire for disallowed IPs')

    _patch_transport(monkeypatch, fail_fetch)
    res = authed_client.post(_ENDPOINT, json={'url': 'https://target.example.com/img.png'})
    assert res.status_code == 400


def test_external_image_blocks_public_to_private_redirect(authed_client, monkeypatch):
    _patch_dns(monkeypatch, {
        'public.example.com': ['93.184.216.34'],
        'internal.example.com': ['127.0.0.1'],
    })
    seen_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.headers.get('host', ''))
        return httpx.Response(302, headers={'Location': 'http://internal.example.com/secret.png'})

    _patch_transport(monkeypatch, handler)
    res = authed_client.post(_ENDPOINT, json={'url': 'https://public.example.com/start.png'})
    assert res.status_code == 400
    assert seen_hosts == ['public.example.com']


def test_external_image_enforces_max_redirect_hops(authed_client, monkeypatch):
    _patch_dns(monkeypatch, {'loop.example.com': ['93.184.216.34']})
    count = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        return httpx.Response(302, headers={'Location': f'/hop-{count}.png'})

    _patch_transport(monkeypatch, handler)
    res = authed_client.post(_ENDPOINT, json={'url': 'https://loop.example.com/start.png'})
    assert res.status_code == 502
    assert count == external_media.MAX_REDIRECTS + 1


# ---------------------------------------------------------------------------
# Content-Type / magic-byte sniffing, size limits, upstream errors, headers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('payload', [
    b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
    b'<?xml version="1.0"?><svg></svg>',
    b'<!DOCTYPE html><html><body><script>alert(1)</script></body></html>',
    b'plain text masquerading as png',
    b'',
])
def test_external_image_rejects_svg_html_and_unknown_even_if_claimed_png(authed_client, monkeypatch, payload):
    _patch_dns(monkeypatch, {'cdn.example.com': ['93.184.216.34']})

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=payload, headers={'Content-Type': 'image/png'})

    _patch_transport(monkeypatch, handler)
    res = authed_client.post(_ENDPOINT, json={'url': 'https://cdn.example.com/fake.png'})
    assert res.status_code == 415


def test_external_image_rejects_oversized_content_length_with_413(authed_client, monkeypatch):
    _patch_dns(monkeypatch, {'cdn.example.com': ['93.184.216.34']})

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=_PNG_BYTES,
            headers={
                'Content-Type': 'image/png',
                'Content-Length': str(external_media.MAX_EXTERNAL_IMAGE_BYTES + 1),
            },
        )

    _patch_transport(monkeypatch, handler)
    res = authed_client.post(_ENDPOINT, json={'url': 'https://cdn.example.com/huge.png'})
    assert res.status_code == 413


def test_external_image_rejects_oversized_stream_without_content_length_with_413(authed_client, monkeypatch):
    _patch_dns(monkeypatch, {'cdn.example.com': ['93.184.216.34']})
    chunk_size = 512 * 1024
    chunks_needed = (external_media.MAX_EXTERNAL_IMAGE_BYTES // chunk_size) + 2

    class _LargeStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _PNG_BYTES + b'\x00' * (chunk_size - len(_PNG_BYTES))
            for _ in range(chunks_needed - 1):
                yield b'\x00' * chunk_size

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_LargeStream(), headers={'Content-Type': 'image/png'})

    _patch_transport(monkeypatch, handler)
    res = authed_client.post(_ENDPOINT, json={'url': 'https://cdn.example.com/stream.png'})
    assert res.status_code == 413


def test_external_image_rejects_non_2xx_upstream_with_502(authed_client, monkeypatch):
    _patch_dns(monkeypatch, {'cdn.example.com': ['93.184.216.34']})

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, content=b'not found')

    _patch_transport(monkeypatch, handler)
    res = authed_client.post(_ENDPOINT, json={'url': 'https://cdn.example.com/missing.png'})
    assert res.status_code == 502


@pytest.mark.parametrize(('payload', 'expected_mime'), [
    (_PNG_BYTES, 'image/png'),
    (_JPEG_BYTES, 'image/jpeg'),
    (_GIF_BYTES, 'image/gif'),
    (_WEBP_BYTES, 'image/webp'),
    (_AVIF_BYTES, 'image/avif'),
    (_AVIF_MIF1_BYTES, 'image/avif'),
])
def test_external_image_returns_canonical_mime_security_headers_and_pins_ip_and_sni(
    authed_client, monkeypatch, payload, expected_mime,
):
    _patch_dns(monkeypatch, {'cdn.example.com': ['93.184.216.34']})
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        # Intentionally lie about upstream Content-Type to verify magic-byte canonicalization
        return httpx.Response(200, content=payload, headers={'Content-Type': 'application/octet-stream'})

    _patch_transport(monkeypatch, handler)
    res = authed_client.post(
        _ENDPOINT,
        json={'url': 'https://cdn.example.com/chart.img?v=1'},
        headers={'Cookie': 'session=secret'},
    )
    assert res.status_code == 200
    assert res.content == payload
    assert res.headers['content-type'] == expected_mime
    assert res.headers['x-content-type-options'] == 'nosniff'
    assert res.headers['content-security-policy'] == "default-src 'none'; sandbox"
    assert res.headers['cache-control'] == 'private, no-store'
    assert res.headers['referrer-policy'] == 'no-referrer'

    assert len(captured) == 1
    out_req = captured[0]
    assert str(out_req.url) == 'https://93.184.216.34/chart.img?v=1'
    assert out_req.headers['host'] == 'cdn.example.com'
    assert out_req.headers['accept-encoding'] == 'identity'
    assert out_req.headers['connection'] == 'close'
    assert out_req.extensions.get('sni_hostname') == 'cdn.example.com'
    assert isinstance(out_req.extensions.get('sni_hostname'), str)
    assert 'cookie' not in out_req.headers
    assert 'authorization' not in out_req.headers
    assert 'image/png' in out_req.headers['accept']


def test_external_image_follows_valid_public_redirect_and_revalidates_hop(authed_client, monkeypatch):
    _patch_dns(monkeypatch, {
        'short.example.com': ['93.184.216.34'],
        'assets.example.com': ['1.1.1.1'],
    })
    hops: list[tuple[str, str, str | None, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hops.append((
            str(request.url),
            request.headers['host'],
            request.extensions.get('sni_hostname'),
            request.headers.get('connection', ''),
        ))
        if request.headers['host'] == 'short.example.com':
            return httpx.Response(301, headers={'Location': 'https://assets.example.com:8443/final.webp'})
        return httpx.Response(200, content=_WEBP_BYTES, headers={'Content-Type': 'image/webp'})

    _patch_transport(monkeypatch, handler)
    res = authed_client.post(_ENDPOINT, json={'url': 'https://short.example.com/go'})
    assert res.status_code == 200
    assert res.headers['content-type'] == 'image/webp'
    assert res.content == _WEBP_BYTES
    assert hops == [
        ('https://93.184.216.34/go', 'short.example.com', 'short.example.com', 'close'),
        ('https://1.1.1.1:8443/final.webp', 'assets.example.com:8443', 'assets.example.com', 'close'),
    ]


def test_external_image_pins_public_ipv6_with_brackets_and_sni(authed_client, monkeypatch):
    _patch_dns(monkeypatch, {'v6.example.com': ['2606:2800:220:1:248:1893:25c8:1946']})
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, content=_PNG_BYTES, headers={'Content-Type': 'image/png'})

    _patch_transport(monkeypatch, handler)
    res = authed_client.post(_ENDPOINT, json={'url': 'https://v6.example.com/photo.png'})
    assert res.status_code == 200
    assert res.headers['content-type'] == 'image/png'
    assert len(captured) == 1
    assert str(captured[0].url) == 'https://[2606:2800:220:1:248:1893:25c8:1946]/photo.png'
    assert captured[0].headers['host'] == 'v6.example.com'
    assert captured[0].extensions.get('sni_hostname') == 'v6.example.com'
    assert isinstance(captured[0].extensions.get('sni_hostname'), str)


def test_external_image_http_client_disables_keepalive_and_redirects():
    client = external_media._new_http_client()
    try:
        assert client.follow_redirects is False
        assert client._trust_env is False
        assert client._transport._pool._max_keepalive_connections == 0
    finally:
        asyncio.run(client.aclose())


@pytest.mark.parametrize(('url', 'expected_target', 'expected_host'), [
    ('https://93.184.216.34/pic.png', 'https://93.184.216.34/pic.png', '93.184.216.34'),
    (
        'https://[2606:2800:220:1:248:1893:25c8:1946]/pic.png',
        'https://[2606:2800:220:1:248:1893:25c8:1946]/pic.png',
        '[2606:2800:220:1:248:1893:25c8:1946]',
    ),
])
def test_external_image_omits_sni_for_ip_literals(authed_client, monkeypatch, url, expected_target, expected_host):
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, content=_PNG_BYTES, headers={'Content-Type': 'image/png'})

    _patch_transport(monkeypatch, handler)
    res = authed_client.post(_ENDPOINT, json={'url': url})
    assert res.status_code == 200
    assert len(captured) == 1
    assert str(captured[0].url) == expected_target
    assert captured[0].headers['host'] == expected_host
    assert 'sni_hostname' not in captured[0].extensions


@pytest.mark.parametrize('exc_cls', [httpx.ConnectError, httpx.ConnectTimeout])
def test_external_image_dual_stack_falls_back_to_next_validated_ip(authed_client, monkeypatch, exc_cls):
    _patch_dns(monkeypatch, {
        'dual.example.com': ['2606:2800:220:1:248:1893:25c8:1946', '93.184.216.34'],
    })
    attempts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(str(request.url))
        if len(attempts) == 1:
            raise exc_cls('IPv6 unreachable', request=request)
        return httpx.Response(200, content=_PNG_BYTES, headers={'Content-Type': 'image/png'})

    _patch_transport(monkeypatch, handler)
    res = authed_client.post(_ENDPOINT, json={'url': 'https://dual.example.com/a.png'})
    assert res.status_code == 200
    assert res.content == _PNG_BYTES
    assert attempts == [
        'https://[2606:2800:220:1:248:1893:25c8:1946]/a.png',
        'https://93.184.216.34/a.png',
    ]


def test_external_image_returns_502_when_all_validated_ips_fail_connect(authed_client, monkeypatch):
    _patch_dns(monkeypatch, {'down.example.com': ['93.184.216.34', '1.1.1.1']})
    attempts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(str(request.url))
        raise httpx.ConnectError('connection refused', request=request)

    _patch_transport(monkeypatch, handler)
    res = authed_client.post(_ENDPOINT, json={'url': 'https://down.example.com/a.png'})
    assert res.status_code == 502
    assert attempts == ['https://93.184.216.34/a.png', 'https://1.1.1.1/a.png']


@pytest.mark.parametrize('encoding', ['gzip', 'deflate', 'br', 'gzip, br'])
def test_external_image_rejects_compressed_content_encoding_to_prevent_decompression_bombs(
    authed_client, monkeypatch, encoding,
):
    _patch_dns(monkeypatch, {'cdn.example.com': ['93.184.216.34']})
    gzipped_png = gzip.compress(_PNG_BYTES)
    stream_read = False

    class _CompressedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal stream_read
            stream_read = True
            yield gzipped_png

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers['accept-encoding'] == 'identity'
        return httpx.Response(
            200,
            stream=_CompressedStream(),
            headers={'Content-Type': 'image/png', 'Content-Encoding': encoding},
        )

    _patch_transport(monkeypatch, handler)
    res = authed_client.post(_ENDPOINT, json={'url': 'https://cdn.example.com/bomb.png'})
    assert res.status_code == 415
    assert stream_read is False


def test_external_image_reads_raw_wire_bytes_via_aiter_raw_without_decompressing(authed_client, monkeypatch):
    _patch_dns(monkeypatch, {'cdn.example.com': ['93.184.216.34']})
    gzipped_png = gzip.compress(_PNG_BYTES)

    class _RawStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield gzipped_png

    _patch_transport(
        monkeypatch,
        lambda _req: httpx.Response(200, stream=_RawStream(), headers={'Content-Type': 'image/png'}),
    )
    res = authed_client.post(_ENDPOINT, json={'url': 'https://cdn.example.com/raw-gz.png'})
    assert res.status_code == 415


def test_external_image_accepts_explicit_identity_content_encoding(authed_client, monkeypatch):
    _patch_dns(monkeypatch, {'cdn.example.com': ['93.184.216.34']})

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=_PNG_BYTES,
            headers={'Content-Type': 'image/png', 'Content-Encoding': 'identity'},
        )

    _patch_transport(monkeypatch, handler)
    res = authed_client.post(_ENDPOINT, json={'url': 'https://cdn.example.com/ok.png'})
    assert res.status_code == 200
    assert res.content == _PNG_BYTES


def test_external_image_aborts_non_raster_stream_after_first_16_bytes(authed_client, monkeypatch):
    _patch_dns(monkeypatch, {'cdn.example.com': ['93.184.216.34']})
    chunks_yielded = 0

    class _LargeHtmlStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal chunks_yielded
            chunks_yielded += 1
            yield b'<!DOCTYPE html><html><body>not an image'
            for _ in range(50):
                chunks_yielded += 1
                yield b'A' * 65536

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_LargeHtmlStream(), headers={'Content-Type': 'image/png'})

    _patch_transport(monkeypatch, handler)
    res = authed_client.post(_ENDPOINT, json={'url': 'https://cdn.example.com/huge.html'})
    assert res.status_code == 415
    assert chunks_yielded == 1


def test_external_image_handles_split_chunk_avif_mif1_and_rejects_non_avif_mif1_early(authed_client, monkeypatch):
    _patch_dns(monkeypatch, {'cdn.example.com': ['93.184.216.34']})

    class _SplitAvifStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _AVIF_MIF1_BYTES[:16]
            yield _AVIF_MIF1_BYTES[16:]

    _patch_transport(
        monkeypatch,
        lambda _req: httpx.Response(200, stream=_SplitAvifStream(), headers={'Content-Type': 'application/octet-stream'}),
    )
    ok = authed_client.post(_ENDPOINT, json={'url': 'https://cdn.example.com/split.avif'})
    assert ok.status_code == 200
    assert ok.headers['content-type'] == 'image/avif'
    assert ok.content == _AVIF_MIF1_BYTES

    chunks_yielded = 0

    class _FakeMif1Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal chunks_yielded
            chunks_yielded += 1
            yield b'\x00\x00\x00\x18ftypmif1\x00\x00\x00\x00'
            chunks_yielded += 1
            yield b'isommp41'
            for _ in range(20):
                chunks_yielded += 1
                yield b'\x00' * 65536

    _patch_transport(
        monkeypatch,
        lambda _req: httpx.Response(200, stream=_FakeMif1Stream(), headers={'Content-Type': 'image/avif'}),
    )
    bad = authed_client.post(_ENDPOINT, json={'url': 'https://cdn.example.com/fake.mp4'})
    assert bad.status_code == 415
    assert chunks_yielded == 2


def test_external_image_enforces_dns_timeout(authed_client, monkeypatch):
    monkeypatch.setattr(external_media, 'EXTERNAL_IMAGE_DNS_TIMEOUT_SECONDS', 0.05)

    def slow_dns(*_args, **_kwargs):
        time.sleep(0.3)
        return [_addrinfo('93.184.216.34', 443)]

    monkeypatch.setattr(external_media.socket, 'getaddrinfo', slow_dns)
    res = authed_client.post(_ENDPOINT, json={'url': 'https://slowdns.example.com/a.png'})
    assert res.status_code == 504


def test_external_image_enforces_total_wall_clock_timeout_on_slow_trickle(authed_client, monkeypatch):
    monkeypatch.setattr(external_media, 'EXTERNAL_IMAGE_TOTAL_TIMEOUT_SECONDS', 0.1)
    _patch_dns(monkeypatch, {'trickle.example.com': ['93.184.216.34']})

    class _SlowTrickleStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _PNG_BYTES
            for _ in range(20):
                await asyncio.sleep(0.05)
                yield b'\x00' * 1024

    _patch_transport(
        monkeypatch,
        lambda _req: httpx.Response(200, stream=_SlowTrickleStream(), headers={'Content-Type': 'image/png'}),
    )
    res = authed_client.post(_ENDPOINT, json={'url': 'https://trickle.example.com/slow.png'})
    assert res.status_code == 504
