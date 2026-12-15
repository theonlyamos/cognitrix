"""MCP servers: add, change, test and remove the servers agents can use.

Who can do what:
- Anyone signed in can add http/sse servers for themselves. On a shared
  server those must use https and a public address, so an agent can't be
  pointed at the server's own network.
- Only an admin can add stdio servers (they run a command on this machine),
  shared servers (everyone can use them), or servers on a private address.
  In the desktop app and single-user installs the person is the admin.
- Servers from the CLI's mcp.json show up as shared and read-only here.

Header and environment values can hold tokens, so responses only list their
names. When saving, a value of "***" keeps the stored value for that name.

Browser sessions only: an API key must not be able to add servers.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import socket
from typing import Any, Literal
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from cognitrix.agents.access import is_admin, owner_key
from cognitrix.common.security import AuthContext, jwt_only
from cognitrix.mcp import apps, registry
from cognitrix.mcp.server_manager import MCPServerConfig
from cognitrix.models.mcp_server import MCPServer

logger = logging.getLogger(__name__)

mcp_api = APIRouter(prefix='/mcp/servers')

KEEP = '***'
_NAME = re.compile(r'^[A-Za-z0-9_-]{1,40}$')
Transport = Literal['http', 'sse', 'stdio']
# 'auto' is only an input: the server is asked which of http / sse it speaks.
TransportChoice = Literal['auto', 'http', 'sse', 'stdio']


class ServerBody(BaseModel):
    name: str
    transport: TransportChoice = 'http'
    description: str = ''
    url: str | None = None
    headers: dict[str, str] = {}
    command: str | None = None
    args: list[str] = []
    env: dict[str, str] = {}
    timeout: int = 30
    cwd: str | None = None
    tool_timeout: int | None = None
    restart: bool = True
    enabled: bool = True
    shared: bool = False


class ServerUpdate(BaseModel):
    name: str | None = None
    transport: TransportChoice | None = None
    description: str | None = None
    url: str | None = None
    headers: dict[str, str] | None = None
    command: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None
    timeout: int | None = None
    cwd: str | None = None
    tool_timeout: int | None = None
    restart: bool | None = None
    enabled: bool | None = None


class CheckBody(ServerBody):
    """A server to try before it is saved. ``id`` is set when editing one."""
    name: str = ''
    id: str | None = None


def _desktop() -> bool:
    return os.environ.get('COGNITRIX_DESKTOP') == '1'


async def _can_edit(config: MCPServerConfig, ctx: AuthContext, admin: bool) -> bool:
    if not config.id:
        return False  # mcp.json servers are managed from the CLI
    if config.owner_id:
        return config.owner_id == owner_key(ctx.user)
    return admin


def _project(config: MCPServerConfig, *, can_edit: bool, connected: bool) -> dict[str, Any]:
    return {
        'id': config.id,
        'ref': config.key,
        'name': config.name,
        'description': config.description,
        'transport': config.transport.value,
        # Addresses and commands can carry tokens; only editors see them.
        'url': config.url if can_edit else None,
        'command': config.command if can_edit else None,
        'args': list(config.args or []) if can_edit else [],
        'header_names': sorted((config.headers or {}).keys()) if can_edit else [],
        'env_names': sorted((config.env or {}).keys()) if can_edit else [],
        'timeout': config.timeout,
        'cwd': (config.working_directory or '') if can_edit else '',
        'tool_timeout': config.tool_timeout,
        'restart': config.restart,
        'enabled': config.enabled,
        'access': config.access,
        'shared': not config.owner_id,
        'source': 'database' if config.id else 'config_file',
        'can_edit': can_edit,
        'connected': connected,
        'catalog_id': config.catalog_id,
        'auth_type': config.auth_type or ('header' if config.headers else 'none'),
        'status': config.status or '',
        'account': config.account or '',
    }


async def _resolve_host(host: str, port: int) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    return [ipaddress.ip_address(info[4][0].split('%')[0]) for info in infos]


async def _check_url(url: str | None, *, allow_private: bool) -> str:
    url = (url or '').strip()
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise HTTPException(status_code=400, detail="Enter the server's full address, starting with https://")
    if allow_private:
        return url
    if parsed.scheme != 'https':
        raise HTTPException(status_code=400, detail="Use an https:// address")
    try:
        addresses = await _resolve_host(parsed.hostname, parsed.port or 443)
    except (OSError, UnicodeError):
        raise HTTPException(status_code=400, detail=f"Couldn't find {parsed.hostname}")
    for address in addresses:
        if not address.is_global:
            raise HTTPException(
                status_code=400,
                detail="That address is on a private network. Only an admin can add servers on private addresses.",
            )
    return url


def _sealed(values: dict[str, str]) -> str:
    """Header and env values are encrypted at rest."""
    from cognitrix.common.secret_box import seal

    return seal(json.dumps(values)) if values else ''


def _merge_secrets(new: dict[str, str], old: dict[str, str] | None) -> dict[str, str]:
    old = old or {}
    merged: dict[str, str] = {}
    for key, value in new.items():
        key = str(key).strip()
        if not key:
            continue
        if value == KEEP:
            if key in old:
                merged[key] = old[key]
            continue
        merged[key] = str(value)
    return merged


def _connect_seconds(value: Any) -> int:
    try:
        return max(5, min(int(value or 30), 300))
    except (TypeError, ValueError):
        return 30


def _tool_seconds(value: Any) -> int | None:
    """A per-server tool time limit: 10 seconds to a day, or None for the app-wide one."""
    try:
        seconds = int(value or 0)
    except (TypeError, ValueError):
        return None
    return max(10, min(seconds, 86400)) if seconds > 0 else None


def _folder(value: str | None) -> str | None:
    """The folder a command runs in, checked to exist on this machine."""
    text = (value or '').strip()
    if not text:
        return None
    path = os.path.abspath(os.path.expanduser(text))
    if not os.path.isdir(path):
        raise HTTPException(status_code=400, detail=f"Couldn't find the folder {text} on this machine")
    return path


def _origin(url: str | None) -> tuple[str, str, int]:
    parsed = urlparse((url or '').strip())
    scheme = (parsed.scheme or '').lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    return scheme, (parsed.hostname or '').lower(), port or (443 if scheme == 'https' else 80)


def _kept(values: dict[str, str] | None) -> bool:
    return any(value == KEEP for value in (values or {}).values())


def _same_folder(a: str | None, b: str | None) -> bool:
    def norm(value: str | None) -> str:
        return os.path.normcase(os.path.abspath(os.path.expanduser(value))) if value else ''

    return norm(a) == norm(b)


def _refuse_moved_secrets(
    existing: MCPServerConfig, *, stdio: bool, url: str | None, command: str | None,
    args: list[str] | None, headers: dict[str, str] | None, env: dict[str, str] | None,
    cwd: str | None = None,
) -> None:
    """Saved header and variable values stay with what they were saved for.

    Keeping a stored value ("***", or leaving it out of an update) while
    pointing the server somewhere else would hand that value to the new
    address or command, on the next connection or on a test before saving.
    ``None`` for headers / env / args means "as saved". ``cwd`` is the folder
    the command will run in: ``python server.py`` in another folder is
    another script.
    """
    was_stdio = existing.transport.value == 'stdio'
    if stdio:
        kept = bool(existing.env) if env is None else _kept(env)
        same = (
            was_stdio
            and (existing.command or '').strip() == (command or '').strip()
            and (args is None or [str(a) for a in args] == [str(a) for a in existing.args or []])
        )
        if kept and not same:
            raise HTTPException(
                status_code=400,
                detail="The command or its arguments changed, so the saved variable values can't be reused. Enter them again.",
            )
        if kept and not _same_folder(existing.working_directory, cwd):
            raise HTTPException(
                status_code=400,
                detail="The working folder changed, so the saved variable values can't be reused. Enter them again.",
            )
        return
    if (existing.auth_type or '') == 'oauth' and (was_stdio or _origin(existing.url) != _origin(url)):
        raise HTTPException(
            status_code=400,
            detail="This server is signed in. To use another address, remove it and add the new one.",
        )
    kept = bool(existing.headers) if headers is None else _kept(headers)
    if kept and (was_stdio or _origin(existing.url) != _origin(url)):
        raise HTTPException(
            status_code=400,
            detail="The address changed, so the saved header values can't be reused. Enter them again.",
        )


async def _handshake_transport(config: MCPServerConfig) -> str | None:
    """Which of http / sse completes an MCP handshake with this server's headers."""
    import dataclasses

    from cognitrix.mcp.client import DynamicMCPClient
    from cognitrix.mcp.server_manager import MCPTransportType

    for kind in ('http', 'sse'):
        client = DynamicMCPClient()
        trial = dataclasses.replace(config, transport=MCPTransportType(kind), timeout=min(int(config.timeout or 30), 15))
        try:
            if await client.connect_to_server(trial):
                return kind
        finally:
            await client.disconnect_all()
    return None


