"""App self-control tool: ``Manage Connections``.

Inspect and manage connected apps, Composio integrations, MCP servers, chat
channels, saved credential host rules, and Tier 3 direct-to-server connect
cards without ever accepting or returning raw secrets.
"""
from __future__ import annotations

import json
import re
import uuid
from typing import Any

from cognitrix.app_control import services
from cognitrix.app_control.bus import emit_ui_action
from cognitrix.app_control.guard import (
    APP_CONTROL_RISK_CATEGORY,
    check_no_secrets,
    redact_secrets,
    require_admin,
    require_own_turn,
)
from cognitrix.app_control.models import InlineWidgetPayload, StageLink
from cognitrix.app_control.risk import is_tier0_read, is_tier2_action
from cognitrix.app_control.undo import AppControlUndo, record_undo, register_restorer
from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome, current_execution_context

TOOL_NAME = 'manage_connections'

_STAGE_APPS = StageLink(
    label='Connected apps',
    route='/settings/apps',
    stage={'kind': 'connections', 'subtab': 'apps'},
)
_STAGE_MCP = StageLink(
    label='MCP servers',
    route='/settings/apps',
    stage={'kind': 'connections', 'subtab': 'mcp'},
)
_STAGE_CHANNELS = StageLink(
    label='Chat apps',
    route='/settings/apps#chat-apps',
    stage={'kind': 'connections', 'subtab': 'channels'},
)
_STAGE_SIGNINS = StageLink(
    label='Saved sign-ins',
    route='/settings/apps',
    stage={'kind': 'connections', 'subtab': 'signins'},
)
_STAGE_DEVICES = StageLink(
    label='Devices',
    route='/settings/account#devices',
    stage={'kind': 'settings', 'section': 'account', 'anchor': 'devices'},
)

_FORBIDDEN_SECRET_KEYS = frozenset({
    'token',
    'bot_token',
    'app_token',
    'app_secret',
    'client_secret',
    'oauth_secret',
    'api_key',
    'apikey',
    'password',
    'passwd',
    'secret',
    'private_key',
    'auth_key',
    'value',
})

_WIDGET_SPECS: dict[str, dict[str, Any]] = {
    'oauth_connect': {
        'title': 'Connect app with OAuth',
        'subtitle': 'Sign in directly with the provider. Cognitrix stores tokens encrypted; agents never see them.',
        'endpoint': '/api/v1/mcp/apps/{target}/connect',
        'method': 'POST',
        'stage_link': _STAGE_APPS,
        'fields': [],
    },
    'app_token': {
        'title': 'Connect app with personal access token',
        'subtitle': 'Submitted directly from your browser to Cognitrix over an authenticated session.',
        'endpoint': '/api/v1/mcp/apps/{target}/token',
        'method': 'POST',
        'stage_link': _STAGE_APPS,
        'fields': [
            {'name': 'token', 'label': 'Access token', 'type': 'password', 'required': True, 'placeholder': 'ghp_...'},
        ],
    },
    'mcp_secret_headers': {
        'title': 'Save MCP server secret headers or environment',
        'subtitle': 'Secret header and env values go directly to Cognitrix and are never visible to agents.',
        'endpoint': '/api/v1/mcp/servers/{target}',
        'method': 'PATCH',
        'stage_link': _STAGE_MCP,
        'fields': [
            {'name': 'headers', 'label': 'Secret headers', 'type': 'secret_map', 'required': False},
            {'name': 'env', 'label': 'Secret environment variables', 'type': 'secret_map', 'required': False},
        ],
    },
    'channel_setup': {
        'title': 'Connect chat channel',
        'subtitle': 'Enter bot tokens or scan the pairing QR directly. Credentials never enter the chat.',
        'endpoint': '/api/v1/channels/{target}',
        'method': 'PUT',
        'stage_link': _STAGE_CHANNELS,
        'fields': [],
    },
    'credential_vault': {
        'title': 'Save sign-in to credential vault',
        'subtitle': 'Stored encrypted; agents reference it only by {{secret:name}} on allowed hosts.',
        'endpoint': '/api/v1/credentials',
        'method': 'POST',
        'stage_link': _STAGE_SIGNINS,
        'fields': [
            {'name': 'name', 'label': 'Credential name', 'type': 'text', 'required': True},
            {'name': 'allowed_hosts', 'label': 'Allowed hosts', 'type': 'hosts', 'required': True},
            {'name': 'value', 'label': 'Token / password', 'type': 'password', 'required': True},
        ],
    },
    'paired_device_qr': {
        'title': 'Pair a device via code or QR',
        'subtitle': 'Generates a short-lived one-time pairing code directly on this device.',
        'endpoint': '/api/v1/devices/pair-code',
        'method': 'POST',
        'stage_link': _STAGE_DEVICES,
        'fields': [],
    },
}


