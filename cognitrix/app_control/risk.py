"""4-Tier risk classification for app self-control tools.

- Tier 0 (reads) -> RiskLevel.LOW
- Tier 1 (undoable changes) -> RiskLevel.LOW
- Tier 3 handoffs (``summon_*`` direct-to-server cards) -> RiskLevel.LOW
- Tier 2 (high-impact / security-sensitive changes) -> RiskLevel.HIGH with
  category ``'app_control'``, which is device-bound, never auto-approved,
  and never delegated to the LLM action reviewer.
- Unknown actions or errors on ``TIER2_CAPABLE_TOOLS`` fail closed as Tier 2.
"""
from __future__ import annotations

import json
from typing import Any

from cognitrix.app_control.guard import (
    APP_CONTROL_RISK_CATEGORY,
    normalize_tool_name,
    redact_secrets,
)
from cognitrix.safety.destructive_ops import RiskAssessment, RiskLevel

RISK_CATEGORY = APP_CONTROL_RISK_CATEGORY

TIER2_CAPABLE_TOOLS: frozenset[str] = frozenset({
    'manage_settings',
    'manage_usage',
    'manage_connections',
    'manage_skills',
    'manage_system',
})

# Tier 0 read-only actions per tool (excluding conditional health_run).
_TIER0_READS: dict[str, frozenset[str]] = {
    'manage_settings': frozenset({'get_settings', 'list_shell_rules'}),
    'manage_usage': frozenset({
        'get_usage',
        'get_limits_and_budgets',
        'provider_health',
        'list_held_messages',
    }),
    'manage_connections': frozenset({'list_connections', 'test_app', 'test_mcp_server'}),
    'manage_skills': frozenset({'list_skills', 'read_skill', 'get_standing'}),
    'manage_app_ui': frozenset({'get_active_view'}),
    'manage_system': frozenset({
        'system_info',
        'health_status',
        'query_audit_log',
        'arena_options',
        'arena_list',
        'arena_get',
        'tailscale_status',
        'tailscale_check',
    }),
}

# Known Tier 1 (undoable) actions per tool that are unconditionally non-Tier-2.
_TIER1_ACTIONS: dict[str, frozenset[str]] = {
    'manage_settings': frozenset({
        'set_proactivity',
        'set_notifications',
        'test_push',
        'set_voice',
        'set_language',
        'set_speed',
        'remove_shell_rule',
    }),
    'manage_usage': frozenset({
        'set_helper_caps',
        'set_backup_model',
        'lower_spending_cap',
        'cancel_held_message',
    }),
    'manage_connections': frozenset({
        'set_app_options',
        'test_channel',
    }),
    'manage_skills': frozenset({
        'create_skill',
        'edit_skill',
        'trigger_checkin',
        'trigger_brief',
    }),
    'manage_system': frozenset({
        'health_nightly',
        'arena_follow_up',
        'arena_vote',
        'arena_judge',
        'arena_stop',
    }),
}

# Unconditional Tier 2 actions per tool.
_TIER2_UNCONDITIONAL: dict[str, frozenset[str]] = {
    'manage_settings': frozenset({
        'add_shell_rule',
        'set_safety',
        'set_allowed_folders',
        'set_signup_or_auth',
    }),
    'manage_usage': frozenset({
        'set_spending_cap',
        'remove_provider_key',
    }),
    'manage_connections': frozenset({
        'disconnect_app',
        'add_mcp_server',
        'remove_mcp_server',
        'relink_channel',
        'disconnect_channel',
        'modify_credential_hosts',
    }),
    'manage_skills': frozenset({
        'delete_skill',
        'share_skill',
        'approve_skill_draft',
        'reject_skill_draft',
    }),
    'manage_system': frozenset({
        'tailscale_configure',
        'revoke_device_session',
        'unpair_device',
    }),
}

_SAFE_NON_WIDENING_AGENT_LEVELS = frozenset({'auto', 'ask'})
_SAFE_NON_WIDENING_TOOL_LEVELS = frozenset({'auto', 'ask', 'told', 'handoff', 'deny'})
_MCP_ENDPOINT_FIELDS = ('url', 'command', 'args', 'cwd', 'env', 'headers', 'transport', 'endpoint')


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ('true', '1', 'yes', 'on')
    return bool(value)