async def _pick_transport(
    transport: str, url: str | None, *, allow_private: bool,
    headers: dict[str, str] | None = None, owner: str | None = None,
) -> str:
    """Turn 'auto' into what the server speaks: http unless only the older SSE answers.

    A server that wants a header (an API key) answers a request without it
    with 401 whatever it speaks, so with headers the answer comes from a
    real handshake that sends them.
    """
    if transport != 'auto':
        return transport
    from cognitrix.mcp import oauth
    from cognitrix.mcp.server_manager import MCPTransportType

    address = (url or '').strip()
    # Without the headers: a server that wants them answers 401 either way,
    # and the handshake below then tells the two apart.
    response = await oauth.probe(address, allow_private=allow_private)
    if response is not None and response.status_code in (404, 405):
        return 'sse'
    if response is not None and response.status_code < 400:
        return 'http'
    if headers:
        config = MCPServerConfig(
            name='server', transport=MCPTransportType.HTTP, url=address, headers=dict(headers), owner_id=owner)
        try:
            found = await _handshake_transport(await registry._with_saved_secrets(config))
        except ValueError:
            found = None
        if found:
            return found
    if response is None and urlparse(address).path.rstrip('/').endswith('/sse'):
        return 'sse'
    return 'http'


async def _validate(
    *, name: str, transport: str, url: str | None, command: str | None,
    owner: str | None, admin: bool, exclude_key: str | None = None,
) -> tuple[str, str | None]:
    name = name.strip()
    if not _NAME.match(name):
        raise HTTPException(
            status_code=400,
            detail="Use 1 to 40 letters, numbers, dashes or underscores for the name",
        )
    for other in await registry.visible_servers(owner):
        if other.name == name and other.key != exclude_key:
            raise HTTPException(status_code=409, detail=f"You already have a server called {name}")
    if transport == 'stdio':
        if not admin:
            raise HTTPException(
                status_code=403,
                detail="Only an admin can add servers that run a command on this machine",
            )
        if not (command or '').strip():
            raise HTTPException(status_code=400, detail="A command is required for a stdio server")
        return name, None
    return name, await _check_url(url, allow_private=admin or _desktop())


