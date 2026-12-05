"""Where a device can be reached: its own addresses, and the order to try
another device's addresses in (same network first, then Tailscale, then the
rest)."""
from __future__ import annotations

import ipaddress
import socket
from typing import Any
from urllib.parse import urlparse

DEFAULT_PORT = 48215


def _ip(host: str):
    try:
        return ipaddress.ip_address(host.strip('[]'))
    except ValueError:
        return None


def rank(address: str) -> int:
    host = host_of(address)
    ip = _ip(host)
    if ip is not None:
        if ip.is_loopback:
            return 3
        if ip in ipaddress.ip_network('100.64.0.0/10'):
            return 1
        if ip.is_private:
            return 0
        return 2
    if host.endswith('.ts.net'):
        return 1
    if host.endswith('.local') or '.' not in host:
        return 0
    return 2


def host_of(address: str) -> str:
    address = str(address or '').strip()
    if '://' in address:
        return (urlparse(address).hostname or '').lower()
    if address.startswith('['):
        return address[1:address.find(']')].lower()
    return address.rsplit(':', 1)[0].lower() if address.count(':') == 1 else address.lower()


def clean(address: Any, port: int = DEFAULT_PORT) -> str:
    """A typed address as host:port (or an http(s) URL kept as typed, for a
    device behind a reverse proxy). '' when it can't be one."""
    text = str(address or '').strip().rstrip('/')
    if not text or len(text) > 300 or any(ch.isspace() for ch in text):
        return ''
    if text.startswith(('http://', 'https://')):
        parsed = urlparse(text)
        return text if parsed.hostname else ''
    if text.startswith(('ws://', 'wss://')):
        return clean('http' + text[2:], port)
    if text.startswith('['):
        return text if ']:' in text else f'{text}:{port}'
    if text.count(':') == 1:
        host, _, given = text.partition(':')
        return f'{host}:{given}' if host and given.isdigit() else ''
    if text.count(':') > 1:  # a bare IPv6 address
        return f'[{text}]:{port}'
    return f'{text}:{port}'


def via(address: str) -> str:
    """Where to dial ``address`` from here. A tailnet address on a server whose
    Tailscale is the built-in one (Docker, Fly) can't be dialled straight:
    it goes through the local listener that leads into the tailnet. An
    http(s) URL keeps its scheme and path; only where it connects changes."""
    address = clean(address)
    if not address or rank(address) != 1:
        return address
    if address.startswith(('http://', 'https://')):
        parsed = urlparse(address)
        port = parsed.port or (443 if parsed.scheme == 'https' else 80)
        local = _local(parsed.hostname or '', port)
        if not local:
            return address
        return parsed._replace(netloc=local).geturl()
    host, _, port = address.rpartition(':')
    return _local(host.strip('[]'), int(port)) or address


def _local(host: str, port: int) -> str:
    try:
        from cognitrix.tailscale import outbound

        local_host, local_port = outbound.reach(host, int(port))
    except Exception:  # noqa: BLE001 - no Tailscale here: dial as is
        return ''
    return f'{local_host}:{local_port}'


def dial_options(address: str) -> dict[str, Any]:
    """Extra connection options when ``via`` changed where an https URL
    connects: the certificate is still checked for, and the request still
    addressed to, the name that was typed."""
    address = clean(address)
    if not address.startswith('https://') or via(address) == address:
        return {}
    parsed = urlparse(address)
    host = parsed.hostname or ''
    return {'server_hostname': host, 'headers': {'Host': parsed.netloc}}


def url(address: str, path: str) -> str:
    """A WebSocket URL to dial (through the tailnet helper where needed)."""
    address = via(address)
    if address.startswith('https://'):
        return 'wss://' + address[len('https://'):] + path
    if address.startswith('http://'):
        return 'ws://' + address[len('http://'):] + path
    return f'ws://{address}{path}'


def http_url(address: str, path: str) -> str:
    address = via(address)
    if address.startswith(('http://', 'https://')):
        return address + path
    return f'http://{address}{path}'


def ordered(addresses: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for a in sorted((clean(x) for x in addresses if x), key=rank):
        if a and a not in seen:
            seen.add(a)
            out.append(a)
    return out


def own_addresses(port: int, public: str = '') -> list[str]:
    """This device's addresses for others: its network address, its Tailscale
    name and address, and the public address typed in Settings."""
    out: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(('192.0.2.1', 9))  # no packet is sent; this picks the outward interface
            ip = s.getsockname()[0]
            if ip and not ip.startswith('127.'):
                out.append(f'{ip}:{port}')
    except OSError:
        pass
    try:
        from cognitrix.computer.paired.tailnet import machines

        for machine in machines():
            if machine.get('me'):
                if machine.get('dns'):
                    out.append(f"{machine['dns']}:{port}")
                out.extend(f'{ip}:{port}' for ip in machine.get('ips') or [] if ':' not in ip)
    except Exception:  # noqa: BLE001 - Tailscale not installed or not running
        pass
    if public:
        cleaned = clean(public, port)
        if cleaned:
            out.append(cleaned)
    return ordered(out)