def _action_of(params: Any) -> str:
    if not isinstance(params, dict):
        return ''
    return str(params.get('action') or '').strip().lower()


def is_tier0_read(tool_name: str, params: dict[str, Any] | None) -> bool:
    """True when the call is a Tier 0 read-only app-control action."""
    if not isinstance(params, dict):
        return False
    tool = normalize_tool_name(tool_name)
    action = _action_of(params)
    if not action:
        return False
    if tool == 'manage_system' and action == 'health_run':
        return not _truthy(params.get('full'))
    return action in _TIER0_READS.get(tool, frozenset())


def _is_set_agent_permissions_tier2(params: dict[str, Any]) -> bool:
    """Widening to ``allow`` (or unspecified/malformed) is Tier 2; tightening is Tier 1."""
    agent_lvl = params.get('permission_level')
    if agent_lvl is None:
        agent_lvl = params.get('level')
    if agent_lvl is None:
        agent_lvl = params.get('agent_level')

    tool_perms = params.get('tool_permissions')
    has_agent_lvl = agent_lvl is not None and str(agent_lvl).strip() != ''
    has_tool_perms = tool_perms is not None and (not isinstance(tool_perms, dict) or len(tool_perms) > 0)

    # Unspecified permission target fails closed to Tier 2.
    if not has_agent_lvl and not has_tool_perms:
        return True

    if has_agent_lvl:
        lvl = str(agent_lvl).strip().lower()
        if lvl == 'allow' or lvl not in _SAFE_NON_WIDENING_AGENT_LEVELS:
            return True

    if has_tool_perms:
        if not isinstance(tool_perms, dict):
            return True
        for lvl_raw in tool_perms.values():
            lvl = str(lvl_raw or '').strip().lower()
            if lvl == 'allow' or lvl not in _SAFE_NON_WIDENING_TOOL_LEVELS:
                return True

    return False


def _is_update_mcp_server_tier2(params: dict[str, Any]) -> bool:
    """Widening ``access`` to ``allow`` or changing endpoint/execution fields is Tier 2."""
    containers: list[dict[str, Any]] = [params]
    for nested_key in ('config', 'updates', 'patch'):
        nested = params.get(nested_key)
        if isinstance(nested, dict):
            containers.append(nested)

    for data in containers:
        access = str(data.get('access') or '').strip().lower()
        if access == 'allow':
            return True
        for field in _MCP_ENDPOINT_FIELDS:
            if field in data and data.get(field) is not None:
                return True
    return False


def _is_update_channel_config_tier2(params: dict[str, Any]) -> bool:
    if _truthy(params.get('answer_others')):
        return True
    cfg = params.get('config')
    if isinstance(cfg, dict) and _truthy(cfg.get('answer_others')):
        return True
    return False


def _is_configure_standing_tier2(params: dict[str, Any]) -> bool:
    if _truthy(params.get('acts')):
        return True
    cfg = params.get('config')
    if isinstance(cfg, dict) and _truthy(cfg.get('acts')):
        return True
    return False


def is_tier2_action(tool_name: str, params: dict[str, Any] | None) -> bool:
    """True when the app-control call requires Tier 2 device-bound person approval.

    Fail-closed: unknown actions or malformed inputs on ``TIER2_CAPABLE_TOOLS``
    always return True. ``manage_app_ui`` always returns False.
    """
    tool = normalize_tool_name(tool_name)
    if tool == 'manage_app_ui':
        return False
    if tool not in TIER2_CAPABLE_TOOLS:
        return False

    try:
        if not isinstance(params, dict):
            return True
        action = _action_of(params)
        if not action:
            return True

        # Tier 3 handoff cards never mutate state themselves.
        if action.startswith('summon_'):
            return False

        # Tier 0 reads.
        if is_tier0_read(tool, params):
            return False

        # Unconditional Tier 1 actions.
        if action in _TIER1_ACTIONS.get(tool, frozenset()):
            return False

        # Unconditional Tier 2 actions.
        if action in _TIER2_UNCONDITIONAL.get(tool, frozenset()):
            return True

        # Conditional actions.
        if tool == 'manage_settings' and action == 'set_agent_permissions':
            return _is_set_agent_permissions_tier2(params)
        if tool == 'manage_connections' and action == 'update_mcp_server':
            return _is_update_mcp_server_tier2(params)
        if tool == 'manage_connections' and action == 'update_channel_config':
            return _is_update_channel_config_tier2(params)
        if tool == 'manage_skills' and action == 'configure_standing':
            return _is_configure_standing_tier2(params)
        if tool == 'manage_system' and action == 'health_run':
            return _truthy(params.get('full'))
        if tool == 'manage_system' and action == 'arena_start':
            kind = str(params.get('kind') or 'chat').strip().lower()
            return kind != 'chat'

        # Unknown action on a Tier 2-capable tool -> fail closed.
        return True
    except Exception:
        return True