async def _find(ref: str, ctx: AuthContext) -> MCPServerConfig:
    config = await registry.resolve(ref, owner_key(ctx.user))
    if config is None:
        raise HTTPException(status_code=404, detail="MCP server not found")
    return config


async def _disconnect(key: str) -> None:
    from cognitrix.mcp.client import get_dynamic_client

    client = await get_dynamic_client()
    # Changing or testing a server by hand lets one that stopped start again.
    client.stopped.discard(key)
    # Also when nothing is connected: a connection may be starting right now
    # with the settings from before (it is stopped), or about to start with
    # them (it is refused, see DynamicMCPClient.settings_changed).
    client.settings_changed(key)
    await client.disconnect_from_server(key)


_editing: dict[tuple[int, str], asyncio.Lock] = {}


def _edit_lock(key: str) -> asyncio.Lock:
    """One change at a time per server, so two saves can't each write half."""
    return _editing.setdefault((id(asyncio.get_running_loop()), key), asyncio.Lock())


@mcp_api.get('')
async def list_servers(ctx: AuthContext = Depends(jwt_only)):
    from cognitrix.mcp.client import get_dynamic_client

    admin = await is_admin(ctx.user)
    client = await get_dynamic_client()
    servers = await registry.visible_servers(owner_key(ctx.user))
    return {
        'servers': [
            _project(c, can_edit=await _can_edit(c, ctx, admin), connected=client.is_connected(c.key))
            for c in servers
        ],
        'can_add_local': admin,
        'can_add_shared': admin,
    }


