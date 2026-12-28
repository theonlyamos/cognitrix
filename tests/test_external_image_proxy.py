"""Tests for POST /api/v1/media/external-image SSRF-hardened raster image proxy."""
from __future__ import annotations

import socket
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
    assert out_req.extensions.get('sni_hostname') == b'cdn.example.com'
    assert 'cookie' not in out_req.headers
    assert 'authorization' not in out_req.headers
    assert 'image/png' in out_req.headers['accept']


def test_external_image_follows_valid_public_redirect_and_revalidates_hop(authed_client, monkeypatch):
    _patch_dns(monkeypatch, {
        'short.example.com': ['93.184.216.34'],
        'assets.example.com': ['1.1.1.1'],
    })
    hops: list[tuple[str, str, bytes | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hops.append((str(request.url), request.headers['host'], request.extensions.get('sni_hostname')))
        if request.headers['host'] == 'short.example.com':
            return httpx.Response(301, headers={'Location': 'https://assets.example.com:8443/final.webp'})
        return httpx.Response(200, content=_WEBP_BYTES, headers={'Content-Type': 'image/webp'})

    _patch_transport(monkeypatch, handler)
    res = authed_client.post(_ENDPOINT, json={'url': 'https://short.example.com/go'})
    assert res.status_code == 200
    assert res.headers['content-type'] == 'image/webp'
    assert res.content == _WEBP_BYTES
    assert hops == [
        ('https://93.184.216.34/go', 'short.example.com', b'short.example.com'),
        ('https://1.1.1.1:8443/final.webp', 'assets.example.com:8443', b'assets.example.com'),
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
    assert captured[0].extensions.get('sni_hostname') == b'v6.example.com'