def _short(value: Any, limit: int = 160) -> str:
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        except Exception:
            text = str(value)
    return text if len(text) <= limit else text[:limit] + '…'


def _format_tier2_details(tool: str, action: str, safe_params: dict[str, Any]) -> str:
    """Build a clear, redacted, human-readable approval summary (action, scope, before/after)."""
    scope_parts: list[str] = []
    for key in (
        'scope', 'target', 'agent_id', 'agent', 'user_id', 'provider',
        'app_id', 'app', 'server_id', 'server', 'name', 'channel', 'kind',
        'skill_name', 'skill_id', 'draft_id', 'device_id', 'device', 'session_id',
        'key', 'computer',
    ):
        val = safe_params.get(key)
        if val not in (None, ''):
            scope_parts.append(f'{key}={_short(val, 60)}')

    before = safe_params.get('before') if 'before' in safe_params else safe_params.get('current')
    after = safe_params.get('after')
    change_parts: list[str] = []
    if before is not None or after is not None:
        change_parts.append(f"{_short(before, 80)} -> {_short(after, 80)}")
    else:
        for key in (
            'permission_level', 'level', 'agent_level', 'tool_permissions',
            'command', 'prefix', 'rule', 'folders', 'allowed_folders',
            'values', 'settings', 'changes', 'monthly_cost', 'monthly_tokens',
            'mode', 'access', 'url', 'args', 'cwd', 'transport', 'endpoint',
            'answer_others', 'acts', 'full', 'hosts', 'everyone', 'shared',
        ):
            if key in safe_params and safe_params.get(key) is not None:
                change_parts.append(f'{key}={_short(safe_params[key], 100)}')

    label = f"{tool}.{action}" if action else f"{tool} (unknown action)"
    bits = [f"App control change: {label}"]
    if scope_parts:
        bits.append(f"scope: {', '.join(scope_parts[:4])}")
    if change_parts:
        bits.append(f"changes: {', '.join(change_parts[:5])}")
    return '; '.join(bits)[:500]


def assess_app_control_risk(tool_name: str, params: dict[str, Any] | None) -> RiskAssessment:
    """Classify an app-control tool call into a ``RiskAssessment``."""
    try:
        tool = normalize_tool_name(tool_name)
        raw_params = params if isinstance(params, dict) else {}
        action = _action_of(raw_params)

        if not is_tier2_action(tool, raw_params):
            if is_tier0_read(tool, raw_params):
                return RiskAssessment(
                    RiskLevel.LOW,
                    [],
                    f"Reads Cognitrix state via {tool} ({action})",
                )
            if action.startswith('summon_'):
                return RiskAssessment(
                    RiskLevel.LOW,
                    [],
                    f"Opens a direct-to-server card via {tool} ({action})",
                )
            return RiskAssessment(
                RiskLevel.LOW,
                [],
                f"Applies undoable app control action {tool} ({action or 'ui'})",
            )

        safe_params = redact_secrets(raw_params)
        details = _format_tier2_details(tool, action, safe_params if isinstance(safe_params, dict) else {})
        return RiskAssessment(RiskLevel.HIGH, [RISK_CATEGORY], details)
    except Exception:
        return RiskAssessment(
            RiskLevel.HIGH,
            [RISK_CATEGORY],
            f"App control action on '{tool_name}' requires your approval (risk check failed closed)",
        )