@mcp_api.post('')
async def add_server(body: ServerBody, ctx: AuthContext = Depends(jwt_only)):
    admin = await is_admin(ctx.user)
    if body.shared and not admin:
        raise HTTPException(status_code=403, detail="Only an admin can add a server for everyone")
    owner = None if body.shared else owner_key(ctx.user)
    name, url = await _validate(
        name=body.name, transport=body.transport, url=body.url,
        command=body.command, owner=owner, admin=admin,
    )
    stdio = body.transport == 'stdio'
    transport = await _pick_transport(
        body.transport, url, allow_private=admin or _desktop(),
        headers=None if stdio else _merge_secrets(body.headers, None), owner=owner,
    )
    row = MCPServer(
        name=name,
        owner_id=owner,
        transport=transport,
        description=body.description.strip(),
        url=url,
        command=body.command.strip() if stdio and body.command else None,
        args=[str(a) for a in body.args] if stdio else [],
        env=_sealed(_merge_secrets(body.env, None)) if stdio else '',
        headers='' if stdio else _sealed(_merge_secrets(body.headers, None)),
        timeout=_connect_seconds(body.timeout),
        cwd=_folder(body.cwd) if stdio else None,
        tool_timeout=_tool_seconds(body.tool_timeout),
        restart=bool(body.restart),
        enabled=body.enabled,
    )
    await row.save()
    config = registry.config_from_row(row)
    return _project(config, can_edit=True, connected=False)


class AccessBody(BaseModel):
    access: str = 'auto'


@mcp_api.get('/access')
async def connection_access(ctx: AuthContext = Depends(jwt_only)):
    """Allow / Ask / Off for each whole connection this person can see."""
    return {'access': {c.id: c.access for c in await registry.visible_servers(owner_key(ctx.user)) if c.id}}


@mcp_api.put('/{server_id}/access')
async def set_connection_access(server_id: str, body: AccessBody, ctx: AuthContext = Depends(jwt_only)):
    """What every agent may do with this connection. The connection itself is left as it is."""
    from cognitrix.safety.permissions import CONNECTION_LEVELS

    config = await _find(server_id, ctx)
    if not await _can_edit(config, ctx, await is_admin(ctx.user)):
        raise HTTPException(status_code=403, detail="You can't change this connection")
    access = body.access.strip().lower()
    if access not in CONNECTION_LEVELS:
        raise HTTPException(status_code=400, detail="Use 'auto', 'allow', 'ask' or 'off'")
    await MCPServer.update_many({'id': config.id}, {'access': '' if access == 'auto' else access})
    return {'id': config.id, 'access': access}


@mcp_api.patch('/{server_id}')
async def update_server(server_id: str, body: ServerUpdate, ctx: AuthContext = Depends(jwt_only)):
    admin = await is_admin(ctx.user)
    config = await _find(server_id, ctx)
    if not await _can_edit(config, ctx, admin):
        raise HTTPException(status_code=403, detail="You can't change this server")
    # Two saves of one server take turns. Each reads the saved server inside
    # its turn, so the address and the header values that belong to it are
    # checked and written together, never one save's address with another's
    # headers.
    async with _edit_lock(config.key):
        config = await _find(str(config.id), ctx)
        changes = await _changes(config, body, admin)
        if changes:
            await MCPServer.update_one({'id': config.id}, changes)
        await _disconnect(config.key)
        row = await MCPServer.get(config.id)
    if changes.get('enabled') is False:
        await _clear_reconnect_alerts(row)
    return _project(registry.config_from_row(row), can_edit=True, connected=False)


