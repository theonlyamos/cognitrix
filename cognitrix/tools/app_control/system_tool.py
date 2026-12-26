"""App self-control tool: ``Manage System``.

Inspect engine status, run health checks, toggle nightly checks, query the
audit log (strictly scoped to own rows for members, all/filtered for Admins),
drive Arena matches, inspect/configure non-secret Tailscale settings, revoke
device sessions, unpair devices, and summon Tier 3 auth/pairing widgets.
"""
from __future__ import annotations

import json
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
from cognitrix.app_control.risk import is_tier0_read
from cognitrix.app_control.undo import AppControlUndo, record_undo, register_restorer
from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome, current_execution_context

TOOL_NAME = 'manage_system'

_STAGE_HEALTH = StageLink(
    label='Health',
    route='/settings/health',
    stage={'kind': 'settings', 'section': 'health'},
)
_STAGE_ARENA = StageLink(
    label='Arena',
    route='/arena',
    stage={'kind': 'arena'},
)
_STAGE_NETWORK = StageLink(
    label='Tailscale',
    route='/settings/network',
    stage={'kind': 'settings', 'section': 'network'},
)
_STAGE_DEVICES = StageLink(
    label='Devices',
    route='/settings/account#devices',
    stage={'kind': 'settings', 'section': 'account', 'anchor': 'devices'},
)

_TAILSCALE_SECRET_KEYS = frozenset({
    'oauth_secret',
    'auth_key',
    'cognitrix_tailscale_oauth_secret',
    'client_secret',
    'secret',
    'token',
})

_SYSTEM_WIDGET_SPECS: dict[str, dict[str, Any]] = {
    'tailscale_auth': {
        'title': 'Authenticate Tailscale',
        'subtitle': 'Enter a one-time Tailscale auth key directly to connect this server. Secrets never pass through the assistant.',
        'endpoint': '/api/v1/tailscale/connect',
        'method': 'POST',
        'admin_only': True,
        'stage_link': _STAGE_NETWORK,
        'fields': [
            {'name': 'auth_key', 'label': 'Tailscale auth key', 'type': 'password', 'required': True},
        ],
    },
    'tailscale_oauth': {
        'title': 'Configure Tailscale OAuth client',
        'subtitle': 'Save a Tailscale OAuth client ID and client secret directly for tailnet computers. Secrets never pass through the assistant.',
        'endpoint': '/api/v1/tailscale',
        'method': 'PUT',
        'admin_only': True,
        'stage_link': _STAGE_NETWORK,
        'fields': [
            {'name': 'oauth_id', 'label': 'Tailscale OAuth client ID', 'type': 'text', 'required': False},
            {'name': 'oauth_secret', 'label': 'Tailscale OAuth client secret', 'type': 'password', 'required': True},
        ],
    },
    'pair_new_device': {
        'title': 'Pair a new device',
        'subtitle': 'Generates a short-lived one-time pairing / sign-in code or QR directly on this device.',
        'endpoint': '/api/v1/devices/pair-code',
        'method': 'POST',
        'admin_only': False,
        'stage_link': _STAGE_DEVICES,
        'fields': [],
    },
}


# ---------------------------------------------------------------------------
# Undo restorers & live readers
# ---------------------------------------------------------------------------


async def _read_health_nightly(record: AppControlUndo) -> dict[str, Any]:
    return await services.read_health_nightly_state(record.user_id)


async def _restore_health_nightly(record: AppControlUndo) -> dict[str, Any]:
    before = record.before_data()
    if isinstance(before, dict):
        await services.restore_health_nightly(record.user_id, before)
    return {'refresh_stores': ['app_settings'], 'ui_actions': []}


async def _read_arena_vote(record: AppControlUndo) -> dict[str, Any]:
    after = record.after_data()
    if isinstance(after, dict):
        match_id = str(after.get('match_id') or record.target_ref or '')
        round_idx = int(after.get('round', 0))
    else:
        match_id, round_idx = str(record.target_ref or ''), 0
    return await services.read_arena_vote_state(record.user_id, match_id, round_idx)


async def _restore_arena_vote(record: AppControlUndo) -> dict[str, Any]:
    before = record.before_data()
    if isinstance(before, dict):
        await services.restore_arena_vote(record.user_id, before)
    return {'refresh_stores': [], 'ui_actions': []}


def register_restorers() -> None:
    """Register all system domain undo restorers and live drift readers."""
    register_restorer('health_nightly', _restore_health_nightly, reader=_read_health_nightly)
    register_restorer('arena_vote', _restore_arena_vote, reader=_read_arena_vote)


register_restorers()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _json_summary(data: Any) -> str:
    return json.dumps(redact_secrets(data), ensure_ascii=False, default=str)


