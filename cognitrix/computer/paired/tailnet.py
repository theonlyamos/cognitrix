"""This machine's own Tailscale: the machines on its tailnet, from
``tailscale status --json`` (device sync uses them to find your devices).

Nothing here needs Tailscale turned on in Settings: that setting is about this
machine being a server.
"""
from __future__ import annotations

import time
from typing import Any

_CACHE_S = 20.0

_cached: tuple[float, list[dict[str, Any]]] | None = None


def _status() -> dict[str, Any] | None:
    from cognitrix.tailscale import cli

    return cli.status()


def machines(fresh: bool = False) -> list[dict[str, Any]]:
    """The machines on this PC's tailnet: [{name, dns, ips, online, me}].
    Empty when Tailscale isn't installed, running or signed in here."""
    global _cached
    now = time.time()
    if _cached is not None and not fresh and now - _cached[0] < _CACHE_S:
        return _cached[1]
    out: list[dict[str, Any]] = []
    status = _status()
    if isinstance(status, dict) and status.get('BackendState') == 'Running':
        peers = status.get('Peer')
        rows = [(status.get('Self'), True)] + [(p, False) for p in (peers.values() if isinstance(peers, dict) else [])]
        for row, me in rows:
            if not isinstance(row, dict):
                continue
            ips = [str(ip) for ip in (row.get('TailscaleIPs') or []) if isinstance(ip, str)]
            dns = str(row.get('DNSName') or '').rstrip('.').lower()
            if not ips:
                continue
            out.append({'name': str(row.get('HostName') or dns.split('.')[0] or ips[0]), 'dns': dns, 'ips': ips,
                        'online': bool(me or row.get('Online')), 'me': me})
    _cached = (now, out)
    return out