async def _clear_reconnect_alerts(row: Any) -> None:
    """A turned-off app needs no reconnecting: mark its unread Reconnect alerts read."""
    if row is None or not getattr(row, 'owner_id', None):
        return
    from urllib.parse import quote

    from cognitrix.mcp.oauth import APPS_PAGE
    from cognitrix.tasks.automation import AgentNotification, unread_notifications, utcnow_str

    link = f'{APPS_PAGE}?server={quote(str(row.id), safe="")}'
    try:
        now = utcnow_str()
        for note in await unread_notifications(str(row.owner_id)):
            if note.link == link and (note.title or '').startswith('Reconnect '):
                await AgentNotification.update_one({'id': note.id}, {'read_at': now})
    except Exception:
        logger.exception('Could not clear the reconnect alerts for %s', row.id)


async def _changes(config: MCPServerConfig, body: ServerUpdate, admin: bool) -> dict[str, Any]:
    """What an update writes: only what it sent, checked against the saved server.

    A field the update leaves out is not written back, so turning a server
    off can't undo an address someone saved a moment earlier.
    """
    was_stdio = config.transport.value == 'stdio'
    transport = body.transport or config.transport.value
    stdio = transport == 'stdio'
    if stdio and not admin:
        raise HTTPException(status_code=403, detail="Only an admin can change servers that run a command on this machine")
    moved = stdio != was_stdio
    changes: dict[str, Any] = {}

    if body.name is not None and body.name.strip() != config.name:
        name = body.name.strip()
        if not _NAME.match(name):
            raise HTTPException(
                status_code=400, detail="Use 1 to 40 letters, numbers, dashes or underscores for the name")
        for other in await registry.visible_servers(config.owner_id):
            if other.name == name and other.key != config.key:
                raise HTTPException(status_code=409, detail=f"You already have a server called {name}")
        changes['name'] = name

    url = config.url
    command = body.command if body.command is not None else config.command
    if stdio:
        if not (command or '').strip():
            raise HTTPException(status_code=400, detail="A command is required for a stdio server")
    elif body.url is not None or moved:
        url = await _check_url(body.url if body.url is not None else config.url, allow_private=admin or _desktop())
        if url != config.url:
            changes['url'] = url
    cwd = config.working_directory
    if stdio and body.cwd is not None:
        cwd = _folder(body.cwd)
        changes['cwd'] = cwd
    _refuse_moved_secrets(
        config, stdio=stdio, url=url, command=command,
        args=body.args, headers=body.headers, env=body.env, cwd=cwd,
    )
    if body.transport is not None:
        picked = await _pick_transport(
            transport, url, allow_private=admin or _desktop(),
            headers=None if stdio else _merge_secrets(body.headers, config.headers) if body.headers is not None else config.headers,
            owner=config.owner_id,
        )
        if picked != config.transport.value:
            changes['transport'] = picked

    if body.description is not None:
        changes['description'] = body.description.strip()
    if body.timeout is not None:
        changes['timeout'] = _connect_seconds(body.timeout)
    if 'tool_timeout' in body.model_fields_set:
        changes['tool_timeout'] = _tool_seconds(body.tool_timeout)
    if body.restart is not None:
        changes['restart'] = bool(body.restart)
    if body.enabled is not None:
        changes['enabled'] = body.enabled
    if stdio:
        if body.command is not None:
            changes['command'] = body.command.strip()
        if body.args is not None:
            changes['args'] = [str(a) for a in body.args]
        if body.env is not None:
            changes['env'] = _sealed(_merge_secrets(body.env, config.env))
        if moved:
            changes.update(headers='', url=None)
    else:
        if body.headers is not None:
            changes['headers'] = _sealed(_merge_secrets(body.headers, config.headers))
        if moved:
            changes.update(command=None, args=[], env='', cwd=None)
    return changes


