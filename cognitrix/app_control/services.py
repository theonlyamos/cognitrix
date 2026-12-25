"""Shared domain service wrappers for Cognitrix app self-control tools.

Bridges real Cognitrix persistence and domain APIs (connected apps, Composio,
MCP servers, chat channels, saved credentials, personal/shared skills, skill
drafts, standing assistants, system info, health checks, audit log, Arena,
Tailscale, signed-in devices, and paired devices) without requiring FastAPI
``Request`` or ``AuthContext`` objects.

Never accepts or returns raw secrets, tokens, or private keys.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from types import SimpleNamespace
from typing import Any

from cognitrix.app_control.guard import check_no_secrets, redact_secrets

logger = logging.getLogger('cognitrix.log')

_SECRET_PLACEHOLDER_RE = re.compile(r'\{\{secret:[A-Za-z0-9_.-]+\}\}')
_SECRET_MAPPING_KEY_RE = re.compile(
    r'(?:^|[_-])(?:authorization|auth|token|secret|password|passwd|api[_-]?key|apikey|'
    r'private[_-]?key|credential|cookie|bearer|access[_-]?key|session[_-]?key|signing)(?:$|[_-])',
    re.I,
)
_MCP_KEEP = '***'
_MCP_NAME_RE = re.compile(r'^[A-Za-z0-9_-]{1,40}$')


class ServiceError(Exception):
    """Domain error raised by app-control service wrappers."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _desktop() -> bool:
    return os.environ.get('COGNITRIX_DESKTOP') == '1'


async def resolve_user(user_id: str | None) -> Any | None:
    """Resolve a persisted ``User`` row by id (or email fallback)."""
    key = str(user_id or '').strip()
    if not key:
        return None
    from cognitrix.models.user import User

    try:
        user = await User.get(key)
        if user is None and '@' in key:
            user = await User.find_one({'email': key})
        return user
    except Exception:
        return None


async def user_or_stub(user_id: str) -> Any:
    """Return the persisted ``User`` or a minimal identity stub for ``user_id``."""
    user = await resolve_user(user_id)
    if user is not None:
        return user
    return SimpleNamespace(id=str(user_id), email='', name='', role='member', disabled=False)


def _is_placeholder_or_keep(value: str) -> bool:
    stripped = value.strip()
    if not stripped or stripped == _MCP_KEEP:
        return True
    # Allow values whose secret portion is a {{secret:name}} reference (e.g. "Bearer {{secret:gh}}")
    if _SECRET_PLACEHOLDER_RE.search(stripped):
        remainder = _SECRET_PLACEHOLDER_RE.sub('', stripped).strip()
        # Only benign prefix schemes like "Bearer", "Token", "Basic" or empty allowed around placeholder.
        return remainder.lower() in ('', 'bearer', 'token', 'basic', 'apikey', 'api-key')
    return False


def reject_raw_secret_mapping(mapping: dict[str, Any] | None, field_name: str) -> None:
    """Reject raw secrets in MCP ``headers`` or ``env`` mappings.

    Values may use ``{{secret:name}}`` placeholders or ``***`` to keep an
    existing stored secret, but never raw secret values. Never echoes values.
    """
    if not mapping:
        return
    if not isinstance(mapping, dict):
        raise ServiceError('invalid_params', f'{field_name} must be an object mapping names to strings.', 400)
    for raw_key, raw_val in mapping.items():
        key = str(raw_key or '').strip()
        val = '' if raw_val is None else str(raw_val)
        secret_err = check_no_secrets(val)
        if secret_err is not None:
            raise ServiceError(
                'secret_rejected',
                f'Raw secrets are not allowed in {field_name}. Use {{{{secret:name}}}} placeholders '
                'or the direct-to-server card instead.',
                400,
            )
        if _SECRET_MAPPING_KEY_RE.search(key) and not _is_placeholder_or_keep(val):
            raise ServiceError(
                'secret_rejected',
                f'Secret-bearing {field_name} entry "{key}" cannot carry a raw value. '
                'Use a {{secret:name}} reference or summon the direct-to-server card.',
                400,
            )


def _translate_http_error(exc: Exception) -> ServiceError:
    from fastapi import HTTPException

    if isinstance(exc, ServiceError):
        return exc
    if isinstance(exc, HTTPException):
        detail = exc.detail
        if isinstance(detail, dict):
            msg = str(detail.get('message') or detail.get('detail') or detail)
            code = str(detail.get('code') or f'http_{exc.status_code}')
        else:
            msg = str(detail or f'Request failed ({exc.status_code})')
            code = {
                400: 'invalid_request',
                403: 'forbidden',
                404: 'not_found',
                409: 'conflict',
                422: 'invalid_request',
                502: 'upstream_error',
                503: 'unavailable',
            }.get(exc.status_code, f'http_{exc.status_code}')
        return ServiceError(code, msg, status=exc.status_code)
    return ServiceError('service_error', str(exc) or type(exc).__name__, status=400)


# ============================================================================
# Connections: Connected Apps, Composio, MCP Servers, Channels, Credentials
# ============================================================================


async def _own_mcp_rows(user_key: str) -> list[Any]:
    from cognitrix.models.mcp_server import MCPServer

    return list(await MCPServer.find({'owner_id': user_key}) or [])


def _app_connection_view(row: Any | None) -> dict[str, Any] | None:
    if row is None:
        return None
    from cognitrix.mcp import catalog, native

    status = row.status or ''
    if not status and (row.auth_type or '') == 'header' and row.headers:
        status = 'connected'
    app = catalog.get(row.catalog_id)
    chosen = catalog.chosen_options(app, row)
    signed_in = status == 'connected' and (row.auth_type or '') == 'oauth'
    return {
        'options': [o.id for o in chosen],
        'pending_options': [o.id for o in chosen if not signed_in or not native.option_granted(row, o)],
        'server_id': str(row.id),
        'name': row.name,
        'url': row.url,
        'auth_type': row.auth_type or 'none',
        'status': status or 'signed_out',
        'account': row.account or '',
        'enabled': bool(row.enabled),
    }