# ---------------------------------------------------------------------------
# Undo restorers & live readers
# ---------------------------------------------------------------------------


async def _read_app_options(record: AppControlUndo) -> dict[str, Any]:
    after = record.after_data()
    app_id = str((after if isinstance(after, dict) else {}).get('app_id') or record.target_ref or '')
    return await services.read_app_options_state(record.user_id, app_id)


async def _restore_app_options(record: AppControlUndo) -> dict[str, Any]:
    before = record.before_data()
    if isinstance(before, dict):
        await services.restore_app_options(record.user_id, before)
    return {'refresh_stores': ['connected_apps'], 'ui_actions': []}


async def _read_mcp_server(record: AppControlUndo) -> dict[str, Any]:
    after = record.after_data()
    keys = list(after.keys()) if isinstance(after, dict) else []
    server_id = str((after if isinstance(after, dict) else {}).get('server_id') or record.target_ref or '')
    return await services.read_mcp_server_state(server_id, keys)


async def _restore_mcp_server(record: AppControlUndo) -> dict[str, Any]:
    before = record.before_data()
    server_id = str((before if isinstance(before, dict) else {}).get('server_id') or record.target_ref or '')
    if server_id and isinstance(before, dict):
        await services.restore_mcp_server(server_id, before)
    return {'refresh_stores': ['connected_apps'], 'ui_actions': []}


async def _read_channel_config(record: AppControlUndo) -> dict[str, Any]:
    before = record.before_data()
    after = record.after_data()
    kind = str((after if isinstance(after, dict) else {}).get('kind') or record.target_ref or '')
    include_session = (
        (isinstance(before, dict) and 'session_id' in before)
        or (isinstance(after, dict) and 'session_id' in after)
    )
    return await services.read_channel_config_state(
        record.user_id,
        kind,
        include_session=include_session,
    )


async def _restore_channel_config(record: AppControlUndo) -> dict[str, Any]:
    before = record.before_data()
    kind = str((before if isinstance(before, dict) else {}).get('kind') or record.target_ref or '')
    if kind and isinstance(before, dict):
        await services.restore_channel_config(record.user_id, kind, before)
    return {'refresh_stores': ['channels'], 'ui_actions': []}


def register_restorers() -> None:
    """Register all connection domain undo restorers and live drift readers."""
    register_restorer('app_options', _restore_app_options, reader=_read_app_options)
    register_restorer('mcp_server', _restore_mcp_server, reader=_read_mcp_server)
    register_restorer('channel_config', _restore_channel_config, reader=_read_channel_config)


register_restorers()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _has_forbidden_secret_keys(config: dict[str, Any] | None) -> str | None:
    if not isinstance(config, dict):
        return None
    for key, val in config.items():
        low = str(key or '').strip().lower()
        if low in _FORBIDDEN_SECRET_KEYS and val not in (None, ''):
            return (
                f'Secret field "{key}" cannot be passed to Manage Connections. '
                'Use summon_connect_widget instead.'
            )
    return None


def _json_summary(data: Any) -> str:
    return json.dumps(redact_secrets(data), ensure_ascii=False, default=str)


def _merge_field(explicit: Any, cfg: dict[str, Any] | None, key: str) -> Any:
    if explicit is not None:
        return explicit
    if isinstance(cfg, dict) and key in cfg:
        return cfg[key]
    return None


_SAFE_WIDGET_TARGET_RE = re.compile(r'^[A-Za-z0-9_.-]{1,80}\Z')