@mcp_api.delete('/{server_id}')
async def delete_server(server_id: str, ctx: AuthContext = Depends(jwt_only)):
    admin = await is_admin(ctx.user)
    config = await _find(server_id, ctx)
    if not await _can_edit(config, ctx, admin):
        raise HTTPException(status_code=403, detail="You can't remove this server")
    if (config.auth_type or '') == 'oauth':
        # Signed in: revoke the sign-in where the app supports it, while the
        # tokens are still here to revoke.
        from cognitrix.mcp import oauth

        try:
            row = await MCPServer.get(config.id)
            if row is not None:
                await oauth.sign_out(row)
        except Exception:
            logger.exception("Could not sign out of '%s' before removing it", config.name)
    # delete_many: odbms' sqlite delete_one emits DELETE ... LIMIT, which
    # SQLite rejects. An id filter still deletes one row.
    await MCPServer.delete_many({'id': config.id})
    # After the row is gone, so nothing can read it and start the server again.
    await _disconnect(config.key)
    return {'deleted': True}


@mcp_api.post('/check')
async def check_server(body: CheckBody, ctx: AuthContext = Depends(jwt_only)):
    """Try a server that isn't saved yet (or an edit that isn't saved yet).

    Connects with a throwaway client, lists the tools and disconnects.
    ``needs_sign_in`` is true when a web server answers with a sign-in
    request: adding it opens the browser to sign in.
    """
    import time

    from cognitrix.mcp import oauth
    from cognitrix.mcp.client import DynamicMCPClient
    from cognitrix.mcp.server_manager import MCPTransportType

    admin = await is_admin(ctx.user)
    me = owner_key(ctx.user)
    allow_private = admin or _desktop()
    existing = await _find(body.id, ctx) if body.id else None
    if existing is not None and not await _can_edit(existing, ctx, admin):
        raise HTTPException(status_code=403, detail="You can't change this server")
    if body.shared and not admin:
        raise HTTPException(status_code=403, detail="Only an admin can add a server for everyone")
    # Saved sign-ins named in the headers are read as the server's owner will
    # read them once it is saved: nobody's, for a server shared with everyone.
    owner = existing.owner_id if existing is not None else (None if body.shared else me)
    stdio = body.transport == 'stdio'
    if stdio:
        if not admin:
            raise HTTPException(
                status_code=403, detail="Only an admin can add servers that run a command on this machine")
        if not (body.command or '').strip():
            raise HTTPException(status_code=400, detail="A command is required for a stdio server")
        url = None
    else:
        url = await _check_url(body.url, allow_private=allow_private)
    if existing is not None:
        # A test connects for real: a kept secret must not go somewhere new.
        _refuse_moved_secrets(
            existing, stdio=stdio, url=url, command=body.command, args=body.args,
            headers=body.headers, env=body.env, cwd=_folder(body.cwd) if stdio else None,
        )
    result: dict[str, Any] = {'connected': False, 'tools': [], 'error': None, 'needs_sign_in': False, 'ms': None}
    headers = {} if stdio else _merge_secrets(body.headers, existing.headers if existing else None)
    # Headers may be the sign-in (an API key, a token): try them before
    # reading an unauthenticated 401 as "sign in with the browser".
    if not stdio and not headers and await oauth.needs_sign_in(
            url, allow_private=allow_private, transport=body.transport):
        result['needs_sign_in'] = True
        return result
    transport = await _pick_transport(
        body.transport, url, allow_private=allow_private, headers=headers or None, owner=owner)
    config = MCPServerConfig(
        name=body.name.strip() or 'server',
        transport=MCPTransportType(transport),
        url=url,
        command=(body.command or '').strip() or None,
        args=[str(a) for a in body.args] if stdio else [],
        env=(_merge_secrets(body.env, existing.env if existing else None) or None) if stdio else None,
        working_directory=_folder(body.cwd) if stdio else None,
        headers=None if stdio else (headers or None),
        timeout=_connect_seconds(body.timeout),
        owner_id=owner,
    )
    try:
        config = await registry._with_saved_secrets(config)
    except ValueError:
        result['error'] = "A saved sign-in named in the headers can't be used with this address."
        return result
    client = DynamicMCPClient()
    started = time.monotonic()
    try:
        if not await client.connect_to_server(config):
            token = any(k.lower() == 'authorization' for k in headers)
            if not stdio and headers and not token:
                # Asked with the headers and on the kind of connection that
                # was tried: an SSE server only asks on its event stream.
                if await oauth.needs_sign_in(
                        url, allow_private=allow_private, transport=body.transport, headers=config.headers):
                    result['needs_sign_in'] = True
                    return result
            result['error'] = (
                "Couldn't start the command. Check the command, its arguments and the folder." if stdio
                else "Couldn't connect. Check the address and headers."
            )
            return result
        tools = await client.list_tools(config.key)
        if tools is None:
            # It answered the handshake but not the request for its tools:
            # that is a failure, not a server with no tools.
            result['error'] = "It connected, but listing its tools failed. Check the server's own log."
            return result
        result['ms'] = int((time.monotonic() - started) * 1000)
        result['connected'] = True
        result['transport'] = transport
        result['tools'] = [_tool_row(config, t) for t in tools]
        return result
    finally:
        await client.disconnect_all()