def _mcp_server_view(config: Any, *, can_edit: bool, connected: bool) -> dict[str, Any]:
    return {
        'id': config.id,
        'ref': config.key,
        'name': config.name,
        'description': config.description,
        'transport': config.transport.value,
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


def _can_edit_mcp(config: Any, user_key: str, is_admin: bool) -> bool:
    if not config.id:
        return False
    if config.owner_id:
        return str(config.owner_id) == str(user_key)
    return bool(is_admin)


def _channel_view(kind: str, row: Any | None, *, include_link_code: bool = False) -> dict[str, Any]:
    from cognitrix.channels import service as channel_service
    from cognitrix.tasks.automation import utcnow_str

    svc = channel_service.get_service()
    if row is None:
        return {
            'kind': kind,
            'configured': False,
            'enabled': False,
            'linked': False,
            'bot_hint': None,
            'app_auth_set': False,
            'bot_name': '',
            'agent_id': '',
            'send_alerts': True,
            'send_approvals': True,
            'answer_others': False,
            'peer_name': '',
            'linked_at': '',
            'status': '',
            'last_error': '',
            'connected': False,
            'mentions': kind in channel_service.MENTION_KINDS,
            'needs_public_url': kind in channel_service.WEBHOOK_KINDS,
        }
    token = str(row.bot_token or '')
    hint = f'…{token[-4:]}' if token else None
    out: dict[str, Any] = {
        'kind': kind,
        'configured': bool(token),
        'enabled': bool(row.enabled),
        'linked': bool(row.chat_id),
        'bot_hint': hint,
        'app_auth_set': bool(row.app_token),
        'bot_name': row.bot_name or '',
        'agent_id': row.agent_id or '',
        'send_alerts': bool(row.send_alerts),
        'send_approvals': bool(row.send_approvals),
        'answer_others': bool(row.answer_others),
        'peer_name': row.peer_name or '',
        'linked_at': row.linked_at or '',
        'status': row.status or '',
        'last_error': row.last_error or '',
        'connected': bool(svc and svc.is_connected(row.id)),
        'mentions': kind in channel_service.MENTION_KINDS,
        'needs_public_url': kind in channel_service.WEBHOOK_KINDS,
        'webhook_path': {
            'teams': f'/api/v1/channels/teams/{row.id}/messages',
            'whatsapp': f'/api/v1/channels/whatsapp/{row.id}/webhook',
            'sms': f'/api/v1/channels/sms/{row.id}/webhook',
        }.get(kind, ''),
    }
    if include_link_code:
        code = row.link_code if (
            not row.chat_id
            and row.link_code
            and (not row.link_code_expires_at or row.link_code_expires_at >= utcnow_str())
        ) else ''
        out['link_code'] = code
        out['link_code_expires_at'] = row.link_code_expires_at if code else ''
    return out


async def list_connections(
    user_id: str,
    *,
    is_admin: bool = False,
    kind: str = '',
) -> dict[str, Any]:
    """List connected apps, Composio, MCP servers, and chat channels with secrets masked."""
    from cognitrix.channels import service as channel_service
    from cognitrix.mcp import catalog, composio, registry
    from cognitrix.mcp.client import get_dynamic_client
    from cognitrix.models.chat_channel import ChatChannel

    wanted_kind = str(kind or '').strip().lower()
    if wanted_kind and wanted_kind not in ('all', 'apps', 'composio', 'mcp', 'channels'):
        raise ServiceError('invalid_kind', 'kind must be one of: all, apps, composio, mcp, channels.', 400)
    include_all = not wanted_kind or wanted_kind == 'all'

    result: dict[str, Any] = {}

    if include_all or wanted_kind == 'apps':
        rows = [r for r in await _own_mcp_rows(user_id) if not composio.is_account(r) and not composio.is_app(r)]
        by_app = {r.catalog_id: r for r in rows if r.catalog_id}
        shown = [app for app in catalog.CATALOG if catalog.offered(app) or app.id in by_app]
        result['apps'] = [{**catalog.public(app), 'connection': _app_connection_view(by_app.get(app.id))} for app in shown]
        result['custom_oauth_apps'] = [
            _app_connection_view(r) for r in rows
            if not r.catalog_id and (r.auth_type or '') == 'oauth'
        ]

    if include_all or wanted_kind == 'composio':
        key_info = await composio.key_status(user_id)
        conns = await composio.connections(user_id)
        result['composio'] = {
            'has_key': bool(key_info.get('has_key')),
            'hint': key_info.get('hint'),
            'connections': conns,
        }

    if include_all or wanted_kind == 'mcp':
        client = await get_dynamic_client()
        servers = await registry.visible_servers(user_id)
        result['mcp'] = [
            _mcp_server_view(
                c,
                can_edit=_can_edit_mcp(c, user_id, is_admin),
                connected=client.is_connected(c.key),
            )
            for c in servers
        ]

    if include_all or wanted_kind == 'channels':
        channels_out = []
        for ch_kind in channel_service.KINDS:
            row = await ChatChannel.find_one({'user_id': user_id, 'kind': ch_kind})
            channels_out.append(_channel_view(ch_kind, row))
        result['channels'] = {
            'available': channel_service.channels_enabled(),
            'items': channels_out,
        }

    return redact_secrets(result)


async def test_app(user_id: str, app_id: str) -> dict[str, Any]:
    """Run a connection check for a connected catalog or Composio app."""
    from cognitrix.mcp import catalog, composio
    from cognitrix.mcp import setup as app_setup
    from cognitrix.models.mcp_server import MCPServer

    target = str(app_id or '').strip()
    if not target:
        raise ServiceError('missing_app_id', 'app_id is required.', 400)

    app = catalog.get(target)
    if app is not None:
        row = next((r for r in await _own_mcp_rows(user_id) if r.catalog_id == app.id), None)
        conn = _app_connection_view(row)
        if row is None or conn is None or conn['status'] == 'signed_out':
            raise ServiceError('not_connected', f'Connect {app.name} first.', 400)
        return redact_secrets(await app_setup.check_connection(row))

    row = await MCPServer.get(target)
    if row is not None and str(row.owner_id or '') == str(user_id) and (composio.is_app(row) or (row.auth_type or '') == 'oauth'):
        return redact_secrets(await app_setup.check_connection(row))

    raise ServiceError('not_found', f'No such app "{target}".', 404)


def _catalog_app_or_error(app_id: str) -> Any:
    from cognitrix.mcp import catalog

    app = catalog.get(str(app_id or '').strip())
    if app is None:
        raise ServiceError('not_found', f'No such app "{app_id}".', 404)
    return app


async def _ensure_catalog_row(app: Any, user_id: str, auth_type: str = 'oauth') -> Any:
    from cognitrix.mcp import registry
    from cognitrix.models.mcp_server import MCPServer

    for row in await _own_mcp_rows(user_id):
        if row.catalog_id == app.id:
            return row
    taken = {c.name for c in await registry.visible_servers(user_id)}
    base = app.id.replace('google-', 'google_').replace('-', '_')
    name, n = base, 2
    while name in taken:
        name = f'{base}-{n}'
        n += 1
    row = MCPServer(
        name=name,
        owner_id=user_id,
        transport='http',
        description=app.description,
        url=app.url,
        enabled=True,
        auth_type=auth_type,
        catalog_id=app.id,
        status='',
        account='',
    )
    await row.save()
    return await MCPServer.find_one({'owner_id': user_id, 'catalog_id': app.id}) or row


async def read_app_options_state(user_id: str, app_id: str) -> dict[str, Any]:
    """Read the live normalized option ids for ``app_id`` (for undo drift checks)."""
    from cognitrix.mcp import catalog

    app = catalog.get(str(app_id or '').strip())
    if app is None:
        return {'app_id': str(app_id or ''), 'options': []}
    row = next((r for r in await _own_mcp_rows(user_id) if r.catalog_id == app.id), None)
    chosen = [o.id for o in catalog.chosen_options(app, row)] if row is not None else []
    return {'app_id': app.id, 'options': chosen}


async def set_app_options(
    user_id: str,
    app_id: str,
    options: list[str],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Update optional permissions on a catalog app and return ``(connection, before, after)``."""
    from cognitrix.models.mcp_server import MCPServer

    app = _catalog_app_or_error(app_id)
    known = {o.id for o in app.options}
    raw_opts = [str(x).strip() for x in (options or []) if str(x).strip()]
    wanted = [o for o in dict.fromkeys(raw_opts) if o in known]
    if len(wanted) != len(set(raw_opts)):
        raise ServiceError('invalid_option', f"{app.name} doesn't have that option.", 400)

    before = await read_app_options_state(user_id, app.id)
    row = next((r for r in await _own_mcp_rows(user_id) if r.catalog_id == app.id), None)
    if row is None:
        row = await _ensure_catalog_row(app, user_id, 'oauth')
    await MCPServer.update_one({'id': row.id}, {'options': wanted})
    updated = await MCPServer.get(row.id)
    after = await read_app_options_state(user_id, app.id)
    return _app_connection_view(updated) or {}, before, after


async def restore_app_options(user_id: str, before: dict[str, Any]) -> None:
    """Restore previously recorded app options."""
    from cognitrix.models.mcp_server import MCPServer

    app_id = str(before.get('app_id') or '').strip()
    if not app_id:
        return
    options = [str(x) for x in (before.get('options') or [])]
    row = next((r for r in await _own_mcp_rows(user_id) if r.catalog_id == app_id), None)
    if row is not None:
        await MCPServer.update_one({'id': row.id}, {'options': options})


async def disconnect_app(user_id: str, app_id: str) -> dict[str, Any]:
    """Disconnect a catalog app, Composio app, or custom OAuth server."""
    from cognitrix.mcp import catalog, composio, oauth
    from cognitrix.models.mcp_server import MCPServer

    target = str(app_id or '').strip()
    if not target:
        raise ServiceError('missing_app_id', 'app_id is required.', 400)

    app = catalog.get(target)
    if app is not None:
        row = next((r for r in await _own_mcp_rows(user_id) if r.catalog_id == app.id), None)
        if row is not None:
            await oauth.sign_out(row)
            await MCPServer.update_one(
                {'id': row.id},
                {'headers': '', 'status': '', 'account': '', 'auth_type': 'oauth'},
            )
        return {'disconnected': True, 'app_id': app.id, 'name': app.name}

    row = await MCPServer.get(target)
    if row is None or str(row.owner_id or '') != str(user_id):
        raise ServiceError('not_found', f'No such app "{target}".', 404)
    if composio.is_app(row):
        try:
            await composio.disconnect(user_id, str(row.id))
        except composio.ComposioError as exc:
            raise ServiceError('composio_error', exc.user_message, status=exc.status) from None
        return {'disconnected': True, 'app_id': str(row.id), 'name': row.name}
    await oauth.sign_out(row)
    return {'disconnected': True, 'app_id': str(row.id), 'name': row.name}


async def _disconnect_mcp_client(key: str) -> None:
    from cognitrix.mcp.client import get_dynamic_client

    client = await get_dynamic_client()
    client.stopped.discard(key)
    client.settings_changed(key)
    await client.disconnect_from_server(key)


async def test_mcp_server(user_id: str, server_ref: str, *, is_admin: bool = False) -> dict[str, Any]:
    """Test connecting to a visible MCP server and list its tools."""
    from cognitrix.api.routes import mcp as mcp_routes
    from cognitrix.mcp import registry
    from cognitrix.mcp.client import get_dynamic_client

    ref = str(server_ref or '').strip()
    if not ref:
        raise ServiceError('missing_server_id', 'server_id is required.', 400)
    config = await registry.resolve(ref, user_id)
    if config is None:
        raise ServiceError('not_found', 'MCP server not found.', 404)
    if not config.enabled:
        return {'connected': False, 'tools': [], 'error': 'This server is turned off.'}
    if config.owner_id and config.transport.value != 'stdio':
        try:
            await mcp_routes._check_url(config.url, allow_private=is_admin or _desktop())
        except Exception as exc:
            raise _translate_http_error(exc) from None
    client = await get_dynamic_client()
    await _disconnect_mcp_client(config.key)
    problem = await registry.prepare(client, config)
    if problem:
        if config.auth_type != 'oauth':
            problem = "Couldn't connect. Check the address, headers or command."
        return {'connected': False, 'tools': [], 'error': problem}
    return redact_secrets(await mcp_routes._listed(client, config))


async def add_mcp_server(
    user_id: str,
    *,
    is_admin: bool,
    name: str,
    transport: str = 'http',
    url: str | None = None,
    command: str | None = None,
    args: list[str] | None = None,
    cwd: str | None = None,
    description: str = '',
    headers: dict[str, str] | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 30,
    tool_timeout: int | None = None,
    restart: bool = True,
    enabled: bool = True,
    shared: bool = False,
) -> dict[str, Any]:
    """Add an MCP server (stdio and shared servers are Admin-only; raw secret headers/env rejected)."""
    from cognitrix.api.routes import mcp as mcp_routes
    from cognitrix.mcp import registry
    from cognitrix.models.mcp_server import MCPServer

    transport_norm = str(transport or 'http').strip().lower()
    if transport_norm not in ('auto', 'http', 'sse', 'stdio'):
        raise ServiceError('invalid_transport', "transport must be 'auto', 'http', 'sse', or 'stdio'.", 400)
    if shared and not is_admin:
        raise ServiceError('admin_required', 'Only an admin can add a server for everyone.', 403)
    if transport_norm == 'stdio' and not is_admin:
        raise ServiceError(
            'admin_required',
            'Only an admin can add servers that run a command on this machine.',
            403,
        )

    reject_raw_secret_mapping(headers, 'headers')
    reject_raw_secret_mapping(env, 'env')

    owner = None if shared else user_id
    try:
        clean_name, clean_url = await mcp_routes._validate(
            name=str(name or ''),
            transport=transport_norm,
            url=url,
            command=command,
            owner=owner,
            admin=is_admin,
        )
        stdio = transport_norm == 'stdio'
        clean_headers = {} if stdio else mcp_routes._merge_secrets(headers or {}, None)
        clean_env = mcp_routes._merge_secrets(env or {}, None) if stdio else {}
        picked = await mcp_routes._pick_transport(
            transport_norm,
            clean_url,
            allow_private=is_admin or _desktop(),
            headers=None if stdio else (clean_headers or None),
            owner=owner,
        )
        clean_cwd = mcp_routes._folder(cwd) if stdio else None
    except Exception as exc:
        raise _translate_http_error(exc) from None

    row = MCPServer(
        name=clean_name,
        owner_id=owner,
        transport=picked,
        description=str(description or '').strip(),
        url=clean_url,
        command=str(command or '').strip() if stdio and command else None,
        args=[str(a) for a in (args or [])] if stdio else [],
        env=mcp_routes._sealed(clean_env) if stdio else '',
        headers='' if stdio else mcp_routes._sealed(clean_headers),
        timeout=mcp_routes._connect_seconds(timeout),
        cwd=clean_cwd,
        tool_timeout=mcp_routes._tool_seconds(tool_timeout),
        restart=bool(restart),
        enabled=bool(enabled),
    )
    await row.save()
    saved = await MCPServer.find_one({'id': row.id}) or row
    config = registry.config_from_row(saved)
    return _mcp_server_view(config, can_edit=True, connected=False)


def _mcp_row_field_value(row: Any, key: str) -> Any:
    from cognitrix.mcp import registry

    if key == 'access':
        return registry.connection_access(getattr(row, 'access', None))
    if key == 'restart':
        return getattr(row, 'restart', None) is not False
    if key == 'enabled':
        return bool(getattr(row, 'enabled', True))
    if key == 'timeout':
        return int(getattr(row, 'timeout', 30) or 30)
    if key == 'tool_timeout':
        val = getattr(row, 'tool_timeout', None)
        return int(val) if val else None
    if key == 'args':
        return list(getattr(row, 'args', None) or [])
    return getattr(row, key, None)


async def read_mcp_server_state(server_id: str, keys: list[str] | tuple[str, ...]) -> dict[str, Any]:
    """Read live non-secret fields on ``MCPServer`` for undo drift verification."""
    from cognitrix.models.mcp_server import MCPServer

    row = await MCPServer.get(str(server_id))
    if row is None:
        return {'server_id': str(server_id), 'deleted': True}
    out: dict[str, Any] = {'server_id': str(row.id)}
    for k in keys:
        if k == 'server_id':
            continue
        out[k] = _mcp_row_field_value(row, k)
    return out


async def update_mcp_server(
    user_id: str,
    server_ref: str,
    *,
    is_admin: bool,
    name: str | None = None,
    transport: str | None = None,
    description: str | None = None,
    url: str | None = None,
    headers: dict[str, str] | None = None,
    command: str | None = None,
    args: list[str] | None = None,
    env: dict[str, str] | None = None,
    timeout: int | None = None,
    cwd: str | None = None,
    tool_timeout: int | None = None,
    tool_timeout_set: bool = False,
    restart: bool | None = None,
    enabled: bool | None = None,
    access: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], bool, bool]:
    """Update an MCP server. Rejects raw secret headers/env.

    Returns ``(view, before, after, is_tier1_undoable, requires_admin)``.
    """
    from cognitrix.api.routes import mcp as mcp_routes
    from cognitrix.mcp import registry
    from cognitrix.models.mcp_server import MCPServer
    from cognitrix.safety.permissions import CONNECTION_LEVELS

    reject_raw_secret_mapping(headers, 'headers')
    reject_raw_secret_mapping(env, 'env')

    ref = str(server_ref or '').strip()
    if not ref:
        raise ServiceError('missing_server_id', 'server_id is required.', 400)
    config = await registry.resolve(ref, user_id)
    if config is None:
        raise ServiceError('not_found', 'MCP server not found.', 404)
    if not _can_edit_mcp(config, user_id, is_admin):
        raise ServiceError('forbidden', "You can't change this server.", 403)

    access_clean: str | None = None
    if access is not None:
        access_clean = str(access).strip().lower()
        if access_clean not in CONNECTION_LEVELS:
            raise ServiceError('invalid_access', "Use 'auto', 'allow', 'ask', or 'off'.", 400)

    update_payload: dict[str, Any] = {}
    if name is not None:
        update_payload['name'] = name
    if transport is not None:
        update_payload['transport'] = transport
    if description is not None:
        update_payload['description'] = description
    if url is not None:
        update_payload['url'] = url
    if headers is not None:
        update_payload['headers'] = headers
    if command is not None:
        update_payload['command'] = command
    if args is not None:
        update_payload['args'] = args
    if env is not None:
        update_payload['env'] = env
    if timeout is not None:
        update_payload['timeout'] = timeout
    if cwd is not None:
        update_payload['cwd'] = cwd
    if tool_timeout_set:
        update_payload['tool_timeout'] = tool_timeout
    if restart is not None:
        update_payload['restart'] = restart
    if enabled is not None:
        update_payload['enabled'] = enabled

    body = mcp_routes.ServerUpdate(**update_payload)
    requires_admin = (not config.owner_id) or config.transport.value == 'stdio' or transport == 'stdio'

    async with mcp_routes._edit_lock(config.key):
        fresh = await registry.resolve(str(config.id), user_id)
        if fresh is None:
            raise ServiceError('not_found', 'MCP server not found.', 404)
        row_before = await MCPServer.get(fresh.id)
        if row_before is None:
            raise ServiceError('not_found', 'MCP server not found.', 404)

        try:
            changes = await mcp_routes._changes(fresh, body, is_admin)
        except Exception as exc:
            raise _translate_http_error(exc) from None

        if access_clean is not None:
            changes['access'] = '' if access_clean == 'auto' else access_clean

        tracked_keys = [
            k for k in ('enabled', 'description', 'timeout', 'tool_timeout', 'restart', 'access', 'name')
            if k in changes
        ]
        before_snap: dict[str, Any] = {'server_id': str(fresh.id)}
        for k in tracked_keys:
            before_snap[k] = _mcp_row_field_value(row_before, k)

        if changes:
            await MCPServer.update_one({'id': fresh.id}, changes)
        await _disconnect_mcp_client(fresh.key)
        row_after = await MCPServer.get(fresh.id)

    if changes.get('enabled') is False and row_after is not None:
        await mcp_routes._clear_reconnect_alerts(row_after)

    after_snap: dict[str, Any] = {'server_id': str(fresh.id)}
    for k in tracked_keys:
        after_snap[k] = _mcp_row_field_value(row_after, k)

    tier2_changed = (
        access_clean == 'allow'
        or any(v is not None for v in (url, command, args, cwd, headers, env, transport))
    )
    is_tier1_undoable = (not tier2_changed) and bool(tracked_keys)
    view = _mcp_server_view(registry.config_from_row(row_after), can_edit=True, connected=False)
    return view, before_snap, after_snap, is_tier1_undoable, requires_admin


async def restore_mcp_server(server_id: str, before: dict[str, Any]) -> None:
    """Restore previously snapshotted non-secret fields on an MCP server."""
    from cognitrix.api.routes import mcp as mcp_routes
    from cognitrix.app_control.undo import UndoConflict
    from cognitrix.mcp import registry
    from cognitrix.models.mcp_server import MCPServer

    row = await MCPServer.get(str(server_id))
    if row is None:
        return
    cfg_before = registry.config_from_row(row)
    async with mcp_routes._edit_lock(cfg_before.key):
        fresh_row = await MCPServer.get(row.id)
        if fresh_row is None:
            return
        fresh_cfg = registry.config_from_row(fresh_row)
        changes: dict[str, Any] = {}
        for k in ('enabled', 'description', 'timeout', 'tool_timeout', 'restart'):
            if k in before:
                changes[k] = before[k]
        if 'name' in before:
            restored_name = str(before['name'] or '').strip()
            if restored_name and restored_name != fresh_cfg.name:
                for other in await registry.visible_servers(fresh_cfg.owner_id):
                    if other.name == restored_name and other.key != fresh_cfg.key:
                        raise UndoConflict(
                            f"Cannot restore MCP server name '{restored_name}': another visible server already uses that name."
                        )
                changes['name'] = restored_name
        if 'access' in before:
            acc = str(before['access'] or 'auto').strip().lower()
            changes['access'] = '' if acc == 'auto' else acc
        if changes:
            await MCPServer.update_one({'id': fresh_row.id}, changes)
        cfg = registry.config_from_row(await MCPServer.get(fresh_row.id) or fresh_row)
    await _disconnect_mcp_client(cfg.key)


async def remove_mcp_server(user_id: str, server_ref: str, *, is_admin: bool) -> dict[str, Any]:
    """Delete an MCP server (signing out OAuth tokens if applicable)."""
    from cognitrix.mcp import oauth, registry
    from cognitrix.models.mcp_server import MCPServer

    ref = str(server_ref or '').strip()
    if not ref:
        raise ServiceError('missing_server_id', 'server_id is required.', 400)
    config = await registry.resolve(ref, user_id)
    if config is None:
        raise ServiceError('not_found', 'MCP server not found.', 404)
    if not _can_edit_mcp(config, user_id, is_admin):
        raise ServiceError('forbidden', "You can't remove this server.", 403)
    if (config.auth_type or '') == 'oauth':
        try:
            row = await MCPServer.get(config.id)
            if row is not None:
                await oauth.sign_out(row)
        except Exception:
            logger.exception("Could not sign out of '%s' before removing it", config.name)
    await MCPServer.delete_many({'id': config.id})
    await _disconnect_mcp_client(config.key)
    return {'deleted': True, 'id': str(config.id), 'name': config.name}


def _check_channel_kind(kind: str) -> str:
    from cognitrix.channels import service as channel_service

    k = str(kind or '').strip().lower()
    if k not in channel_service.KINDS:
        raise ServiceError(
            'unknown_channel',
            f"Unknown chat app '{kind}'. Supported: {', '.join(channel_service.KINDS)}.",
            404,
        )
    return k


async def read_channel_config_state(
    user_id: str,
    kind: str,
    *,
    include_session: bool = False,
) -> dict[str, Any]:
    """Read non-secret channel config fields for undo drift detection."""
    from cognitrix.models.chat_channel import ChatChannel

    k = _check_channel_kind(kind)
    row = await ChatChannel.find_one({'user_id': user_id, 'kind': k})
    if row is None:
        return {'kind': k, 'configured': False}
    state: dict[str, Any] = {
        'kind': k,
        'configured': True,
        'enabled': bool(row.enabled),
        'agent_id': str(row.agent_id or ''),
        'send_alerts': bool(row.send_alerts),
        'send_approvals': bool(row.send_approvals),
        'answer_others': bool(row.answer_others),
    }
    if include_session:
        state['session_id'] = str(row.session_id or '')
    return state


async def update_channel_config(
    user_id: str,
    kind: str,
    *,
    enabled: bool | None = None,
    agent_id: str | None = None,
    send_alerts: bool | None = None,
    send_approvals: bool | None = None,
    answer_others: bool | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Update non-secret channel options (enabled, agent_id, send_alerts, send_approvals, answer_others)."""
    from cognitrix.agents import access as agent_access
    from cognitrix.channels import service as channel_service
    from cognitrix.models.chat_channel import ChatChannel

    k = _check_channel_kind(kind)
    row = await ChatChannel.find_one({'user_id': user_id, 'kind': k})
    if row is None:
        raise ServiceError(
            'not_configured',
            f'{k} is not connected yet. Summon the channel setup card to enter bot tokens directly.',
            404,
        )

    data: dict[str, Any] = {}
    agent_changed = False
    if agent_id is not None:
        aid = str(agent_id).strip()
        if aid and await agent_access.find_visible_agent(user_id, agent_id=aid) is None:
            raise ServiceError('not_found', 'Agent not found.', 404)
        if aid != (row.agent_id or ''):
            agent_changed = True
            data.update({'agent_id': aid, 'session_id': ''})
    if answer_others and k not in channel_service.MENTION_KINDS:
        raise ServiceError('invalid_option', 'Only Slack and Teams bots can answer in shared channels.', 400)
    for field_name, val in (
        ('enabled', enabled),
        ('send_alerts', send_alerts),
        ('send_approvals', send_approvals),
        ('answer_others', answer_others),
    ):
        if val is not None:
            data[field_name] = bool(val)

    before = await read_channel_config_state(user_id, k, include_session=agent_changed)
    if data:
        await ChatChannel.update_one({'id': row.id}, data)
    updated = await ChatChannel.find_one({'user_id': user_id, 'kind': k})
    if 'enabled' in data and updated is not None:
        svc = channel_service.get_service()
        if svc is not None:
            await svc.reload(updated.id)
    after = await read_channel_config_state(user_id, k, include_session=agent_changed)
    return _channel_view(k, updated), before, after


async def restore_channel_config(user_id: str, kind: str, before: dict[str, Any]) -> None:
    """Restore previously saved non-secret channel config fields."""
    from cognitrix.channels import service as channel_service
    from cognitrix.models.chat_channel import ChatChannel

    k = _check_channel_kind(kind)
    row = await ChatChannel.find_one({'user_id': user_id, 'kind': k})
    if row is None:
        return
    data: dict[str, Any] = {}
    for field_name in ('enabled', 'send_alerts', 'send_approvals', 'answer_others'):
        if field_name in before:
            data[field_name] = bool(before[field_name])
    if 'agent_id' in before:
        data['agent_id'] = str(before['agent_id'] or '')
    if 'session_id' in before:
        data['session_id'] = str(before['session_id'] or '')
    if data:
        await ChatChannel.update_one({'id': row.id}, data)
        svc = channel_service.get_service()
        if svc is not None:
            await svc.reload(row.id)


async def test_channel(user_id: str, kind: str) -> dict[str, Any]:
    """Send a test message over a linked, connected chat channel."""
    from cognitrix.channels import service as channel_service
    from cognitrix.models.chat_channel import ChatChannel

    k = _check_channel_kind(kind)
    row = await ChatChannel.find_one({'user_id': user_id, 'kind': k})
    if row is None or not row.chat_id:
        raise ServiceError('not_linked', 'Link a chat first.', 409)
    svc = channel_service.get_service()
    if svc is None or not svc.is_connected(row.id):
        raise ServiceError('not_connected', 'The bot is not connected right now.', 409)
    await svc.send(row, row.chat_id, 'Test message from Cognitrix. Alerts and approvals will show up here.')
    return {'status': 'sent', 'kind': k}


async def relink_channel(user_id: str, kind: str) -> dict[str, Any]:
    """Unlink the current chat on a channel and issue a fresh one-time link code."""
    from cognitrix.channels import service as channel_service
    from cognitrix.models.chat_channel import ChannelThread, ChatChannel

    k = _check_channel_kind(kind)
    row = await ChatChannel.find_one({'user_id': user_id, 'kind': k})
    if row is None:
        raise ServiceError('not_found', 'Connect the bot first.', 404)
    code, expires = channel_service.new_link_code()
    await ChatChannel.update_one({'id': row.id}, {
        'chat_id': '',
        'peer_id': '',
        'peer_name': '',
        'linked_at': '',
        'session_id': '',
        'link_code': code,
        'link_code_expires_at': expires,
    })
    await ChannelThread.delete_many({'channel_id': row.id})
    svc = channel_service.get_service()
    if svc is not None:
        await svc.cancel_turn(row.id)
    updated = await ChatChannel.get(row.id)
    return _channel_view(k, updated, include_link_code=True)


async def disconnect_channel(user_id: str, kind: str) -> dict[str, Any]:
    """Disconnect and remove a configured chat channel."""
    from cognitrix.channels import service as channel_service
    from cognitrix.models.chat_channel import ChannelDelivery, ChannelThread, ChatChannel

    k = _check_channel_kind(kind)
    row = await ChatChannel.find_one({'user_id': user_id, 'kind': k})
    if row is None:
        raise ServiceError('not_found', 'Channel is not connected.', 404)
    await ChatChannel.delete_many({'id': row.id})
    await ChannelDelivery.delete_many({'channel_id': row.id})
    await ChannelThread.delete_many({'channel_id': row.id})
    svc = channel_service.get_service()
    if svc is not None:
        await svc.reload(row.id)
    return {'status': 'deleted', 'kind': k}


async def modify_credential_hosts(
    user_id: str,
    credential_ref: str,
    *,
    allowed_hosts: list[str],
    use_in_browser: bool | None = None,
) -> dict[str, Any]:
    """Update ``allowed_hosts`` (and optionally ``use_in_browser``) on a saved credential without touching secrets."""
    from cognitrix.api.routes import credentials as cred_routes
    from cognitrix.credentials import describe, forget_cached, load_rows
    from cognitrix.models.credential import Credential

    ref = str(credential_ref or '').strip()
    if not ref:
        raise ServiceError('missing_credential', 'credential name or id is required.', 400)
    rows = await load_rows(user_id)
    row = next(
        (r for r in rows if str(r.id) == ref or str(r.name).lower() == ref.lower()),
        None,
    )
    if row is None:
        raise ServiceError('not_found', f'Saved sign-in "{ref}" not found.', 404)

    try:
        clean_hosts = cred_routes._hosts(list(allowed_hosts or []))
    except Exception as exc:
        raise _translate_http_error(exc) from None

    kept = [h for h in (row.browser_hosts or []) if h in clean_hosts]
    changes: dict[str, Any] = {'allowed_hosts': clean_hosts}
    if use_in_browser is False:
        changes['browser_hosts'] = []
    elif use_in_browser and not kept:
        changes['browser_hosts'] = cred_routes._sites(clean_hosts)
    else:
        changes['browser_hosts'] = kept

    await Credential.update_one({'id': row.id}, changes)
    forget_cached(user_id)
    updated = await Credential.get(row.id) or row
    data = describe(updated)
    data.update({
        'id': str(updated.id),
        'header': updated.header or '',
        'hint': updated.hint or '',
        'placeholder': '{{secret:' + updated.name + '}}',
    })
    return redact_secrets(data)


# ============================================================================
# Skills & Standing Assistants
# ============================================================================


async def list_skills(user_id: str, *, include_drafts: bool = False) -> dict[str, Any]:
    """List personal skills, shared skills, and optionally pending skill drafts."""
    from cognitrix.skills import drafts, personal
    from cognitrix.skills.manager import get_skill_manager

    mine = await personal.skills_of(user_id)
    own_names = {row.name for row in mine}
    personal_list = [personal.public(row) for row in mine]

    shared_list = []
    try:
        for s in await get_skill_manager().list_skills():
            if getattr(s, 'user_invocable', True) and s.name not in own_names:
                shared_list.append({
                    'name': s.name,
                    'description': s.description,
                    'category': s.category,
                    'argument_hint': s.argument_hint or '',
                    'tags': list(s.tags or []),
                    'scope': 'everyone',
                })
    except Exception:
        logger.debug('Could not list shared skills', exc_info=True)

    out: dict[str, Any] = {
        'personal': personal_list,
        'shared': shared_list,
        'total': len(personal_list) + len(shared_list),
    }
    if include_drafts:
        pending = await drafts.drafts_of(user_id)
        out['drafts'] = [drafts.public_draft(d) for d in pending]
    return out


async def read_skill(user_id: str, name: str) -> dict[str, Any]:
    """Read a personal or shared skill by name (or personal skill id)."""
    from cognitrix.skills import personal
    from cognitrix.skills.manager import get_skill_manager

    wanted = str(name or '').strip().lstrip('/')
    if not wanted:
        raise ServiceError('missing_name', 'name is required.', 400)

    mine = await personal.get(user_id, wanted)
    if mine is None:
        by_id = await personal.PersonalSkill.get(wanted)
        if by_id is not None and str(by_id.user_id) == str(user_id):
            mine = by_id
    if mine is not None:
        return {**personal.public(mine), 'scope': 'mine', 'category': 'personal'}

    shared = await get_skill_manager().get_skill(wanted.lower())
    if shared is not None:
        return {
            'name': shared.name,
            'description': shared.description,
            'body': shared.body,
            'category': shared.category,
            'tags': list(shared.tags or []),
            'scope': 'everyone',
        }
    raise ServiceError('not_found', f'Skill "{wanted}" not found.', 404)


async def _find_own_skill(user_id: str, skill_ref: str) -> Any:
    from cognitrix.skills import personal

    ref = str(skill_ref or '').strip().lstrip('/')
    if not ref:
        raise ServiceError('missing_skill', 'Provide skill_id or name.', 400)
    row = await personal.PersonalSkill.get(ref)
    if row is not None and str(row.user_id) == str(user_id):
        return row
    by_name = await personal.get(user_id, ref)
    if by_name is not None:
        return by_name
    raise ServiceError('not_found', f'Personal skill "{ref}" not found.', 404)


def _check_skill_no_secrets(*texts: str | None) -> None:
    for text in texts:
        if text is None:
            continue
        err = check_no_secrets(text)
        if err is not None:
            raise ServiceError(
                'secret_rejected',
                'Skill content cannot contain raw secrets, API keys, tokens, or private keys. '
                'Reference saved sign-ins with {{secret:name}} instead.',
                400,
            )


async def read_personal_skill_state(user_id: str, skill_id: str, expected_name: str = '') -> dict[str, Any]:
    """Read live state of a personal skill for undo drift checking."""
    from cognitrix.skills import personal

    row = await personal.PersonalSkill.get(str(skill_id)) if skill_id else None
    if row is not None and str(row.user_id) != str(user_id):
        row = None
    if row is None and expected_name:
        row = await personal.get(user_id, expected_name)
    if row is None:
        return {'exists': False, 'id': str(skill_id or ''), 'name': str(expected_name or '')}
    return {
        'exists': True,
        'id': str(row.id),
        'name': row.name,
        'description': row.description,
        'body': row.body,
        'author': row.author or '',
    }


async def create_personal_skill(
    user_id: str,
    *,
    name: str,
    description: str,
    body: str,
    author: str = '',
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Create a personal skill after checking content for secrets."""
    from cognitrix.skills import personal
    from cognitrix.skills.drafts import DraftError

    _check_skill_no_secrets(name, description, body)
    try:
        row = await personal.create(user_id, name, description, body, author=author)
    except DraftError as exc:
        raise ServiceError('invalid_skill', str(exc), 422) from None
    before = {'exists': False, 'id': str(row.id), 'name': row.name}
    after = {
        'exists': True,
        'id': str(row.id),
        'name': row.name,
        'description': row.description,
        'body': row.body,
        'author': row.author or '',
    }
    return personal.public(row), before, after


async def edit_personal_skill(
    user_id: str,
    skill_ref: str,
    *,
    name: str | None = None,
    description: str | None = None,
    body: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Edit an existing personal skill after checking content for secrets."""
    from cognitrix.skills import personal
    from cognitrix.skills.drafts import DraftError

    _check_skill_no_secrets(name, description, body)
    row = await _find_own_skill(user_id, skill_ref)
    before = {
        'exists': True,
        'id': str(row.id),
        'name': row.name,
        'description': row.description,
        'body': row.body,
        'author': row.author or '',
    }
    try:
        updated = await personal.update(row, name=name, description=description, body=body)
    except DraftError as exc:
        raise ServiceError('invalid_skill', str(exc), 422) from None
    after = {
        'exists': True,
        'id': str(updated.id),
        'name': updated.name,
        'description': updated.description,
        'body': updated.body,
        'author': updated.author or '',
    }
    return personal.public(updated), before, after


async def delete_personal_skill(
    user_id: str,
    skill_ref: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Delete a personal skill and return a restorable snapshot."""
    from cognitrix.skills import personal

    row = await _find_own_skill(user_id, skill_ref)
    before = {
        'exists': True,
        'id': str(row.id),
        'name': row.name,
        'description': row.description,
        'body': row.body,
        'author': row.author or '',
    }
    after = {'exists': False, 'id': str(row.id), 'name': row.name}
    await personal.delete(row)
    return {'deleted': True, 'id': str(row.id), 'name': row.name}, before, after


async def restore_personal_skill(user_id: str, before: dict[str, Any], target_ref: str) -> None:
    """Undo handler for ``personal_skill_create``, ``personal_skill``, and ``personal_skill_delete``."""
    from cognitrix.skills import personal

    exists_before = bool(before.get('exists'))
    skill_id = str(before.get('id') or target_ref or '').strip()
    name = str(before.get('name') or '').strip()

    if not exists_before:
        row = await personal.PersonalSkill.get(skill_id) if skill_id else None
        if row is not None and str(row.user_id) == str(user_id):
            await personal.delete(row)
            return
        if name:
            by_name = await personal.get(user_id, name)
            if by_name is not None:
                await personal.delete(by_name)
        return

    existing = await personal.PersonalSkill.get(skill_id) if skill_id else None
    if existing is not None and str(existing.user_id) == str(user_id):
        if name and name != existing.name and await personal.name_taken(user_id, name):
            raise ServiceError(
                'conflict',
                f"Cannot restore skill '{name}': another skill with that name already exists.",
                409,
            )
        await personal.PersonalSkill.update_one(
            {'id': existing.id},
            {
                'name': name,
                'description': str(before.get('description') or ''),
                'body': str(before.get('body') or ''),
                'author': str(before.get('author') or ''),
            },
        )
        return

    if name and await personal.name_taken(user_id, name):
        raise ServiceError(
            'conflict',
            f"Cannot restore skill '{name}': another skill with that name already exists.",
            409,
        )

    # Recreate a deleted skill with its original id/content.
    kwargs: dict[str, Any] = {
        'user_id': str(user_id),
        'name': name,
        'description': str(before.get('description') or ''),
        'body': str(before.get('body') or ''),
        'author': str(before.get('author') or ''),
    }
    if skill_id:
        kwargs['id'] = skill_id
    recreated = personal.PersonalSkill(**kwargs)
    await recreated.save()


async def share_personal_skill(user_id: str, skill_ref: str, *, is_admin: bool) -> dict[str, Any]:
    """Promote a personal skill to a shared skill (Admin-only)."""
    from cognitrix.skills import personal
    from cognitrix.skills.drafts import DraftError

    if not is_admin:
        raise ServiceError('admin_required', 'Only an admin can share a skill with everyone.', 403)
    row = await _find_own_skill(user_id, skill_ref)
    _check_skill_no_secrets(row.name, row.description, row.body)
    try:
        manifest = await personal.share_with_everyone(row)
    except DraftError as exc:
        raise ServiceError('conflict', str(exc), 409) from None
    except Exception as exc:
        raise ServiceError('share_failed', f"Couldn't share the skill: {exc}", 422) from None
    return {'status': 'shared', 'name': manifest.name}


async def approve_skill_draft(
    user_id: str,
    draft_id: str,
    *,
    everyone: bool = False,
    is_admin: bool = False,
) -> dict[str, Any]:
    """Approve a pending skill draft into personal or shared (Admin) skills."""
    from cognitrix.skills import drafts

    if everyone and not is_admin:
        raise ServiceError('admin_required', 'Only an admin can save a skill for everyone.', 403)
    row = await drafts.SkillDraft.get(str(draft_id or '').strip())
    if row is None or str(row.user_id) != str(user_id):
        raise ServiceError('not_found', 'Draft not found.', 404)
    if row.status != drafts.PENDING:
        raise ServiceError('already_reviewed', 'This draft was already reviewed.', 409)
    _check_skill_no_secrets(row.name, row.description, row.body)
    try:
        saved = await drafts.approve(row, user_id, everyone=everyone)
    except drafts.DraftError as exc:
        raise ServiceError('conflict', str(exc), 409) from None
    return {'status': drafts.APPROVED, 'name': saved.name, 'scope': 'everyone' if everyone else 'mine'}


async def reject_skill_draft(user_id: str, draft_id: str) -> dict[str, Any]:
    """Reject a pending skill draft."""
    from cognitrix.skills import drafts

    row = await drafts.SkillDraft.get(str(draft_id or '').strip())
    if row is None or str(row.user_id) != str(user_id):
        raise ServiceError('not_found', 'Draft not found.', 404)
    if row.status != drafts.PENDING:
        raise ServiceError('already_reviewed', 'This draft was already reviewed.', 409)
    if not await drafts.reject(row, user_id):
        raise ServiceError('already_reviewed', 'This draft was already reviewed.', 409)
    return {'status': drafts.REJECTED, 'draft_id': str(row.id)}


async def _resolve_standing_agent(user_id: str, agent_id: str | None, *, edit: bool = False) -> Any:
    from cognitrix.agents import access as agent_access
    from cognitrix.assistant.setup import main_assistant

    if agent_id and str(agent_id).strip():
        agent = await agent_access.find_visible_agent(user_id, agent_id=str(agent_id).strip())
    else:
        agent = await main_assistant(user_id)
    if agent is None:
        raise ServiceError('not_found', 'Assistant agent not found.', 404)
    if edit:
        user = await user_or_stub(user_id)
        if not await agent_access.can_manage(agent, user):
            raise ServiceError(
                'forbidden',
                "Only this agent's owner can change its check-ins." if agent.owner_id
                else 'Only an admin can change a shared agent.',
                403,
            )
    return agent


async def _standing_view_for(user_id: str, agent: Any) -> dict[str, Any]:
    from cognitrix.tasks import standing
    from cognitrix.tasks.repository import RunRepository

    settings = standing.settings_of(agent)
    task = await standing.home_task(agent)
    if task is not None and str(task.owner_id or '') != str(user_id):
        task = None
    last_run = None
    if task is not None:
        latest = await RunRepository().latest_run(task.id)
        if latest is not None:
            last_run = {
                'id': latest.id,
                'status': str(getattr(latest.status, 'value', latest.status)),
                'completed_at': latest.completed_at,
                'result': (latest.result or '')[:600],
            }
    offers = [
        standing.public_offer(row) for row in await standing.offers_for(user_id, str(agent.id))
        if row.status == standing.OFFER_PENDING
    ]
    return {
        'agent_id': str(agent.id),
        'agent_name': str(agent.name or ''),
        'enabled': bool(settings['enabled'] and task is not None and task.schedule_enabled),
        'brief': settings['brief'],
        'every_minutes': settings['every_minutes'],
        'offers': settings['offers'],
        'acts': bool(settings.get('acts')),
        'primary': settings['primary'],
        'task_id': str(task.id) if task is not None else None,
        'notes': (task.notes or '') if task is not None else '',
        'next_check_at': (
            min(filter(None, [task.next_run_at, task.wake_at if task.wake_pending else None]), default=None)
            if task is not None and task.schedule_enabled else None
        ),
        'wake_reason': task.wake_reason if task is not None and task.wake_pending else None,
        'last_run': last_run,
        'pending_offers': offers,
        'limits': {
            'min_every_minutes': standing.MIN_EVERY_MINUTES,
            'max_every_minutes': standing.MAX_EVERY_MINUTES,
            'brief_max_chars': standing.BRIEF_MAX_CHARS,
        },
    }


async def get_standing(user_id: str, *, agent_id: str | None = None) -> dict[str, Any]:
    """Read standing assistant configuration and status."""
    agent = await _resolve_standing_agent(user_id, agent_id, edit=False)
    if agent.owner_id:
        agent = await _resolve_standing_agent(user_id, str(agent.id), edit=True)
    return await _standing_view_for(user_id, agent)


async def _owned_primary_ids(user_id: str, *, exclude_agent_id: str | None = None) -> list[str]:
    """Return sorted IDs of other user-owned agents currently marked primary."""
    from cognitrix.models.agent import Agent
    from cognitrix.tasks import standing

    ids: list[str] = []
    for other in await Agent.all() or []:
        if exclude_agent_id and str(other.id) == str(exclude_agent_id):
            continue
        if str(getattr(other, 'owner_id', '') or '') != str(user_id):
            continue
        if standing.settings_of(other)['primary']:
            ids.append(str(other.id))
    return sorted(ids)


async def read_standing_state(
    user_id: str,
    agent_id: str,
    *,
    displaced_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Read live standing settings snapshot for undo drift checking."""
    from cognitrix.agents import access as agent_access
    from cognitrix.tasks import standing

    agent = await agent_access.find_visible_agent(user_id, agent_id=str(agent_id))
    if agent is None:
        return {'agent_id': str(agent_id), 'missing': True}
    settings = standing.settings_of(agent)
    task = await standing.home_task(agent)
    if task is not None and str(task.owner_id or '') != str(user_id):
        task = None
    state: dict[str, Any] = {
        'agent_id': str(agent.id),
        'enabled': bool(settings['enabled']),
        'brief': dict(settings['brief']),
        'every_minutes': int(settings['every_minutes']),
        'offers': bool(settings['offers']),
        'acts': settings.get('acts'),
        'primary': bool(settings['primary']),
        'notes': (task.notes or '') if task is not None else '',
    }
    if displaced_ids:
        displaced_map: dict[str, bool | None] = {}
        for other_id in sorted({str(oid) for oid in displaced_ids if oid}):
            other = await agent_access.find_visible_agent(user_id, agent_id=other_id)
            if other is None:
                displaced_map[other_id] = None
            else:
                displaced_map[other_id] = bool(standing.settings_of(other)['primary'])
        state['displaced_primaries'] = displaced_map
    return state


async def configure_standing(
    user_id: str,
    *,
    agent_id: str | None = None,
    enabled: bool | None = None,
    brief: dict[str, str] | None = None,
    every_minutes: int | None = None,
    offers: bool | None = None,
    acts: bool | None = None,
    primary: bool | None = None,
    notes: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str, bool]:
    """Configure standing assistant settings and return ``(view, before, after, agent_id, requires_admin)``."""
    from cognitrix.tasks import standing
    from cognitrix.tasks.automation import NOTES_MAX_CHARS
    from cognitrix.tasks.base import Task

    agent = await _resolve_standing_agent(user_id, agent_id, edit=True)
    existing = await standing.home_task(agent)
    if existing is not None and str(existing.owner_id or '') != str(user_id):
        raise ServiceError('conflict', 'Someone else already runs check-ins for this agent.', 409)
    if not getattr(agent.llm, 'supports_tool_use', True) and enabled:
        raise ServiceError('unsupported', "This agent's model can't use tools, so it can't check in.", 400)
    if notes is not None and len(notes) > NOTES_MAX_CHARS:
        raise ServiceError('invalid_notes', f'Notes hold at most {NOTES_MAX_CHARS} characters.', 400)

    body: dict[str, Any] = {}
    if enabled is not None:
        body['enabled'] = enabled
    if brief is not None:
        body['brief'] = brief
    if every_minutes is not None:
        body['every_minutes'] = every_minutes
    if offers is not None:
        body['offers'] = offers
    if acts is not None:
        body['acts'] = acts
    if primary is not None:
        body['primary'] = primary

    try:
        cleaned = standing.clean_settings(body, standing.settings_of(agent))
    except ValueError as exc:
        raise ServiceError('invalid_standing', str(exc), 400) from None

    displaced_ids = (
        await _owned_primary_ids(user_id, exclude_agent_id=str(agent.id))
        if cleaned['primary']
        else []
    )
    before = await read_standing_state(user_id, str(agent.id), displaced_ids=displaced_ids)

    task = await standing.sync_home_task(
        agent,
        cleaned,
        owner_key=user_id,
        requested_by=user_id,
        authority_kind='jwt',
        authority_id=user_id,
    )
    if task is not None and notes is not None:
        await Task.update_one({'id': task.id}, {'notes': notes.strip() or None})
    if cleaned['primary']:
        await standing.clear_other_primaries(agent, user_id)
    await standing.save_settings(agent, cleaned)

    after = await read_standing_state(user_id, str(agent.id), displaced_ids=displaced_ids)
    view = await _standing_view_for(user_id, agent)
    requires_admin = not bool(getattr(agent, 'owner_id', None))
    return view, before, after, str(agent.id), requires_admin


async def restore_standing(user_id: str, agent_id: str, before: dict[str, Any]) -> None:
    """Restore previously snapshotted standing assistant settings."""
    from cognitrix.agents import access as agent_access
    from cognitrix.tasks import standing
    from cognitrix.tasks.base import Task

    agent = await agent_access.find_visible_agent(user_id, agent_id=str(agent_id))
    if agent is None:
        return
    current = standing.settings_of(agent)
    restored = dict(current)
    for k in ('enabled', 'brief', 'every_minutes', 'offers', 'acts', 'primary'):
        if k in before:
            restored[k] = before[k]
    task = await standing.sync_home_task(
        agent,
        restored,
        owner_key=user_id,
        requested_by=user_id,
        authority_kind='jwt',
        authority_id=user_id,
    )
    if task is not None and 'notes' in before:
        await Task.update_one({'id': task.id}, {'notes': str(before['notes'] or '').strip() or None})
    if restored['primary']:
        await standing.clear_other_primaries(agent, user_id)
    await standing.save_settings(agent, restored)

    displaced = before.get('displaced_primaries')
    if isinstance(displaced, dict):
        for other_id, was_primary in displaced.items():
            if was_primary is not True:
                continue
            other = await agent_access.find_visible_agent(user_id, agent_id=str(other_id))
            if other is None:
                continue
            if str(getattr(other, 'owner_id', '') or '') != str(user_id):
                continue
            other_settings = standing.settings_of(other)
            other_settings['primary'] = True
            await standing.clear_other_primaries(other, user_id)
            await standing.save_settings(other, other_settings)


async def trigger_checkin(user_id: str, *, agent_id: str | None = None) -> dict[str, Any]:
    """Trigger an immediate check-in run for a standing assistant."""
    from cognitrix.api.routes.tasks import _enqueue_task_start
    from cognitrix.tasks import standing
    from cognitrix.tasks.budget import stable_actor_key

    agent = await _resolve_standing_agent(user_id, agent_id, edit=True)
    task = await standing.home_task(agent)
    if task is None or str(task.owner_id or '') != str(user_id):
        raise ServiceError('not_configured', 'Write a brief and turn check-ins on first.', 409)
    try:
        run = await _enqueue_task_start(
            task,
            requested_by=user_id,
            actor_key=stable_actor_key('jwt', user_id),
            authority_kind='jwt',
            authority_id=user_id,
            trigger_kind='manual',
            trigger_note='The person asked for a check-in now',
        )
    except Exception as exc:
        raise _translate_http_error(exc) from None
    return {
        'task_id': str(task.id),
        'run_id': str(run.id),
        'status': str(getattr(run.status, 'value', run.status)),
    }


async def trigger_brief(user_id: str) -> dict[str, Any]:
    """Trigger an immediate morning brief run for the main assistant."""
    from cognitrix.api.routes.tasks import _enqueue_task_start
    from cognitrix.assistant import brief, proactivity
    from cognitrix.assistant.setup import main_assistant
    from cognitrix.tasks import standing
    from cognitrix.tasks.budget import stable_actor_key

    agent = await main_assistant(user_id)
    task = await standing.home_task(agent) if agent is not None else None
    if task is None or str(task.owner_id or '') != str(user_id):
        raise ServiceError('not_configured', "Turn your assistant's check-ins on first.", 409)
    try:
        run = await _enqueue_task_start(
            task,
            requested_by=user_id,
            actor_key=stable_actor_key('jwt', user_id),
            authority_kind='jwt',
            authority_id=user_id,
            trigger_kind='brief',
            trigger_note='The person asked for the brief now',
        )
    except Exception as exc:
        raise _translate_http_error(exc) from None
    settings = await proactivity.get_settings(user_id)
    await proactivity.save_settings(user_id, last_brief_day=brief.local_day(settings))
    return {
        'task_id': str(task.id),
        'run_id': str(run.id),
        'status': str(getattr(run.status, 'value', run.status)),
    }


# ============================================================================
# System, Health, Audit Log, Arena, Tailscale & Devices
# ============================================================================


async def get_system_info() -> dict[str, Any]:
    """Return engine version, addresses, database, coding agents, harnesses, and queue status."""
    from cognitrix import celery_worker
    from cognitrix.common import addresses, coding_agents
    from cognitrix.config import settings
    from cognitrix.providers import harness

    return {
        'version': settings.version,
        'addresses': addresses.view(),
        'desktop': _desktop(),
        'data_folder': str(settings.workdir),
        'working_folder': str(settings.tools_root),
        'database': settings.db_type,
        'coding_agents': list(coding_agents.installed()),
        'harnesses': list(harness.installed()),
        'task_queue': 'filesystem' if celery_worker.USE_FILESYSTEM_BROKER else 'redis',
        'worker_running': celery_worker.local_worker_running()
        if celery_worker.USE_FILESYSTEM_BROKER else None,
        'worker_log': str(celery_worker.WORKER_LOGFILE)
        if celery_worker.USE_FILESYSTEM_BROKER else None,
    }


async def get_health_status(user_id: str) -> dict[str, Any]:
    from cognitrix import health

    user = await user_or_stub(user_id)
    return redact_secrets(await health.get_status(user))


async def run_health_checks(
    user_id: str,
    *,
    only: str | None = None,
    full: bool = False,
) -> dict[str, Any]:
    from cognitrix import health

    user = await user_or_stub(user_id)
    only_clean = (only or '').strip()[:200] or None
    return redact_secrets(await health.run(user, only_clean, full=bool(full)))


async def read_health_nightly_state(user_id: str) -> dict[str, Any]:
    from cognitrix import health

    state = health.saved(str(user_id))
    return {'nightly': bool(state.get('nightly'))}


async def set_health_nightly(
    user_id: str,
    enabled: bool,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    from cognitrix import health

    user = await user_or_stub(user_id)
    before = await read_health_nightly_state(user_id)
    health.set_nightly(user, bool(enabled))
    after = await read_health_nightly_state(user_id)
    status = redact_secrets(await health.get_status(user))
    return status, before, after


async def restore_health_nightly(user_id: str, before: dict[str, Any]) -> None:
    from cognitrix import health

    user = await user_or_stub(user_id)
    health.set_nightly(user, bool(before.get('nightly')))


async def query_audit_log(
    user_id: str,
    *,
    is_admin: bool,
    person: str = '',
    agent: str = '',
    kind: str = '',
    outcome: str = '',
    q: str = '',
    before: str = '',
    limit: int = 100,
) -> dict[str, Any]:
    """Query the audit log. Members strictly see their own rows ONLY; Admins can filter all."""
    from cognitrix import audit
    from cognitrix.models import User

    capped_limit = max(1, min(int(limit or 100), 500))
    clean_kind = str(kind or '').strip()
    if clean_kind not in audit.KINDS:
        clean_kind = ''

    # Non-admins are ALWAYS strictly scoped to their own user_id regardless of ``person``.
    scoped_user_id: str | None = (str(person or '').strip() or None) if is_admin else str(user_id)
    result = await audit.page(
        user_id=scoped_user_id,
        agent_id=str(agent or '').strip()[:200],
        kind=clean_kind,
        outcome=str(outcome or '').strip()[:40],
        text=str(q or '').strip()[:200],
        before=str(before or '').strip()[:10],
        limit=capped_limit,
    )
    result['admin'] = bool(is_admin)
    if is_admin:
        try:
            users = await User.all() or []
            result['people'] = [
                {'id': str(u.id), 'name': u.name, 'email': u.email}
                for u in sorted(users, key=lambda u: str(u.name or u.email).lower())
            ]
        except Exception:
            result['people'] = []
    return redact_secrets(result)


def _translate_arena_error(exc: Exception) -> ServiceError:
    from cognitrix.arena import service as arena_service

    if isinstance(exc, arena_service.ArenaError):
        status = 404 if exc.code.endswith('_not_found') else 400
        return ServiceError(exc.code, exc.message, status=status)
    return ServiceError('arena_error', str(exc), 400)


async def arena_options(user_id: str) -> dict[str, Any]:
    from cognitrix.arena import service as arena_service

    return await arena_service.options(user_id)


async def arena_list(user_id: str, *, limit: int = 50) -> dict[str, Any]:
    from cognitrix.arena import service as arena_service

    capped = max(1, min(int(limit or 50), 200))
    matches = await arena_service.matches_of(user_id)
    return {'matches': [arena_service.match_summary(m) for m in matches[:capped]]}


async def arena_get(user_id: str, match_id: str) -> dict[str, Any]:
    from cognitrix.arena import service as arena_service

    match = await arena_service.get_match(user_id, str(match_id or '').strip())
    if match is None:
        raise ServiceError('match_not_found', 'Match not found.', 404)
    return arena_service.public_match(match)


async def arena_start(
    user_id: str,
    *,
    prompt: str,
    contenders: list[dict[str, Any]],
    kind: str = 'chat',
    blind: bool = True,
    judge: str = 'off',
    category: str = '',
    folder: str = '',
    test_command: str = '',
    title: str = '',
) -> dict[str, Any]:
    from cognitrix.arena import service as arena_service

    try:
        match = await arena_service.start_match(
            user_id,
            prompt=prompt,
            contenders=list(contenders or [])[:8],
            kind=kind,
            blind=blind,
            judge=judge,
            category=category,
            folder=folder,
            test_command=test_command,
            title=title,
        )
    except Exception as exc:
        raise _translate_arena_error(exc) from None
    fresh = await arena_service.get_match(user_id, str(match.id)) or match
    return arena_service.public_match(fresh)


async def arena_follow_up(user_id: str, match_id: str, text: str) -> dict[str, Any]:
    from cognitrix.arena import service as arena_service

    try:
        await arena_service.follow_up(user_id, str(match_id or '').strip(), text)
    except Exception as exc:
        raise _translate_arena_error(exc) from None
    return await arena_get(user_id, match_id)


async def read_arena_vote_state(user_id: str, match_id: str, round_index: int) -> dict[str, Any]:
    from cognitrix.arena import service as arena_service

    match = await arena_service.get_match(user_id, str(match_id or '').strip())
    if match is None:
        return {'match_id': str(match_id), 'round': int(round_index), 'missing': True}
    rounds = match.round_list()
    if not 0 <= int(round_index) < len(rounds):
        return {'match_id': str(match.id), 'round': int(round_index), 'missing': True}
    return {
        'match_id': str(match.id),
        'round': int(round_index),
        'vote': str(rounds[int(round_index)].get('vote') or ''),
    }


async def arena_vote(
    user_id: str,
    match_id: str,
    round_index: int,
    choice: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    from cognitrix.arena import service as arena_service

    mid = str(match_id or '').strip()
    before = await read_arena_vote_state(user_id, mid, int(round_index))
    try:
        await arena_service.vote(user_id, mid, int(round_index), choice)
    except Exception as exc:
        raise _translate_arena_error(exc) from None
    after = await read_arena_vote_state(user_id, mid, int(round_index))
    view = await arena_get(user_id, mid)
    return view, before, after


async def restore_arena_vote(user_id: str, before: dict[str, Any]) -> None:
    from cognitrix.arena import service as arena_service

    mid = str(before.get('match_id') or '').strip()
    if not mid:
        return
    round_index = int(before.get('round', 0))
    previous_vote = str(before.get('vote') or '')
    await arena_service.vote(user_id, mid, round_index, previous_vote)


async def arena_judge(user_id: str, match_id: str, round_index: int) -> dict[str, Any]:
    from cognitrix.arena import service as arena_service

    mid = str(match_id or '').strip()
    try:
        await arena_service.request_judge(user_id, mid, int(round_index))
    except Exception as exc:
        raise _translate_arena_error(exc) from None
    return await arena_get(user_id, mid)


async def arena_stop(user_id: str, match_id: str) -> dict[str, Any]:
    from cognitrix.arena import service as arena_service

    mid = str(match_id or '').strip()
    try:
        await arena_service.stop(user_id, mid)
    except Exception as exc:
        raise _translate_arena_error(exc) from None
    return await arena_get(user_id, mid)


async def tailscale_status(user_id: str, *, is_admin: bool) -> dict[str, Any]:
    """Read Tailscale status (non-admins see redacted URLs/details)."""
    from cognitrix import app_settings, tailscale
    from cognitrix.tailscale import service as ts_service

    snapshot = await asyncio.to_thread(ts_service.snapshot)
    answer: dict[str, Any] = {
        **snapshot,
        'can_edit': bool(is_admin),
        'listen_local': app_settings.get_bool('COGNITRIX_LISTEN_LOCAL', False),
        'signin': app_settings.get_bool('COGNITRIX_TAILSCALE_SIGNIN', False),
    }
    if is_admin:
        from cognitrix.tailscale import computers

        answer['computers'] = computers.view()
        answer['devices'] = tailscale.devices_choice()
    else:
        answer['login_url'] = ''
        for part in ('private', 'public'):
            if isinstance(answer.get(part), dict):
                answer[part] = {**answer[part], 'needs_url': '', 'detail': ''}
    return redact_secrets(answer)


async def tailscale_check(user_id: str, *, is_admin: bool) -> dict[str, Any]:
    """Run Tailscale connectivity check (Admin-only)."""
    from cognitrix.tailscale import service as ts_service

    if not is_admin:
        raise ServiceError('admin_required', 'Only an admin can run Tailscale checks.', 403)
    return redact_secrets(await asyncio.to_thread(ts_service.check))


_TAILSCALE_SECRET_FIELDS = frozenset({
    'oauth_secret',
    'auth_key',
    'cognitrix_tailscale_oauth_secret',
    'client_secret',
    'secret',
    'token',
})


async def tailscale_configure(
    user_id: str,
    *,
    is_admin: bool,
    fields: dict[str, Any],
) -> dict[str, Any]:
    """Configure non-secret Tailscale settings (Admin-only; rejects ``oauth_secret`` / ``auth_key``)."""
    from cognitrix import app_settings, audit, tailscale
    from cognitrix.tailscale import service as ts_service

    if not is_admin:
        raise ServiceError('admin_required', 'Only an admin can change Tailscale settings.', 403)

    for key, val in (fields or {}).items():
        low = str(key or '').strip().lower()
        if low in _TAILSCALE_SECRET_FIELDS and val is not None:
            raise ServiceError(
                'secret_rejected',
                'Tailscale OAuth secrets and auth keys cannot be passed through this tool. '
                'Use the Tailscale auth card instead.',
                400,
            )

    values: dict[str, Any] = {}
    if fields.get('enabled') is not None:
        values['COGNITRIX_TAILSCALE'] = bool(fields['enabled'])
    if fields.get('hostname') is not None:
        hostname = str(fields['hostname']).strip()
        if len(hostname) > 63:
            raise ServiceError('invalid_hostname', 'Hostname must be at most 63 characters.', 400)
        values['COGNITRIX_TAILSCALE_HOSTNAME'] = hostname
    if fields.get('private') is not None:
        values['COGNITRIX_TAILSCALE_SERVE'] = bool(fields['private'])
    if fields.get('private_port') is not None:
        port = int(fields['private_port'])
        if not 1 <= port <= 65535:
            raise ServiceError('invalid_port', 'private_port must be between 1 and 65535.', 400)
        values['COGNITRIX_TAILSCALE_SERVE_PORT'] = port
    if fields.get('public') is not None:
        values['COGNITRIX_TAILSCALE_FUNNEL'] = bool(fields['public'])
    if fields.get('public_port') is not None:
        pport = int(fields['public_port'])
        if pport not in tailscale.FUNNEL_PORTS:
            raise ServiceError(
                'invalid_port',
                'Tailscale only offers public addresses on ports 443, 8443 and 10000.',
                400,
            )
        values['COGNITRIX_TAILSCALE_FUNNEL_PORT'] = str(pport)
    if fields.get('allow') is not None:
        raw_allow = fields['allow']
        picked = [a for a in tailscale.ALLOW_CHOICES if a in {str(x).strip().lower() for x in raw_allow}]
        values['COGNITRIX_TAILSCALE_FUNNEL_ALLOW'] = '\n'.join(picked or [tailscale.ALLOW_WEBHOOKS])
    if fields.get('listen_local') is not None:
        values['COGNITRIX_LISTEN_LOCAL'] = bool(fields['listen_local'])
    if fields.get('signin') is not None:
        values['COGNITRIX_TAILSCALE_SIGNIN'] = bool(fields['signin'])
    if fields.get('sandbox') is not None:
        sb = str(fields['sandbox']).strip().lower()
        if sb not in (tailscale.NOBODY, tailscale.ADMINS, tailscale.EVERYONE):
            raise ServiceError('invalid_sandbox', 'Pick nobody, admins or everyone.', 400)
        values['COGNITRIX_TAILSCALE_SANDBOX'] = sb
    if fields.get('sandbox_tag') is not None:
        values['COGNITRIX_TAILSCALE_SANDBOX_TAG'] = str(fields['sandbox_tag']).strip()[:80]
    if fields.get('oauth_id') is not None:
        values['COGNITRIX_TAILSCALE_OAUTH_ID'] = str(fields['oauth_id']).strip()[:200]
    if fields.get('devices') is not None:
        dev = str(fields['devices']).strip().lower()
        if dev not in (tailscale.OFF, tailscale.ADMINS, tailscale.EVERYONE):
            raise ServiceError('invalid_devices', 'Pick off, admins or everyone.', 400)
        values['COGNITRIX_TAILSCALE_DEVICES'] = dev

    if not values:
        raise ServiceError('no_changes', 'Provide at least one non-secret Tailscale field to update.', 400)

    try:
        await asyncio.to_thread(app_settings.set_many, values)
    except ValueError as exc:
        raise ServiceError('invalid_tailscale', str(exc), 400) from None

    if any(fields.get(k) is not None for k in ('enabled', 'sandbox', 'sandbox_tag', 'oauth_id')):
        try:
            from cognitrix.computer.sandbox.client import forget_fly_manager
            from cognitrix.tailscale import api as tailscale_api_client

            tailscale_api_client.forget_token()
            forget_fly_manager()
        except Exception:
            logger.debug('Could not reset tailscale caches', exc_info=True)

    try:
        await asyncio.to_thread(ts_service.reconcile)
    except Exception:
        logger.debug('Tailscale reconcile skipped or failed', exc_info=True)

    audit.record(
        'settings',
        'Changed Tailscale settings',
        user_id=str(user_id),
        detail=', '.join(sorted(values.keys()))[:400],
        outcome='ok',
    )
    return await tailscale_status(user_id, is_admin=True)


async def revoke_device_session(user_id: str, session_id: str, *, actor: str = '') -> dict[str, Any]:
    """Sign out one of the user's signed-in device sessions by ``sid``."""
    from cognitrix import audit, signins
    from cognitrix.models.sign_in import SignIn

    sid = str(session_id or '').strip()
    if not sid:
        raise ServiceError('missing_session_id', 'session_id is required.', 400)
    row = await SignIn.find_one({'sid': sid})
    if row is None or str(row.user_id) != str(user_id) or not await signins.end(str(user_id), sid):
        raise ServiceError('not_found', 'That device session is not signed in.', 404)
    audit.record(
        'settings',
        f'Signed out {row.name or sid}',
        user_id=str(user_id),
        actor=actor,
        target=sid,
        outcome='ok',
    )
    return {'revoked': True, 'session_id': sid, 'device_name': row.name or ''}


async def unpair_device(user_id: str, device_id: str, *, actor: str = '') -> dict[str, Any]:
    """Unpair a linked browser/PC or remove a device from the user's device group."""
    from cognitrix.computer.paired import store as paired_store
    from cognitrix.devices import service as devices_service

    did = str(device_id or '').strip()
    if not did:
        raise ServiceError('missing_device_id', 'device_id is required.', 400)

    try:
        device = await paired_store.unpair_device(user_id, did, actor=actor)
        if device is not None:
            return {'unpaired': True, 'device_id': str(device.id), 'name': device.name or ''}
    except paired_store.PairingError as exc:
        if exc.code != 'group_device':
            raise ServiceError(exc.code, exc.message, status=exc.status) from None

    # Fallback: device in the person's device group
    try:
        await devices_service.service().remove(user_id, did)
        return {'unpaired': True, 'device_id': did, 'kind': 'group_device'}
    except devices_service.DeviceError as exc:
        raise ServiceError('device_error', str(exc), status=exc.status) from None
    except ValueError as exc:
        raise ServiceError('invalid_device', str(exc), status=400) from None