def _validate_widget_target(target: str) -> str:
    raw = '' if target is None else str(target)
    if raw == '':
        return ''
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError('Widget target must not contain control characters.')
    cleaned = raw.strip()
    if (
        not cleaned
        or cleaned in ('.', '..')
        or '..' in cleaned
        or '/' in cleaned
        or '\\' in cleaned
        or not _SAFE_WIDGET_TARGET_RE.match(cleaned)
    ):
        raise ValueError(
            'Widget target must be 1-80 characters of letters, digits, ".", "_", or "-" without path traversal.'
        )
    return cleaned


_CHANNEL_SETUP_FIELDS: dict[str, list[dict[str, Any]]] = {
    'telegram': [
        {'name': 'bot_token', 'label': 'Bot token', 'type': 'password', 'required': True, 'placeholder': '123456:ABC-...'},
    ],
    'discord': [
        {'name': 'bot_token', 'label': 'Bot token', 'type': 'password', 'required': True},
    ],
    'slack': [
        {'name': 'bot_token', 'label': 'Bot token (xoxb-...)', 'type': 'password', 'required': True, 'placeholder': 'xoxb-...'},
        {'name': 'app_token', 'label': 'App-level token (xapp-...)', 'type': 'password', 'required': True, 'placeholder': 'xapp-...'},
    ],
    'teams': [
        {'name': 'app_id', 'label': 'Microsoft App ID', 'type': 'text', 'required': True},
        {'name': 'bot_token', 'label': 'Client secret', 'type': 'password', 'required': True},
        {'name': 'tenant_id', 'label': 'Tenant ID', 'type': 'text', 'required': True},
    ],
    'whatsapp': [
        {'name': 'app_id', 'label': 'Phone number ID', 'type': 'text', 'required': True},
        {'name': 'bot_token', 'label': 'Access token', 'type': 'password', 'required': True},
        {'name': 'app_secret', 'label': 'Meta App secret', 'type': 'password', 'required': True},
    ],
    'sms': [
        {'name': 'app_id', 'label': 'Twilio Account SID', 'type': 'text', 'required': True, 'placeholder': 'AC...'},
        {'name': 'bot_token', 'label': 'Twilio Auth Token', 'type': 'password', 'required': True},
        {'name': 'phone_number', 'label': 'Twilio phone number', 'type': 'text', 'required': True, 'placeholder': '+15550102000'},
    ],
}


def _build_connect_widget(widget_kind: str, *, target: str = '', note: str = '') -> dict[str, Any]:
    spec = _WIDGET_SPECS[widget_kind]
    safe_target = _validate_widget_target(target)
    fields: list[dict[str, Any]] = spec['fields']
    title = spec['title']
    if widget_kind == 'channel_setup':
        ch_kind = safe_target.lower()
        if ch_kind not in _CHANNEL_SETUP_FIELDS:
            allowed = ', '.join(sorted(_CHANNEL_SETUP_FIELDS))
            raise ValueError(f'channel_setup requires channel to be one of: {allowed}.')
        safe_target = ch_kind
        fields = _CHANNEL_SETUP_FIELDS[ch_kind]
        title = f'Connect {ch_kind} channel'
    if '{target}' in spec['endpoint'] and not safe_target:
        if widget_kind == 'mcp_secret_headers':
            raise ValueError('mcp_secret_headers requires an existing server_id target.')
        raise ValueError(f'{widget_kind} requires a target (e.g. app_id).')
    endpoint = spec['endpoint'].format(target=safe_target)
    if not endpoint.startswith('/api/v1/') or '..' in endpoint or '//' in endpoint:
        raise ValueError('Widget endpoint failed safety validation.')
    wid = f'wgt_{uuid.uuid4().hex[:12]}'
    payload = InlineWidgetPayload(
        id=wid,
        widget_id=wid,
        kind='auth_secret_card',
        title=title,
        subtitle=spec['subtitle'],
        tier=3,
        can_edit=True,
        stage_link=spec['stage_link'],
        data={
            'card_kind': widget_kind,
            'handoff_kind': widget_kind,
            'target': safe_target,
            'endpoint': endpoint,
            'method': spec['method'],
            'direct_to_server': True,
            'direct_only': True,
            'fields': fields,
            'note': str(note or '').strip()[:300],
        },
    )
    return payload.model_dump()