@mcp_api.post('/{server_ref}/test')
async def test_server(server_ref: str, ctx: AuthContext = Depends(jwt_only)):
    """Connect (or reconnect) and list the server's tools."""
    from cognitrix.mcp.client import get_dynamic_client

    admin = await is_admin(ctx.user)
    config = await _find(server_ref, ctx)
    if not config.enabled:
        return {'connected': False, 'tools': [], 'error': "This server is turned off"}
    if config.owner_id and config.transport.value != 'stdio':
        # Addresses can start resolving somewhere else after they were saved.
        await _check_url(config.url, allow_private=admin or _desktop())

    client = await get_dynamic_client()
    await _disconnect(config.key)
    problem = await registry.prepare(client, config)
    if problem:
        if config.auth_type != 'oauth':
            problem = "Couldn't connect. Check the address, headers or command."
        return {'connected': False, 'tools': [], 'error': problem}
    return await _listed(client, config)


async def _listed(client: Any, config: MCPServerConfig) -> dict[str, Any]:
    """A ready connection's tools, or an error when it wouldn't say what they are."""
    try:
        tools = await apps.list_tools(client, config, strict=True)
    except apps.ToolsUnavailable:
        # Not the same as a server with no tools: say that it failed.
        return {'connected': False, 'tools': [],
                'error': "It connected, but listing its tools failed. Try again, or check the server's own log."}
    return {'connected': True, 'tools': [_tool_row(config, t) for t in tools], 'error': None}


def _tool_row(config: MCPServerConfig, info: dict[str, Any]) -> dict[str, Any]:
    """One tool, with the name agents' permission settings use and its default."""
    from cognitrix.mcp.tools import wrapper_name
    from cognitrix.safety.destructive_ops import RiskLevel, mcp_tool_risk

    name = str(info.get('name') or '')
    notes = info.get('annotations') or {}
    asks = mcp_tool_risk(name, notes).risk_level != RiskLevel.LOW
    return {
        'name': name,
        'tool': wrapper_name(config.name, name),
        'title': str(notes.get('title') or ''),
        'description': info.get('description') or '',
        'read_only': bool(notes.get('readOnlyHint')),
        'asks_first': asks,
        'default': 'ask' if asks else 'allow',
    }


@mcp_api.get('/{server_ref}/tools')
async def server_tools(server_ref: str, ctx: AuthContext = Depends(jwt_only)):
    """A server's tools, for setting Allow / Ask / Off per agent. Connects if needed."""
    from cognitrix.mcp.client import get_dynamic_client

    config = await _find(server_ref, ctx)
    if not config.enabled:
        return {'connected': False, 'tools': [], 'error': "This server is turned off"}
    client = await get_dynamic_client()
    problem = await registry.prepare(client, config)
    if problem:
        return {'connected': False, 'tools': [], 'error': problem}
    return await _listed(client, config)