def _check_no_tailscale_secrets(cfg: dict[str, Any] | None) -> str | None:
    if not isinstance(cfg, dict):
        return None
    for key, val in cfg.items():
        low = str(key or '').strip().lower()
        if low in _TAILSCALE_SECRET_KEYS and val is not None:
            return (
                f'Secret field "{key}" cannot be passed to Manage System. '
                'Use summon_tailscale_auth_widget instead.'
            )
    return None


def _build_system_widget(widget_kind: str, *, can_edit: bool = True, note: str = '') -> dict[str, Any]:
    spec = _SYSTEM_WIDGET_SPECS[widget_kind]
    endpoint = spec['endpoint']
    if not endpoint.startswith('/api/v1/') or '..' in endpoint or '//' in endpoint:
        raise ValueError('Widget endpoint failed safety validation.')
    wid = f'wgt_{uuid.uuid4().hex[:12]}'
    payload = InlineWidgetPayload(
        id=wid,
        widget_id=wid,
        kind='auth_secret_card',
        title=spec['title'],
        subtitle=spec['subtitle'],
        tier=3,
        can_edit=can_edit,
        stage_link=spec['stage_link'],
        data={
            'card_kind': widget_kind,
            'handoff_kind': widget_kind,
            'endpoint': endpoint,
            'method': spec['method'],
            'direct_to_server': True,
            'direct_only': True,
            'fields': spec['fields'],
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
    supported_interfaces=['web', 'ws', 'task'],
)
async def manage_system(
    action: str,
    only: str = '',
    full: bool = False,
    enabled: bool | None = None,
    person: str = '',
    agent: str = '',
    kind: str = '',
    outcome: str = '',
    q: str = '',
    before: str = '',
    limit: int = 100,
    match_id: str = '',
    id: str = '',
    prompt: str = '',
    contenders: list[dict[str, Any]] | None = None,
    blind: bool = True,
    judge: str = 'off',
    category: str = '',
    folder: str = '',
    test_command: str = '',
    title: str = '',
    text: str = '',
    round_index: int | None = None,
    round: int | None = None,
    choice: str = '',
    winner: str = '',
    hostname: str | None = None,
    private: bool | None = None,
    private_port: int | None = None,
    public: bool | None = None,
    public_port: int | None = None,
    allow: list[str] | None = None,
    listen_local: bool | None = None,
    signin: bool | None = None,
    sandbox: str | None = None,
    sandbox_tag: str | None = None,
    oauth_id: str | None = None,
    devices: str | None = None,
    session_id: str = '',
    device_id: str = '',
    config: dict[str, Any] | None = None,
    *,
    oauth_secret: str | None = None,
    auth_key: str | None = None,
) -> ToolOutcome:
    """Inspect system info, run health checks, query audit logs, drive Arena matches, and manage Tailscale or devices.

    Actions:
    - Tier 0 (read; system_info, health_status, health_run(full=False) also allowed on task turns):
      "system_info", "health_status", "health_run" (full=False), "query_audit_log"
      (member sees own only; Admin filters all), "arena_options", "arena_list", "arena_get",
      "tailscale_status", "tailscale_check" (Admin).
    - Tier 1 (apply + undo): "health_nightly", "arena_start" (kind='chat'), "arena_follow_up",
      "arena_vote", "arena_judge", "arena_stop".
    - Tier 2 (device-bound approval): "health_run" (full=True), "arena_start" (kind='code'),
      "tailscale_configure" (Admin, non-secret fields only), "revoke_device_session", "unpair_device".
    - Tier 3 (direct-to-server card, zero secrets): "summon_system_widget" (kind: tailscale_auth|tailscale_oauth|pair_new_device),
      "summon_tailscale_auth_widget" (optional kind: tailscale_auth|tailscale_oauth), "summon_pair_device_widget".
    """
    raw_params: dict[str, Any] = {
        'action': action,
        'only': only,
        'full': full,
        'enabled': enabled,
        'person': person,
        'agent': agent,
        'kind': kind,
        'outcome': outcome,
        'q': q,
        'before': before,
        'limit': limit,
        'match_id': match_id,
        'id': id,
        'prompt': prompt,
        'contenders': contenders,
        'blind': blind,
        'judge': judge,
        'category': category,
        'folder': folder,
        'test_command': test_command,
        'title': title,
        'text': text,
        'round_index': round_index,
        'round': round,
        'choice': choice,
        'winner': winner,
        'hostname': hostname,
        'private': private,
        'private_port': private_port,
        'public': public,
        'public_port': public_port,
        'allow': allow,
        'listen_local': listen_local,
        'signin': signin,
        'sandbox': sandbox,
        'sandbox_tag': sandbox_tag,
        'oauth_id': oauth_id,
        'devices': devices,
        'session_id': session_id,
        'device_id': device_id,
        'config': config,
    }

    # 1. Secret guard first (never echoes matched secrets).
    for _secret_param_name, _secret_param_val in (
        ('oauth_secret', oauth_secret),
        ('auth_key', auth_key),
    ):
        if _secret_param_val not in (None, ''):
            return ToolOutcome.failure(
                'secret_rejected',
                f'Secret field "{_secret_param_name}" cannot be passed to Manage System. '
                'Use summon_tailscale_auth_widget instead.',
                denied=True,
            )

    secret_err = check_no_secrets(raw_params)
    if secret_err is not None:
        return ToolOutcome.failure('secret_rejected', secret_err, denied=True)

    ts_secret_err = _check_no_tailscale_secrets(config)
    if ts_secret_err is not None:
        return ToolOutcome.failure('secret_rejected', ts_secret_err, denied=True)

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
    turn_session_id = str(ctx.session_id or '')
    target_match_id = match_id or id
    eff_round = round_index if round_index is not None else (round if round is not None else 0)

    try:
        # ---- Tier 0 Reads ----
        if act == 'system_info':
            data = await services.get_system_info()
            return ToolOutcome.success(_json_summary(data))

        if act == 'health_status':
            data = await services.get_health_status(user_id)
            return ToolOutcome.success(_json_summary(data))

        if act == 'health_run':
            data = await services.run_health_checks(user_id, only=only or None, full=bool(full))
            return ToolOutcome.success(_json_summary(data))

        if act == 'query_audit_log':
            is_admin, _ = await require_admin(user_id)
            data = await services.query_audit_log(
                user_id,
                is_admin=is_admin,
                person=person,
                agent=agent,
                kind=kind,
                outcome=outcome,
                q=q,
                before=before,
                limit=limit,
            )
            return ToolOutcome.success(_json_summary(data))

        if act == 'arena_options':
            data = await services.arena_options(user_id)
            return ToolOutcome.success(_json_summary(data))

        if act == 'arena_list':
            data = await services.arena_list(user_id, limit=limit)
            return ToolOutcome.success(_json_summary(data))

        if act == 'arena_get':
            data = await services.arena_get(user_id, target_match_id)
            return ToolOutcome.success(_json_summary(data))

        if act == 'tailscale_status':
            is_admin, _ = await require_admin(user_id)
            data = await services.tailscale_status(user_id, is_admin=is_admin)
            return ToolOutcome.success(_json_summary(data))

        if act == 'tailscale_check':
            is_admin, admin_err = await require_admin(user_id)
            if not is_admin:
                return ToolOutcome.failure(
                    'admin_required',
                    admin_err or 'Only an admin can run Tailscale checks.',
                    denied=True,
                )
            data = await services.tailscale_check(user_id, is_admin=True)
            return ToolOutcome.success(_json_summary(data))

        # ---- Tier 1 (+ Undo) ----
        if act == 'health_nightly':
            if enabled is None:
                return ToolOutcome.failure('missing_enabled', 'enabled (true/false) is required.')
            status_data, before_state, after_state = await services.set_health_nightly(user_id, bool(enabled))
            record = await record_undo(
                user_id=user_id,
                session_id=turn_session_id,
                tool_name=TOOL_NAME,
                action=act,
                target_kind='health_nightly',
                target_ref='nightly',
                label=f'Nightly health check {"on" if after_state["nightly"] else "off"}',
                before=before_state,
                after=after_state,
                stage_link=_STAGE_HEALTH,
                requires_admin=False,
            )
            notice = record.to_notice(
                category='setting',
                detail='Nightly health checks enabled' if after_state['nightly'] else 'Nightly health checks disabled',
            )
            await emit_ui_action(
                'refresh_store',
                {'stores': ['app_settings']},
                undo_id=notice['undo_id'],
                ephemeral=False,
            )
            return ToolOutcome.success(_json_summary(status_data), undo=notice, notices=[notice])

        if act == 'arena_start':
            match_kind = str(kind or 'chat').strip().lower()
            data = await services.arena_start(
                user_id,
                prompt=prompt,
                contenders=list(contenders or []),
                kind=match_kind,
                blind=bool(blind),
                judge=judge,
                category=category,
                folder=folder,
                test_command=test_command,
                title=title,
            )
            return ToolOutcome.success(_json_summary(data))

        if act == 'arena_follow_up':
            data = await services.arena_follow_up(user_id, target_match_id, text or prompt)
            return ToolOutcome.success(_json_summary(data))

        if act == 'arena_vote':
            vote_choice = choice if choice != '' else winner
            data, before_state, after_state = await services.arena_vote(
                user_id,
                target_match_id,
                int(eff_round),
                vote_choice,
            )
            stage_link = StageLink(
                label='Arena match',
                route=f'/arena/{target_match_id}' if target_match_id else '/arena',
                stage={'kind': 'arena', 'id': target_match_id} if target_match_id else {'kind': 'arena'},
            )
            record = await record_undo(
                user_id=user_id,
                session_id=turn_session_id,
                tool_name=TOOL_NAME,
                action=act,
                target_kind='arena_vote',
                target_ref=target_match_id,
                label=f'Arena vote (round {int(eff_round) + 1}: {after_state["vote"] or "cleared"})',
                before=before_state,
                after=after_state,
                stage_link=stage_link,
                requires_admin=False,
            )
            notice = record.to_notice(
                category='setting',
                detail=f'Match {target_match_id} round {int(eff_round) + 1}: {after_state["vote"] or "cleared"}',
            )
            return ToolOutcome.success(_json_summary(data), undo=notice, notices=[notice])

        if act == 'arena_judge':
            data = await services.arena_judge(user_id, target_match_id, int(eff_round))
            return ToolOutcome.success(_json_summary(data))

        if act == 'arena_stop':
            data = await services.arena_stop(user_id, target_match_id)
            return ToolOutcome.success(_json_summary(data))

        # ---- Tier 2 ----
        if act == 'tailscale_configure':
            is_admin, admin_err = await require_admin(user_id)
            if not is_admin:
                return ToolOutcome.failure(
                    'admin_required',
                    admin_err or 'Only an admin can change Tailscale settings.',
                    denied=True,
                )
            merged_fields: dict[str, Any] = dict(config) if isinstance(config, dict) else {}
            for key, val in (
                ('enabled', enabled),
                ('hostname', hostname),
                ('private', private),
                ('private_port', private_port),
                ('public', public),
                ('public_port', public_port),
                ('allow', allow),
                ('listen_local', listen_local),
                ('signin', signin),
                ('sandbox', sandbox),
                ('sandbox_tag', sandbox_tag),
                ('oauth_id', oauth_id),
                ('devices', devices),
            ):
                if val is not None:
                    merged_fields[key] = val
            data = await services.tailscale_configure(user_id, is_admin=True, fields=merged_fields)
            await emit_ui_action('refresh_store', {'stores': ['app_settings']}, ephemeral=False)
            return ToolOutcome.success(_json_summary(data))

        if act == 'revoke_device_session':
            user = await services.resolve_user(user_id)
            actor = str(getattr(user, 'email', '') or '')
            data = await services.revoke_device_session(user_id, session_id or id, actor=actor)
            return ToolOutcome.success(_json_summary(data))

        if act == 'unpair_device':
            user = await services.resolve_user(user_id)
            actor = str(getattr(user, 'email', '') or '')
            data = await services.unpair_device(user_id, device_id or id, actor=actor)
            return ToolOutcome.success(_json_summary(data))

        # ---- Tier 3 Direct-to-Server Widget Handoffs ----
        if act in ('summon_system_widget', 'summon_tailscale_auth_widget', 'summon_pair_device_widget'):
            if act == 'summon_tailscale_auth_widget':
                requested = str(kind or '').strip().lower()
                widget_kind = 'tailscale_oauth' if requested in ('tailscale_oauth', 'oauth') else 'tailscale_auth'
            elif act == 'summon_pair_device_widget':
                widget_kind = 'pair_new_device'
            else:
                widget_kind = str(kind or '').strip().lower()

            if widget_kind not in _SYSTEM_WIDGET_SPECS:
                allowed = ', '.join(sorted(_SYSTEM_WIDGET_SPECS))
                return ToolOutcome.failure(
                    'invalid_widget_kind',
                    f'kind must be one of: {allowed}.',
                )
            spec = _SYSTEM_WIDGET_SPECS[widget_kind]
            if spec['admin_only']:
                is_admin, admin_err = await require_admin(user_id)
                if not is_admin:
                    return ToolOutcome.failure(
                        'admin_required',
                        admin_err or 'Only an admin can authenticate Tailscale.',
                        denied=True,
                    )
            widget = _build_system_widget(widget_kind, can_edit=True, note=text or title)
            return ToolOutcome.success(
                f'Opened direct-to-server card ({widget_kind}) for the user to complete securely.',
                widget=widget,
                widgets=[widget],
            )

        return ToolOutcome.failure('unknown_action', f'Unknown Manage System action "{act}".')
    except services.ServiceError as exc:
        return ToolOutcome.failure(
            exc.code,
            exc.message,
            denied=(exc.status == 403 or exc.code == 'secret_rejected'),
        )