# ---------------------------------------------------------------------------
# Tool definition
# ---------------------------------------------------------------------------


@tool(
    category=APP_CONTROL_RISK_CATEGORY,
    retryable=False,
    max_attempts=1,
    supported_interfaces=['web', 'ws'],
)
async def manage_connections(
    action: str,
    kind: str = '',
    app_id: str = '',
    server_id: str = '',
    channel: str = '',
    credential: str = '',
    name: str = '',
    description: str | None = None,
    transport: str | None = None,
    url: str | None = None,
    command: str | None = None,
    args: list[str] | None = None,
    cwd: str | None = None,
    headers: dict[str, str] | None = None,
    env: dict[str, str] | None = None,
    timeout: int | None = None,
    tool_timeout: int | None = None,
    restart: bool | None = None,
    enabled: bool | None = None,
    access: str | None = None,
    shared: bool = False,
    options: list[str] | None = None,
    agent_id: str | None = None,
    send_alerts: bool | None = None,
    send_approvals: bool | None = None,
    answer_others: bool | None = None,
    allowed_hosts: list[str] | None = None,
    hosts: list[str] | None = None,
    use_in_browser: bool | None = None,
    config: dict[str, Any] | None = None,
    *,
    token: str | None = None,
    bot_token: str | None = None,
    app_token: str | None = None,
    app_secret: str | None = None,
    password: str | None = None,
) -> ToolOutcome:
    """Inspect and manage connected apps, MCP servers, chat channels, and saved credential host rules.

    Actions:
    - Tier 0 (read): "list_connections" (kind: all|apps|composio|mcp|channels), "test_app", "test_mcp_server".
    - Tier 1 (apply + undo): "set_app_options", "update_mcp_server" (non-endpoint/non-widening fields),
      "test_channel", "update_channel_config" (enabled/agent_id/send_alerts/send_approvals).
    - Tier 2 (device-bound approval): "disconnect_app", "add_mcp_server" (stdio/shared Admin-only),
      "update_mcp_server" (widening access='allow' or endpoint/transport/headers/env),
      "remove_mcp_server", "update_channel_config" (answer_others=True), "relink_channel",
      "disconnect_channel", "modify_credential_hosts".
    - Tier 3 (direct-to-server card, zero secrets): "summon_connect_widget"
      (kind: oauth_connect|app_token|mcp_secret_headers|channel_setup|credential_vault|paired_device_qr).
    """
    raw_params: dict[str, Any] = {
        'action': action,
        'kind': kind,
        'app_id': app_id,
        'server_id': server_id,
        'channel': channel,
        'credential': credential,
        'name': name,
        'description': description,
        'transport': transport,
        'url': url,
        'command': command,
        'args': args,
        'cwd': cwd,
        'headers': headers,
        'env': env,
        'timeout': timeout,
        'tool_timeout': tool_timeout,
        'restart': restart,
        'enabled': enabled,
        'access': access,
        'shared': shared,
        'options': options,
        'agent_id': agent_id,
        'send_alerts': send_alerts,
        'send_approvals': send_approvals,
        'answer_others': answer_others,
        'allowed_hosts': allowed_hosts,
        'hosts': hosts,
        'use_in_browser': use_in_browser,
        'config': config,
    }

    # 1. Secret guard first (never echoes matched secrets).
    for _secret_param_name, _secret_param_val in (
        ('token', token),
        ('bot_token', bot_token),
        ('app_token', app_token),
        ('app_secret', app_secret),
        ('password', password),
    ):
        if _secret_param_val not in (None, ''):
            return ToolOutcome.failure(
                'secret_rejected',
                f'Secret field "{_secret_param_name}" cannot be passed to Manage Connections. '
                'Use summon_connect_widget instead.',
                denied=True,
            )

    secret_err = check_no_secrets(raw_params)
    if secret_err is not None:
        return ToolOutcome.failure('secret_rejected', secret_err, denied=True)

    forbidden_key_err = _has_forbidden_secret_keys(config)
    if forbidden_key_err is not None:
        return ToolOutcome.failure('secret_rejected', forbidden_key_err, denied=True)

    act = str(action or '').strip().lower()
    if not act:
        return ToolOutcome.failure('missing_action', 'action is required.')

    # 2. Caller-origin guard.
    refusal = require_own_turn(
        act,
        tool_name=TOOL_NAME,
        read_only=is_tier0_read(TOOL_NAME, raw_params),
        params=raw_params,
    )
    if refusal is not None:
        return ToolOutcome.failure('origin_denied', refusal, denied=True)

    ctx = current_execution_context()
    user_id = str(ctx.user_id or '').strip()
    session_id = str(ctx.session_id or '')

    try:
        # ---- Tier 0 Reads ----
        if act == 'list_connections':
            is_admin, _ = await require_admin(user_id)
            data = await services.list_connections(user_id, is_admin=is_admin, kind=kind)
            return ToolOutcome.success(_json_summary(data))

        if act == 'test_app':
            result = await services.test_app(user_id, app_id or server_id or name)
            return ToolOutcome.success(_json_summary(result))

        if act == 'test_mcp_server':
            is_admin, _ = await require_admin(user_id)
            result = await services.test_mcp_server(user_id, server_id or name, is_admin=is_admin)
            return ToolOutcome.success(_json_summary(result))

        # ---- Tier 1 (+ Undo) & Conditional Tier 2 ----
        if act == 'set_app_options':
            target_app = app_id or name
            if options is None:
                return ToolOutcome.failure('missing_options', 'options list is required.')
            conn, before, after = await services.set_app_options(user_id, target_app, list(options))
            record = await record_undo(
                user_id=user_id,
                session_id=session_id,
                tool_name=TOOL_NAME,
                action=act,
                target_kind='app_options',
                target_ref=str(after.get('app_id') or target_app),
                label=f'Updated {after.get("app_id") or target_app} options',
                before=before,
                after=after,
                stage_link=_STAGE_APPS,
                requires_admin=False,
            )
            notice = record.to_notice(
                category='setting',
                detail=f'Options: {", ".join(after.get("options") or []) or "none"}',
            )
            await emit_ui_action(
                'refresh_store',
                {'stores': ['connected_apps']},
                undo_id=notice['undo_id'],
                ephemeral=False,
            )
            return ToolOutcome.success(_json_summary(conn), undo=notice, notices=[notice])

        if act == 'disconnect_app':
            result = await services.disconnect_app(user_id, app_id or server_id or name)
            await emit_ui_action('refresh_store', {'stores': ['connected_apps']}, ephemeral=False)
            return ToolOutcome.success(_json_summary(result))

        if act == 'add_mcp_server':
            eff_transport = str(_merge_field(transport, config, 'transport') or 'http').strip().lower()
            eff_shared = bool(shared or (isinstance(config, dict) and config.get('shared')))
            is_admin, admin_err = await require_admin(user_id)
            if (eff_transport == 'stdio' or eff_shared) and not is_admin:
                return ToolOutcome.failure(
                    'admin_required',
                    admin_err or 'Only an admin can add stdio or shared MCP servers.',
                    denied=True,
                )
            eff_headers = _merge_field(headers, config, 'headers')
            eff_env = _merge_field(env, config, 'env')
            services.reject_raw_secret_mapping(eff_headers, 'headers')
            services.reject_raw_secret_mapping(eff_env, 'env')

            eff_timeout = _merge_field(timeout, config, 'timeout')
            eff_restart = _merge_field(restart, config, 'restart')
            eff_enabled = _merge_field(enabled, config, 'enabled')
            created = await services.add_mcp_server(
                user_id,
                is_admin=is_admin,
                name=str(_merge_field(name or None, config, 'name') or ''),
                transport=eff_transport,
                url=_merge_field(url, config, 'url'),
                command=_merge_field(command, config, 'command'),
                args=_merge_field(args, config, 'args'),
                cwd=_merge_field(cwd, config, 'cwd'),
                description=str(_merge_field(description, config, 'description') or ''),
                headers=eff_headers,
                env=eff_env,
                timeout=30 if eff_timeout is None else int(eff_timeout),
                tool_timeout=_merge_field(tool_timeout, config, 'tool_timeout'),
                restart=True if eff_restart is None else bool(eff_restart),
                enabled=True if eff_enabled is None else bool(eff_enabled),
                shared=eff_shared,
            )
            await emit_ui_action('refresh_store', {'stores': ['connected_apps']}, ephemeral=False)
            return ToolOutcome.success(_json_summary(created))

        if act == 'update_mcp_server':
            is_admin, _ = await require_admin(user_id)
            eff_headers = _merge_field(headers, config, 'headers')
            eff_env = _merge_field(env, config, 'env')
            services.reject_raw_secret_mapping(eff_headers, 'headers')
            services.reject_raw_secret_mapping(eff_env, 'env')

            target_ref = server_id or (str(config.get('server_id') or '') if isinstance(config, dict) else '') or name
            eff_name = (
                name if (server_id and name)
                else (config.get('name') if isinstance(config, dict) and 'name' in config else None)
            )
            eff_tool_timeout_set = (tool_timeout is not None) or (
                isinstance(config, dict) and 'tool_timeout' in config
            )
            updated, before, after, is_undoable, req_admin = await services.update_mcp_server(
                user_id,
                target_ref,
                is_admin=is_admin,
                name=eff_name,
                transport=_merge_field(transport, config, 'transport'),
                description=_merge_field(description, config, 'description'),
                url=_merge_field(url, config, 'url'),
                headers=eff_headers,
                command=_merge_field(command, config, 'command'),
                args=_merge_field(args, config, 'args'),
                env=eff_env,
                timeout=_merge_field(timeout, config, 'timeout'),
                cwd=_merge_field(cwd, config, 'cwd'),
                tool_timeout=_merge_field(tool_timeout, config, 'tool_timeout'),
                tool_timeout_set=eff_tool_timeout_set,
                restart=_merge_field(restart, config, 'restart'),
                enabled=_merge_field(enabled, config, 'enabled'),
                access=_merge_field(access, config, 'access'),
            )
            if is_undoable:
                record = await record_undo(
                    user_id=user_id,
                    session_id=session_id,
                    tool_name=TOOL_NAME,
                    action=act,
                    target_kind='mcp_server',
                    target_ref=str(updated.get('id') or target_ref),
                    label=f'Updated MCP server {updated.get("name") or target_ref}',
                    before=before,
                    after=after,
                    stage_link=_STAGE_MCP,
                    requires_admin=req_admin,
                )
                notice = record.to_notice(
                    category='setting',
                    detail=f'Server: {updated.get("name")}',
                )
                await emit_ui_action(
                    'refresh_store',
                    {'stores': ['connected_apps']},
                    undo_id=notice['undo_id'],
                    ephemeral=False,
                )
                return ToolOutcome.success(_json_summary(updated), undo=notice, notices=[notice])

            await emit_ui_action('refresh_store', {'stores': ['connected_apps']}, ephemeral=False)
            return ToolOutcome.success(_json_summary(updated))

        if act == 'remove_mcp_server':
            is_admin, _ = await require_admin(user_id)
            result = await services.remove_mcp_server(user_id, server_id or name, is_admin=is_admin)
            await emit_ui_action('refresh_store', {'stores': ['connected_apps']}, ephemeral=False)
            return ToolOutcome.success(_json_summary(result))

        if act == 'test_channel':
            ch_kind = channel or kind
            result = await services.test_channel(user_id, ch_kind)
            return ToolOutcome.success(_json_summary(result))

        if act == 'update_channel_config':
            ch_kind = channel or kind
            eff_enabled = _merge_field(enabled, config, 'enabled')
            eff_agent = _merge_field(agent_id, config, 'agent_id')
            eff_alerts = _merge_field(send_alerts, config, 'send_alerts')
            eff_approvals = _merge_field(send_approvals, config, 'send_approvals')
            eff_answer_others = _merge_field(answer_others, config, 'answer_others')

            updated, before, after = await services.update_channel_config(
                user_id,
                ch_kind,
                enabled=eff_enabled,
                agent_id=eff_agent,
                send_alerts=eff_alerts,
                send_approvals=eff_approvals,
                answer_others=eff_answer_others,
            )
            if is_tier2_action(TOOL_NAME, raw_params):
                await emit_ui_action('refresh_store', {'stores': ['channels']}, ephemeral=False)
                return ToolOutcome.success(_json_summary(updated))

            record = await record_undo(
                user_id=user_id,
                session_id=session_id,
                tool_name=TOOL_NAME,
                action=act,
                target_kind='channel_config',
                target_ref=str(updated.get('kind') or ch_kind),
                label=f'Updated {updated.get("kind") or ch_kind} channel settings',
                before=before,
                after=after,
                stage_link=_STAGE_CHANNELS,
                requires_admin=False,
            )
            notice = record.to_notice(
                category='setting',
                detail=f'Channel: {updated.get("kind")}',
            )
            await emit_ui_action(
                'refresh_store',
                {'stores': ['channels']},
                undo_id=notice['undo_id'],
                ephemeral=False,
            )
            return ToolOutcome.success(_json_summary(updated), undo=notice, notices=[notice])

        if act == 'relink_channel':
            ch_kind = channel or kind
            result = await services.relink_channel(user_id, ch_kind)
            await emit_ui_action('refresh_store', {'stores': ['channels']}, ephemeral=False)
            return ToolOutcome.success(_json_summary(result))

        if act == 'disconnect_channel':
            ch_kind = channel or kind
            result = await services.disconnect_channel(user_id, ch_kind)
            await emit_ui_action('refresh_store', {'stores': ['channels']}, ephemeral=False)
            return ToolOutcome.success(_json_summary(result))

        if act == 'modify_credential_hosts':
            cred_ref = credential or name
            eff_hosts = allowed_hosts if allowed_hosts is not None else hosts
            if eff_hosts is None:
                return ToolOutcome.failure('missing_hosts', 'allowed_hosts (or hosts) list is required.')
            result = await services.modify_credential_hosts(
                user_id,
                cred_ref,
                allowed_hosts=list(eff_hosts),
                use_in_browser=use_in_browser,
            )
            await emit_ui_action('refresh_store', {'stores': ['credentials']}, ephemeral=False)
            return ToolOutcome.success(_json_summary(result))

        # ---- Tier 3 Direct-to-Server Widget Handoffs ----
        if act == 'summon_connect_widget':
            widget_kind = str(kind or '').strip().lower()
            if widget_kind not in _WIDGET_SPECS:
                allowed = ', '.join(sorted(_WIDGET_SPECS))
                return ToolOutcome.failure(
                    'invalid_widget_kind',
                    f'kind must be one of: {allowed}.',
                )
            target = (
                (channel or name or app_id or server_id or credential)
                if widget_kind == 'channel_setup'
                else (server_id or app_id or name or channel or credential)
                if widget_kind == 'mcp_secret_headers'
                else (app_id or server_id or channel or credential or name)
            )
            if widget_kind == 'mcp_secret_headers':
                if not str(target or '').strip():
                    return ToolOutcome.failure(
                        'invalid_target',
                        'mcp_secret_headers requires an existing server_id target.',
                    )
                from cognitrix.mcp import registry

                config = await registry.resolve(str(target).strip(), user_id)
                if config is None or not getattr(config, 'id', None):
                    return ToolOutcome.failure(
                        'not_found',
                        f"MCP server '{str(target).strip()}' was not found. Add the server first before setting secret headers.",
                    )
                is_admin, _ = await require_admin(user_id)
                if not services._can_edit_mcp(config, user_id, is_admin):
                    return ToolOutcome.failure(
                        'forbidden',
                        'You do not have permission to edit secret headers for this MCP server.',
                        denied=True,
                    )
                target = str(config.id)
            try:
                widget = _build_connect_widget(widget_kind, target=target, note=description or '')
            except ValueError as exc:
                return ToolOutcome.failure('invalid_target', str(exc))
            return ToolOutcome.success(
                f'Opened direct-to-server card ({widget_kind}) for the user to complete securely.',
                widget=widget,
                widgets=[widget],
            )

        return ToolOutcome.failure('unknown_action', f'Unknown Manage Connections action "{act}".')
    except services.ServiceError as exc:
        return ToolOutcome.failure(
            exc.code,
            exc.message,
            denied=(exc.status == 403 or exc.code == 'secret_rejected'),
        )
