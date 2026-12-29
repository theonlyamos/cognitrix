"""SSRF-hardened, POST-only raster image proxy for opt-in external images.

The SPA runs under a strict ``img-src 'self' data: blob:;`` Content Security
Policy so markdown or card images cannot silently exfiltrate data to external
hosts. When a signed-in user explicitly clicks "Load inline" / "Load image",
the frontend POSTs the external URL here and renders the returned raster bytes
via an in-memory ``blob:`` URL.

Security invariants:
- ``POST`` only (never ``GET``): an ``<img src="/api/v1/media/external-image">``
  tag can never trigger this route automatically under ``img-src 'self'``.
- Browser-session auth only (``Depends(jwt_only)``).
- Full URL & SSRF validation on the initial URL and on every manual redirect
  hop (up to 3 hops): rejects non-http(s), embedded credentials, control chars,
  IPv6 zone/scope IDs (``%`` in host), and any host resolving to loopback,
  private, link-local, reserved, unspecified, multicast, CGNAT (100.64.0.0/10),
  NAT64, or IPv4-mapped private addresses.
- DNS-rebinding & TLS-reuse defense: TCP connects directly to validated IPs
  with original ``Host`` header, ``sni_hostname`` as ``str`` (omitted for IP
  literals), ``Connection: close``, and ``max_keepalive_connections=0``.
- Clean outbound request (no cookies/auth/referer, ``Accept-Encoding: identity``,
  ``trust_env=False``, bounded DNS + total wall-clock timeout) with a hard
  5 MiB raw-wire streaming cap and early magic-byte sniffing allowing ONLY
  PNG, JPEG, GIF, WebP, and AVIF.
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from urllib.parse import urljoin, urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel

from cognitrix.common.security import jwt_only

MAX_EXTERNAL_IMAGE_BYTES = 5 * 1024 * 1024
MAX_EXTERNAL_IMAGE_URL_LEN = 2048
MAX_REDIRECTS = 3
EXTERNAL_IMAGE_TIMEOUT_SECONDS = 10.0
EXTERNAL_IMAGE_DNS_TIMEOUT_SECONDS = 5.0
EXTERNAL_IMAGE_TOTAL_TIMEOUT_SECONDS = 15.0

_IMAGE_ACCEPT = 'image/png, image/jpeg, image/gif, image/webp, image/avif;q=0.9'
_USER_AGENT = 'Cognitrix-External-Image-Proxy/1.0'
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_EARLY_SNIFF_MIN_BYTES = 16
_AVIF_SNIFF_MAX_BYTES = 64
_CGNAT = ipaddress.ip_network('100.64.0.0/10')
_NAT64_WELL_KNOWN = ipaddress.ip_network('64:ff9b::/96')
_NAT64_LOCAL = ipaddress.ip_network('64:ff9b:1::/48')

external_media_api = APIRouter(prefix='/media', dependencies=[Depends(jwt_only)])


class ExternalImageRequest(BaseModel):
    url: str


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if ``ip`` is non-public or wraps a non-public address."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None and _is_disallowed_ip(ip.ipv4_mapped):
            return True
        if ip.sixtofour is not None and _is_disallowed_ip(ip.sixtofour):
            return True
        if ip.teredo is not None and any(_is_disallowed_ip(addr) for addr in ip.teredo):
            return True
        if ip in _NAT64_WELL_KNOWN or ip in _NAT64_LOCAL:
            return True
    elif ip in _CGNAT:
        return True
    return (
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_unspecified
        or ip.is_multicast
        or not ip.is_global
    )


def _parse_and_validate_url(raw_url: str) -> tuple[str, str, int, str, str]:
    """Validate URL syntax/scheme/credentials and return (scheme, host_ascii, port, target_path, normalized_url)."""
    if not isinstance(raw_url, str):
        raise HTTPException(status_code=400, detail='Image URL must be a string')
    url = raw_url.strip()
    if not url or len(url) > MAX_EXTERNAL_IMAGE_URL_LEN:
        raise HTTPException(status_code=400, detail='Image URL is empty or exceeds maximum length')
    if any(ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in url):
        raise HTTPException(status_code=400, detail='Image URL contains disallowed control characters')
    if any(ch.isspace() for ch in url) or '\\' in url:
        raise HTTPException(status_code=400, detail='Image URL contains invalid characters')

    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ('http', 'https'):
        raise HTTPException(status_code=400, detail='Only http and https image URLs are allowed')
    if parsed.username is not None or parsed.password is not None or '@' in parsed.netloc:
        raise HTTPException(status_code=400, detail='Embedded credentials in image URLs are not allowed')

    host = parsed.hostname
    if not host or not host.strip('.'):
        raise HTTPException(status_code=400, detail='Image URL must include a valid hostname')
    if '%' in host or '%' in parsed.netloc:
        raise HTTPException(status_code=400, detail='Image URL hostname must not contain zone IDs or percent escapes')

    try:
        explicit_port = parsed.port
    except ValueError as exc:
        raise HTTPException(status_code=400, detail='Image URL contains an invalid port') from exc
    default_port = 443 if scheme == 'https' else 80
    port = explicit_port if explicit_port is not None else default_port
    if port < 1 or port > 65535:
        raise HTTPException(status_code=400, detail='Image URL port is out of range')

    if ':' in host:
        try:
            host_ascii = ipaddress.ip_address(host).compressed
        except ValueError as exc:
            raise HTTPException(status_code=400, detail='Image URL contains an invalid IPv6 host') from exc
    else:
        try:
            host_ascii = host.encode('idna').decode('ascii')
        except UnicodeError as exc:
            raise HTTPException(status_code=400, detail='Image URL hostname is not valid IDNA') from exc
        if not host_ascii or '%' in host_ascii or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in host_ascii):
            raise HTTPException(status_code=400, detail='Image URL hostname is invalid')

    target_path = parsed.path or '/'
    if parsed.query:
        target_path = f'{target_path}?{parsed.query}'

    return scheme, host_ascii, port, target_path, url


async def _resolve_and_validate_ips(
    host_ascii: str,
    port: int,
    *,
    timeout: float | None = None,
) -> list[str]:
    """Resolve ``host_ascii`` via bounded threadpool DNS and reject if ANY IP is non-public."""
    try:
        literal_ip = ipaddress.ip_address(host_ascii)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_disallowed_ip(literal_ip):
            raise HTTPException(status_code=400, detail='External image host resolves to a disallowed address')
        return [literal_ip.compressed]

    dns_timeout = EXTERNAL_IMAGE_DNS_TIMEOUT_SECONDS if timeout is None else min(EXTERNAL_IMAGE_DNS_TIMEOUT_SECONDS, timeout)
    if dns_timeout <= 0:
        raise HTTPException(status_code=504, detail='External image DNS lookup timed out')

    try:
        infos = await asyncio.wait_for(
            asyncio.to_thread(socket.getaddrinfo, host_ascii, port, 0, socket.SOCK_STREAM),
            timeout=dns_timeout,
        )
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail='External image DNS lookup timed out') from exc
    except OSError as exc:
        raise HTTPException(status_code=502, detail='Could not resolve external image host') from exc

    if not infos:
        raise HTTPException(status_code=502, detail='Could not resolve external image host')

    validated: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0]).split('%', 1)[0]
        try:
            ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            raise HTTPException(status_code=400, detail='External image host resolved to an invalid IP address') from None
        if _is_disallowed_ip(ip):
            raise HTTPException(status_code=400, detail='External image host resolves to a disallowed address')
        normalized = ip.compressed
        if normalized not in seen:
            seen.add(normalized)
            validated.append(normalized)

    if not validated:
        raise HTTPException(status_code=502, detail='Could not resolve external image host')
    return validated


def sniff_raster_image_mime(data: bytes) -> str | None:
    """Sniff magic bytes and allow ONLY PNG, JPEG, GIF, WebP, or AVIF."""
    if len(data) >= 8 and data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if len(data) >= 3 and data[:3] == b'\xff\xd8\xff':
        return 'image/jpeg'
    if len(data) >= 6 and data[:6] in (b'GIF87a', b'GIF89a'):
        return 'image/gif'
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    if len(data) >= 16 and data[4:8] == b'ftyp':
        box_size = int.from_bytes(data[:4], 'big')
        if box_size == 0:
            box_end = min(len(data), _AVIF_SNIFF_MAX_BYTES)
        elif box_size >= 16:
            box_end = min(len(data), box_size, _AVIF_SNIFF_MAX_BYTES)
        else:
            box_end = 0
        if box_end >= 12:
            major_brand = data[8:12]
            if major_brand in (b'avif', b'avis'):
                return 'image/avif'
            if major_brand in (b'mif1', b'msf1') and box_end >= 20:
                for offset in range(16, box_end - 3, 4):
                    if data[offset:offset + 4] in (b'avif', b'avis'):
                        return 'image/avif'
    return None


def _needs_more_bytes_for_avif_sniff(data: bytes) -> bool:
    """Return True if ``data`` (>=16 bytes) is an ftyp mif1/msf1 header awaiting compatible brands."""
    if len(data) < _EARLY_SNIFF_MIN_BYTES or data[4:8] != b'ftyp':
        return False
    if data[8:12] not in (b'mif1', b'msf1'):
        return False
    box_size = int.from_bytes(data[:4], 'big')
    if box_size == 0:
        needed = _AVIF_SNIFF_MAX_BYTES
    elif box_size >= 20:
        needed = min(box_size, _AVIF_SNIFF_MAX_BYTES)
    else:
        return False
    return len(data) < needed


def _new_http_client() -> httpx.AsyncClient:
    """Build a clean, non-redirecting AsyncClient with keep-alive disabled."""
    return httpx.AsyncClient(
        follow_redirects=False,
        trust_env=False,
        limits=httpx.Limits(max_keepalive_connections=0),
        timeout=httpx.Timeout(EXTERNAL_IMAGE_TIMEOUT_SECONDS),
    )


def _build_pinned_request(
    client: httpx.AsyncClient,
    *,
    scheme: str,
    host_ascii: str,
    port: int,
    target_path: str,
    target_ip: str,
    timeout_seconds: float | None = None,
) -> httpx.Request:
    """Build an outbound GET request pinned to ``target_ip`` with original Host & SNI."""
    default_port = 443 if scheme == 'https' else 80
    connect_host = f'[{target_ip}]' if ':' in target_ip else target_ip
    pinned_netloc = connect_host if port == default_port else f'{connect_host}:{port}'
    pinned_url = f'{scheme}://{pinned_netloc}{target_path}'

    header_host = f'[{host_ascii}]' if ':' in host_ascii else host_ascii
    host_header = header_host if port == default_port else f'{header_host}:{port}'
    headers = {
        'Host': host_header,
        'Accept': _IMAGE_ACCEPT,
        'Accept-Encoding': 'identity',
        'Connection': 'close',
        'User-Agent': _USER_AGENT,
    }
    extensions: dict[str, object] = {}
    if scheme == 'https' and not _is_ip_literal(host_ascii):
        extensions['sni_hostname'] = host_ascii
    if timeout_seconds is not None:
        extensions['timeout'] = httpx.Timeout(min(EXTERNAL_IMAGE_TIMEOUT_SECONDS, timeout_seconds)).as_dict()
    return client.build_request('GET', pinned_url, headers=headers, extensions=extensions or None)


async def _iter_raw_response_chunks(response: httpx.Response):
    """Yield raw wire chunks immediately without decompression or chunk-size buffering."""
    if response.is_stream_consumed and hasattr(response, '_content'):
        if response._content:
            yield response._content
        return
    async for chunk in response.aiter_raw():
        yield chunk


def _check_content_encoding(response: httpx.Response) -> None:
    """Reject compressed upstream responses to prevent decompression bombs."""
    raw_encoding = response.headers.get('content-encoding')
    if not raw_encoding:
        return
    encodings = [part.strip().lower() for part in raw_encoding.split(',') if part.strip()]
    if any(enc != 'identity' for enc in encodings):
        raise HTTPException(status_code=415, detail='Compressed external image responses are not supported')


async def _fetch_external_image_bytes(raw_url: str) -> tuple[bytes, str]:
    """Fetch and sniff external image bytes across up to ``MAX_REDIRECTS`` validated hops."""
    current_url = raw_url
    total_timeout = EXTERNAL_IMAGE_TOTAL_TIMEOUT_SECONDS
    deadline = time.monotonic() + total_timeout

    try:
        async with asyncio.timeout(total_timeout):
            async with _new_http_client() as client:
                for hop in range(MAX_REDIRECTS + 1):
                    client.cookies.clear()
                    scheme, host_ascii, port, target_path, normalized_url = _parse_and_validate_url(current_url)

                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise HTTPException(status_code=504, detail='External image request timed out')

                    validated_ips = await _resolve_and_validate_ips(host_ascii, port, timeout=remaining)

                    response: httpx.Response | None = None
                    last_connect_exc: httpx.HTTPError | None = None
                    for target_ip in validated_ips:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise HTTPException(status_code=504, detail='External image request timed out')

                        request = _build_pinned_request(
                            client,
                            scheme=scheme,
                            host_ascii=host_ascii,
                            port=port,
                            target_path=target_path,
                            target_ip=target_ip,
                            timeout_seconds=remaining,
                        )
                        try:
                            response = await client.send(request, stream=True)
                            break
                        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                            last_connect_exc = exc
                            continue
                        except httpx.TimeoutException as exc:
                            raise HTTPException(status_code=504, detail='External image request timed out') from exc
                        except httpx.HTTPError as exc:
                            raise HTTPException(status_code=502, detail='Failed to fetch external image') from exc

                    if response is None:
                        if isinstance(last_connect_exc, httpx.ConnectTimeout):
                            raise HTTPException(status_code=504, detail='External image request timed out') from last_connect_exc
                        raise HTTPException(status_code=502, detail='Failed to fetch external image') from last_connect_exc

                    try:
                        if response.status_code in _REDIRECT_STATUSES:
                            location = response.headers.get('location', '').strip()
                            if not location:
                                raise HTTPException(status_code=502, detail='External image redirect missing Location header')
                            if hop >= MAX_REDIRECTS:
                                raise HTTPException(status_code=502, detail='Too many redirects while fetching external image')
                            current_url = urljoin(normalized_url, location)
                            continue

                        if not (200 <= response.status_code < 300):
                            raise HTTPException(
                                status_code=502,
                                detail=f'Upstream image host returned HTTP {response.status_code}',
                            )

                        _check_content_encoding(response)

                        raw_length = response.headers.get('content-length')
                        if raw_length is not None and raw_length.strip():
                            try:
                                declared_length = int(raw_length.strip())
                            except ValueError:
                                declared_length = -1
                            if declared_length > MAX_EXTERNAL_IMAGE_BYTES:
                                raise HTTPException(status_code=413, detail='External image exceeds 5 MiB limit')

                        buf = bytearray()
                        sniffed_mime: str | None = None
                        try:
                            async for chunk in _iter_raw_response_chunks(response):
                                if not chunk:
                                    continue
                                if len(buf) + len(chunk) > MAX_EXTERNAL_IMAGE_BYTES:
                                    raise HTTPException(status_code=413, detail='External image exceeds 5 MiB limit')
                                buf.extend(chunk)
                                if sniffed_mime is None and len(buf) >= _EARLY_SNIFF_MIN_BYTES:
                                    head = bytes(buf[:_AVIF_SNIFF_MAX_BYTES])
                                    sniffed_mime = sniff_raster_image_mime(head)
                                    if sniffed_mime is None and not _needs_more_bytes_for_avif_sniff(head):
                                        raise HTTPException(
                                            status_code=415,
                                            detail='External resource is not a supported raster image',
                                        )
                        except httpx.TimeoutException as exc:
                            raise HTTPException(status_code=504, detail='External image download timed out') from exc
                        except httpx.HTTPError as exc:
                            raise HTTPException(status_code=502, detail='Failed while reading external image') from exc

                        data = bytes(buf)
                        if sniffed_mime is None:
                            sniffed_mime = sniff_raster_image_mime(data)
                        if sniffed_mime is None:
                            raise HTTPException(status_code=415, detail='External resource is not a supported raster image')
                        return data, sniffed_mime
                    finally:
                        await response.aclose()
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail='External image request timed out') from exc

    raise HTTPException(status_code=502, detail='Too many redirects while fetching external image')


@external_media_api.post('/external-image')
async def fetch_external_image(body: ExternalImageRequest) -> Response:
    """Fetch a user-approved external raster image safely for same-origin ``blob:`` rendering."""
    data, sniffed_mime = await _fetch_external_image_bytes(body.url)

    return Response(
        content=data,
        media_type=sniffed_mime,
        headers={
            'X-Content-Type-Options': 'nosniff',
            'Content-Security-Policy': "default-src 'none'; sandbox",
            'Cache-Control': 'private, no-store',
            'Referrer-Policy': 'no-referrer',
        },
    )
