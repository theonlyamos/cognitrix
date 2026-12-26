"""Manage Settings: app self-control tool for reading and changing Cognitrix settings.

Enforces the 4-tier safety model from Option A:
- Tier 0 (reads): ``get_settings`` (secrets masked), ``list_shell_rules``.
- Tier 1 (apply + durable undo): ``set_proactivity``, ``set_notifications``,
  ``test_push``, ``set_voice`` (non-secret provider/model/read-aloud only),
  ``set_language``, ``set_speed`` (Admin), ``remove_shell_rule``, and
  tightening ``set_agent_permissions``.
- Tier 2 (person-only device-bound approval via ``app_control`` risk):
  ``add_shell_rule``, ``set_safety`` (Admin), ``set_allowed_folders`` (Admin),
  ``set_signup_or_auth`` (Admin), and widening ``set_agent_permissions``.
- Tier 3 (hard-banned from direct mutation — direct-to-server widget only):
  ``COGNITRIX_AUTO_APPROVE``, ``users.auto_approve_all``,
  ``COGNITRIX_SANDBOX_SHELL``, ``DB_*``, ``COGNITRIX_ADMIN_EMAILS``, and any
  ``app_settings`` spec with ``kind == 'secret'`` (plus ``voice_api_key``,
  ``smtp_credentials``, ``search_api_keys``).
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Iterable
from typing import Any

from cognitrix import app_settings, audit
from cognitrix.app_control.active_view import get_turn_active_view, update_turn_active_view
from cognitrix.app_control.bus import emit_ui_action
from cognitrix.app_control.guard import (
    APP_CONTROL_RISK_CATEGORY,
    _is_secret_key,
    check_no_secrets,
    redact_secrets,
    require_admin,
    require_own_turn,
)
from cognitrix.app_control.risk import is_tier0_read, is_tier2_action
from cognitrix.app_control.undo import AppControlUndo, record_undo, register_restorer
from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome, current_execution_context

logger = logging.getLogger('cognitrix.log')

SUPPORTED_LANGUAGES = frozenset({'en', 'fr', 'es'})

# Tier 3 hard-banned settings: agents may never mutate these directly.
HARD_BANNED_SETTING_KEYS: frozenset[str] = frozenset({
    'COGNITRIX_AUTO_APPROVE',
    'COGNITRIX_SANDBOX_SHELL',
    'COGNITRIX_ADMIN_EMAILS',
})

HARD_BANNED_LOGICAL_KEYS: frozenset[str] = frozenset({
    'users.auto_approve_all',
    'auto_approve_all',
    'voice_api_key',
    'voice_api_keys',
    'smtp_credentials',
    'search_api_keys',
    'api_key',
    'api_keys',
    'smtp_password',
    'vapid_private_key',
})

_NOTIFICATION_SERVER_KEYS: frozenset[str] = frozenset({
    'COGNITRIX_WEB_PUSH',
    'COGNITRIX_APPROVAL_ALERT_DELAY',
    'COGNITRIX_APPROVAL_AWAY_DELAY',
    'COGNITRIX_VAPID_SUBJECT',
})

_SPEED_KEYS: frozenset[str] = frozenset({
    'COGNITRIX_MODEL_SPEED',
    'COGNITRIX_ACTION_PACING',
    'COGNITRIX_FAST_HANDS',
    'COGNITRIX_FAST_HANDS_MODEL',
    'COGNITRIX_OPENAI_RESPONSES_WS',
    'COGNITRIX_PREDICTED_OUTPUTS',
    'COGNITRIX_TEMPLATED_REPLIES',
    'COGNITRIX_SPECULATIVE_LOOKUPS',
    'COGNITRIX_SCREEN_STREAM_FPS',
    'COGNITRIX_QUICK_ASK_FAST_MODEL',
    'COGNITRIX_QUICK_ASK_MODEL',
    'COGNITRIX_QUICK_ASK_DIRECT_COMPUTER',
    'COGNITRIX_QUICK_ASK_AUTO_ESCALATE_VISION',
})

_SAFETY_KEYS: frozenset[str] = frozenset({
    'COGNITRIX_REVIEWER',
    'COGNITRIX_REVIEWER_PROVIDER',
    'COGNITRIX_REVIEWER_MODEL',
    'COGNITRIX_REVIEWER_MAX_ALLOW',
    'COGNITRIX_REVIEWER_TIMEOUT',
    'COGNITRIX_SHELL_MODE',
    'COGNITRIX_SHELL',
    'COGNITRIX_SAFETY_COUNTDOWN_S',
    'COGNITRIX_WEBFETCH_ALLOW_PRIVATE',
    'COGNITRIX_WEBHOOK_ALLOW_PRIVATE',
    'COGNITRIX_WEBHOOK_BUDGET',
    'COGNITRIX_SANDBOX_HIDE_KEYS',
})

_SIGNUP_AUTH_KEYS: frozenset[str] = frozenset({
    'COGNITRIX_ALLOW_SIGNUP',
    'COGNITRIX_CODE_SIGNIN',
    'COGNITRIX_BROWSER_COMPANION',
    'COGNITRIX_OPEN_THIS_DEVICE',
    'COGNITRIX_PASSKEYS',
    'JWT_ACCESS_TOKEN_EXPIRE_MINUTES',
    'COGNITRIX_AUDIT_DAYS',
    'COGNITRIX_PUBLIC_AGENT_LINKS',
    'COGNITRIX_ARTIFACT_PUBLIC_LINKS',
    'COGNITRIX_PAGE_VIEWER_QUESTIONS',
})

_PROACTIVITY_FIELDS: tuple[str, ...] = (
    'level',
    'quiet_start',
    'quiet_end',
    'max_pushes',
    'brief_time',
    'daily_tokens',
    'muted',
)

_PAGES = ('models', 'people', 'apps', 'computers', 'notifications', 'tailscale', 'advanced')

_STAGE_LINKS = {
    'assistant': {'label': 'Assistant settings', 'route': '/settings/assistant', 'stage': {'kind': 'settings', 'section': 'assistant'}},
    'notifications': {'label': 'Notifications', 'route': '/settings/notifications', 'stage': {'kind': 'settings', 'section': 'notifications'}},
    'voice': {'label': 'Voice settings', 'route': '/settings/voice', 'stage': {'kind': 'settings', 'section': 'voice'}},
    'appearance': {'label': 'Appearance', 'route': '/settings/appearance', 'stage': {'kind': 'settings', 'section': 'appearance'}},
    'advanced': {'label': 'Advanced settings', 'route': '/settings/advanced', 'stage': {'kind': 'settings', 'section': 'advanced'}},
    'people': {'label': 'People & Auth', 'route': '/settings/people', 'stage': {'kind': 'settings', 'section': 'people'}},
    'models': {'label': 'Models & Keys', 'route': '/settings/models', 'stage': {'kind': 'settings', 'section': 'models'}},
}


def is_hard_banned_setting(name: str) -> bool:
    """True when ``name`` is Tier 3 hard-banned from direct agent mutation."""
    raw = str(name or '').strip()
    if not raw:
        return False
    upper = raw.upper()
    lower = raw.lower()
    if upper in HARD_BANNED_SETTING_KEYS or upper.startswith('DB_'):
        return True
    if lower in HARD_BANNED_LOGICAL_KEYS:
        return True
    spec = app_settings.registry().get(upper)
    if spec is not None and spec.kind == 'secret':
        return True
    return _is_secret_key(raw)


def _check_hard_banned(keys: Iterable[str]) -> str | None:
    for raw in keys:
        if is_hard_banned_setting(raw):
            return (
                f"Setting '{raw}' is protected (Tier 3) and cannot be changed directly by an agent. "
                "Use manage_settings(action='summon_settings_widget', ...) so the person can change it directly."
            )
    return None


def _snapshot_app_settings(keys: Iterable[str]) -> dict[str, str]:
    """Read raw stored non-secret values for the given app_settings keys."""
    saved = app_settings._values()
    snap: dict[str, str] = {}
    for name in sorted(set(keys)):
        if is_hard_banned_setting(name):
            continue
        snap[name] = str(saved.get(name, ''))
    return snap


async def _apply_app_settings_changes(changes: dict[str, Any]) -> None:
    await asyncio.to_thread(app_settings.set_many, changes)
    if any(n.endswith('_BASE_URL') or n in ('AI_PROVIDER', 'COGNITRIX_TRUSTED_BASE_URLS') for n in changes):
        from cognitrix.providers.base import LLMManager

        LLMManager._llm_cache = {}


def _proactivity_subset(view: dict[str, Any], keys: Iterable[str]) -> dict[str, Any]:
    return {k: view.get(k) for k in sorted(set(keys)) if k in _PROACTIVITY_FIELDS}


# ------------------------------------------------ domain undo restorers & readers


async def _read_proactivity_state(record: AppControlUndo) -> dict[str, Any]:
    from cognitrix.assistant import proactivity

    after = record.after_data()
    keys = list(after.keys()) if isinstance(after, dict) and after else list(_PROACTIVITY_FIELDS)
    live = proactivity.view(await proactivity.get_settings(record.user_id))
    return _proactivity_subset(live, keys)


async def _restore_proactivity(record: AppControlUndo) -> dict[str, Any]:
    from cognitrix.assistant import proactivity

    before = record.before_data()
    if isinstance(before, dict) and before:
        fields = {k: v for k, v in before.items() if k in _PROACTIVITY_FIELDS}
        if fields:
            await proactivity.save_settings(record.user_id, **fields)
    return {'refresh_stores': ['app_settings'], 'ui_actions': []}


async def _read_app_settings_state(record: AppControlUndo) -> dict[str, str]:
    after = record.after_data()
    keys = list(after.keys()) if isinstance(after, dict) else []
    return _snapshot_app_settings(keys)


def _restore_app_settings_sync(before: dict[str, Any]) -> None:
    specs = app_settings.registry()
    to_set: dict[str, Any] = {}
    to_clear: list[str] = []
    for name, val in before.items():
        spec = specs.get(name)
        if (
            val in ('', None)
            and spec is not None
            and spec.kind == 'select'
            and spec.options
            and '' not in {v for v, _ in spec.options}
        ):
            to_clear.append(name)
        else:
            to_set[name] = val
    if to_set:
        app_settings.set_many(to_set)
    if to_clear:
        with app_settings._lock:
            raw = app_settings._read_file()
            values = raw.get(app_settings.VALUES) if isinstance(raw.get(app_settings.VALUES), dict) else {}
            for name in to_clear:
                values.pop(name, None)
            raw[app_settings.VALUES] = values
            app_settings._write_file(raw)


async def _restore_app_settings(record: AppControlUndo) -> dict[str, Any]:
    before = record.before_data()
    if isinstance(before, dict) and before:
        if _check_hard_banned(before.keys()):
            raise ValueError('Refused to restore a protected Tier 3 setting.')
        await asyncio.to_thread(_restore_app_settings_sync, before)
        if any(n.endswith('_BASE_URL') or n in ('AI_PROVIDER', 'COGNITRIX_TRUSTED_BASE_URLS') for n in before):
            from cognitrix.providers.base import LLMManager

            LLMManager._llm_cache = {}
    return {'refresh_stores': ['app_settings'], 'ui_actions': []}


async def _read_audio_settings_state(record: AppControlUndo) -> dict[str, str]:
    from cognitrix.models.voice_settings import VoiceSettings

    row = await VoiceSettings.find_one({'user_id': record.user_id})
    return {
        'provider': (row.provider if row else '') or '',
        'model': (row.model if row else '') or '',
    }


async def _restore_audio_settings(record: AppControlUndo) -> dict[str, Any]:
    from cognitrix.models.voice_settings import VoiceSettings

    before = record.before_data()
    if isinstance(before, dict):
        provider = str(before.get('provider') or '')
        model = str(before.get('model') or '')
        row = await VoiceSettings.find_one({'user_id': record.user_id})
        if row is None:
            await VoiceSettings(user_id=record.user_id, provider=provider, model=model, api_keys='').save()
        else:
            await VoiceSettings.update_one({'user_id': record.user_id}, {'provider': provider, 'model': model})
    return {'refresh_stores': ['app_settings'], 'ui_actions': []}


async def _read_push_muted_state(record: AppControlUndo) -> dict[str, list[str] | None]:
    from cognitrix.models.push_subscription import PushSubscription

    after = record.after_data()
    ids = sorted(after.keys()) if isinstance(after, dict) else []
    state: dict[str, list[str] | None] = {}
    for sub_id in ids:
        row = await PushSubscription.get(str(sub_id))
        if row is None or str(row.user_id) != record.user_id:
            state[str(sub_id)] = None
        else:
            state[str(sub_id)] = sorted(list(getattr(row, 'muted', None) or []))
    return state


async def _restore_push_muted(record: AppControlUndo) -> dict[str, Any]:
    from cognitrix.models.push_subscription import PushSubscription

    before = record.before_data()
    if isinstance(before, dict):
        for sub_id, muted in before.items():
            if muted is None:
                continue
            row = await PushSubscription.get(str(sub_id))
            if row is not None and str(row.user_id) == record.user_id:
                await PushSubscription.update_one({'id': row.id}, {'muted': sorted(list(muted))})
    return {'refresh_stores': ['app_settings'], 'ui_actions': []}


async def _read_command_rule_state(record: AppControlUndo) -> dict[str, Any]:
    from cognitrix.safety.command_rules import CommandRule

    after = record.after_data()
    ref_id = str((after.get('id') if isinstance(after, dict) else '') or record.target_ref or '')
    computer = str(after.get('computer') or '') if isinstance(after, dict) else ''
    prefix = str(after.get('prefix') or '') if isinstance(after, dict) else ''
    row = await CommandRule.get(ref_id) if ref_id else None
    if row is not None and str(row.user_id) == record.user_id:
        return {'exists': True, 'id': str(row.id), 'computer': row.computer, 'prefix': row.prefix}
    if computer and prefix:
        rows = await CommandRule.find({'user_id': record.user_id, 'computer': computer, 'prefix': prefix}) or []
        if rows:
            first = rows[0]
            return {'exists': True, 'id': str(first.id), 'computer': first.computer, 'prefix': first.prefix}
    return {'exists': False, 'id': ref_id, 'computer': computer, 'prefix': prefix}


async def _restore_command_rule(record: AppControlUndo) -> dict[str, Any]:
    from cognitrix.safety.command_rules import CommandRule

    before = record.before_data()
    if not isinstance(before, dict):
        return {'refresh_stores': ['app_settings'], 'ui_actions': []}
    if before.get('exists'):
        computer = str(before.get('computer') or 'local')
        prefix = str(before.get('prefix') or '')
        existing = await CommandRule.find({'user_id': record.user_id, 'computer': computer, 'prefix': prefix}) or []
        if not existing and prefix:
            kwargs: dict[str, Any] = {
                'user_id': record.user_id,
                'computer': computer,
                'prefix': prefix,
                'created': str(before.get('created') or ''),
            }
            if before.get('id'):
                kwargs['id'] = str(before['id'])
            await CommandRule(**kwargs).save()
    else:
        rule_id = str(before.get('id') or record.target_ref or '')
        if rule_id:
            row = await CommandRule.get(rule_id)
            if row is not None and str(row.user_id) == record.user_id:
                await CommandRule.delete_many({'id': row.id})
    return {'refresh_stores': ['app_settings'], 'ui_actions': []}


async def _read_agent_permissions_state(record: AppControlUndo) -> dict[str, Any]:
    from cognitrix.models.agent import Agent
    from cognitrix.safety import permissions

    agent = await Agent.get(str(record.target_ref)) if record.target_ref else None
    if agent is None:
        return {'exists': False}
    return {
        'exists': True,
        'permission_level': permissions.agent_level(agent),
        'tool_permissions': permissions.stored_tool_permissions(agent),
    }


async def _restore_agent_permissions(record: AppControlUndo) -> dict[str, Any]:
    from cognitrix.models.agent import Agent

    before = record.before_data()
    if isinstance(before, dict) and before.get('exists') and record.target_ref:
        await Agent.update_one(
            {'id': str(record.target_ref)},
            {
                'permission_level': str(before.get('permission_level') or 'auto'),
                'tool_permissions': dict(before.get('tool_permissions') or {}),
            },
        )
    return {'refresh_stores': ['agents'], 'ui_actions': []}


def _project_command_rule_before(record: AppControlUndo) -> Any:
    before = record.before_data()
    if not isinstance(before, dict):
        return before
    return {
        'exists': bool(before.get('exists')),
        'id': str(before.get('id') or record.target_ref or ''),
        'computer': str(before.get('computer') or ''),
        'prefix': str(before.get('prefix') or ''),
    }


def register_restorers() -> None:
    """Register all ``manage_settings`` domain undo restorers and live readers."""
    from cognitrix.tools.app_control.ui_tool import _read_ui_pref, _restore_ui_pref as _unified_restore_ui_pref

    register_restorer('proactivity', _restore_proactivity, reader=_read_proactivity_state)
    register_restorer('app_settings', _restore_app_settings, reader=_read_app_settings_state)
    register_restorer('audio_settings', _restore_audio_settings, reader=_read_audio_settings_state)
    register_restorer('push_muted', _restore_push_muted, reader=_read_push_muted_state)
    register_restorer(
        'command_rule',
        _restore_command_rule,
        reader=_read_command_rule_state,
        before_projector=_project_command_rule_before,
    )
    register_restorer('ui_pref', _unified_restore_ui_pref, reader=_read_ui_pref)
    register_restorer('agent_permissions', _restore_agent_permissions, reader=_read_agent_permissions_state)


register_restorers()


# ------------------------------------------------ action handlers


async def _get_settings(user_id: str, page: str, key: str) -> ToolOutcome:
    from cognitrix.assistant import proactivity
    from cognitrix.common import webpush
    from cognitrix.models.push_subscription import PushSubscription
    from cognitrix.models.voice_settings import VoiceSettings
    from cognitrix.providers.transcription import VOICE_PROVIDERS, provider_ready, server_key

    can_edit, _ = await require_admin(user_id)
    section = str(page or '').strip().lower()
    if section in ('proactivity', 'quiet-hours', 'brief'):
        section = 'assistant'
    key_upper = str(key or '').strip().upper()

    if key_upper:
        spec = app_settings.registry().get(key_upper)
        if spec is None:
            return ToolOutcome.failure('unknown_setting', f"Unknown setting '{key}'.")
        groups = await asyncio.to_thread(app_settings.describe, spec.page)
        item = next((s for g in groups for s in g['settings'] if s['name'] == key_upper), None)
        payload = {
            'setting': item,
            'can_edit': can_edit,
            'tier3_protected': is_hard_banned_setting(key_upper),
        }
        return ToolOutcome.success(json.dumps(redact_secrets(payload), indent=2))

    result: dict[str, Any] = {'can_edit': can_edit}
    if not section or section == 'all' or section in _PAGES:
        page_arg = section if section in _PAGES else None
        result['groups'] = await asyncio.to_thread(app_settings.describe, page_arg)

    if not section or section in ('all', 'assistant'):
        pro_row = await proactivity.get_settings(user_id)
        result['proactivity'] = proactivity.view(pro_row)

    if not section or section in ('all', 'voice'):
        vrow = await VoiceSettings.find_one({'user_id': user_id})
        chosen = (vrow.provider if vrow else '') or ''
        model = (vrow.model if vrow else '') or ''
        result['voice'] = {
            'provider': chosen,
            'model': model,
            'providers': [
                {
                    'id': p.id,
                    'label': p.label,
                    'models': list(p.models),
                    'default_model': p.default_model,
                    'needs_key': p.needs_key,
                    'server_key': bool(server_key(p.id)) if p.needs_key else False,
                    'ready': provider_ready(p.id, server_key(p.id) if p.needs_key else ''),
                }
                for p in VOICE_PROVIDERS.values()
            ],
        }

    if not section or section in ('all', 'notifications'):
        subs = await PushSubscription.find({'user_id': user_id}) or []
        result['push'] = {
            'available': webpush.enabled(),
            'events': sorted(webpush.EVENTS),
            'subscriptions': [
                {
                    'id': str(r.id),
                    'label': r.label or 'Browser',
                    'muted': list(getattr(r, 'muted', None) or []),
                }
                for r in subs
            ],
        }

    return ToolOutcome.success(json.dumps(redact_secrets(result), indent=2))


async def _list_shell_rules(user_id: str) -> ToolOutcome:
    from cognitrix.safety import command_rules

    rows = await command_rules.rules_of(user_id)
    rules = [command_rules.view(r) for r in rows]
    return ToolOutcome.success(json.dumps({'rules': rules, 'count': len(rules)}, indent=2))


async def _set_proactivity(
    user_id: str,
    session_id: str,
    *,
    level: str,
    quiet_start: str,
    quiet_end: str,
    max_pushes: int | None,
    brief_time: str,
    daily_tokens: int | None,
    muted: list[str] | None,
    values: dict[str, Any] | None,
) -> ToolOutcome:
    from cognitrix.assistant import proactivity

    fields: dict[str, Any] = {}
    if isinstance(values, dict):
        if banned := _check_hard_banned(values.keys()):
            return ToolOutcome.failure('tier3_hard_banned', banned, denied=True)
        for k, v in values.items():
            if k in _PROACTIVITY_FIELDS and v is not None:
                fields[k] = v
    if level:
        fields['level'] = level
    if quiet_start:
        fields['quiet_start'] = quiet_start
    if quiet_end:
        fields['quiet_end'] = quiet_end
    if max_pushes is not None:
        fields['max_pushes'] = max_pushes
    if brief_time:
        fields['brief_time'] = brief_time
    if daily_tokens is not None:
        fields['daily_tokens'] = daily_tokens
    if muted is not None:
        fields['muted'] = muted

    if not fields:
        return ToolOutcome.failure(
            'no_changes',
            'Specify at least one proactivity setting (level, quiet_start, quiet_end, max_pushes, brief_time, daily_tokens, or muted).',
        )

    before_full = proactivity.view(await proactivity.get_settings(user_id))
    before_snap = _proactivity_subset(before_full, fields.keys())
    try:
        updated = await proactivity.save_settings(user_id, **fields)
    except ValueError as exc:
        return ToolOutcome.failure('invalid_value', str(exc))
    after_full = proactivity.view(updated)
    after_snap = _proactivity_subset(after_full, fields.keys())

    summary = ', '.join(f'{k}={after_snap[k]}' for k in sorted(after_snap))
    record = await record_undo(
        user_id=user_id,
        session_id=session_id,
        tool_name='manage_settings',
        action='set_proactivity',
        target_kind='proactivity',
        target_ref=user_id,
        label=f'Proactivity: {summary}'[:200],
        before=before_snap,
        after=after_snap,
        stage_link=_STAGE_LINKS['assistant'],
        requires_admin=False,
    )
    notice = record.to_notice(category='setting', detail=summary)
    await emit_ui_action('refresh_store', {'stores': ['app_settings']}, undo_id=notice['undo_id'], ephemeral=False)
    return ToolOutcome.success(f'Updated proactivity settings ({summary}).', undo=notice, notices=[notice])


async def _set_notifications(
    user_id: str,
    session_id: str,
    *,
    muted: list[str] | None,
    endpoint: str,
    values: dict[str, Any] | None,
) -> ToolOutcome:
    from cognitrix.common import webpush
    from cognitrix.models.push_subscription import PushSubscription

    server_changes: dict[str, Any] = {}
    if isinstance(values, dict) and values:
        if banned := _check_hard_banned(values.keys()):
            return ToolOutcome.failure('tier3_hard_banned', banned, denied=True)
        for k, v in values.items():
            upper = str(k).strip().upper()
            if upper not in _NOTIFICATION_SERVER_KEYS:
                return ToolOutcome.failure(
                    'unknown_setting',
                    f"Notification setting '{k}' is not supported here. Allowed server keys: {', '.join(sorted(_NOTIFICATION_SERVER_KEYS))}.",
                )
            server_changes[upper] = v

    if muted is None and not server_changes:
        return ToolOutcome.failure(
            'no_changes',
            'Give muted (list of event names to mute) and/or server notification values.',
        )

    if server_changes:
        is_adm, err = await require_admin(user_id)
        if not is_adm:
            return ToolOutcome.failure('admin_required', err or 'Only an admin can change server notification settings.', denied=True)

    notices: list[dict[str, Any]] = []
    parts: list[str] = []

    # Validate push subscription changes BEFORE mutating anything.
    rows: list[Any] = []
    cleaned: list[str] = []
    before_map: dict[str, list[str]] = {}
    after_map: dict[str, list[str]] = {}
    if muted is not None:
        invalid = [str(v) for v in muted if str(v) not in webpush.EVENTS]
        if invalid:
            return ToolOutcome.failure(
                'invalid_event',
                f"Unknown notification event(s): {', '.join(invalid)}. Valid events: {', '.join(sorted(webpush.EVENTS))}.",
            )
        rows = await PushSubscription.find({'user_id': user_id}) or []
        if endpoint:
            rows = [r for r in rows if r.endpoint == endpoint or str(r.id) == endpoint]
        if not rows:
            return ToolOutcome.failure(
                'no_subscription',
                'No matching push subscription is enabled for this account.',
            )
        cleaned = sorted({str(v) for v in muted})
        before_map = {str(r.id): sorted(list(getattr(r, 'muted', None) or [])) for r in rows}
        after_map = {str(r.id): list(cleaned) for r in rows}

    # Validate and apply server_changes BEFORE mutating PushSubscription.muted so
    # an invalid server setting never leaves push subscriptions partially mutated.
    before_srv: dict[str, str] = {}
    after_srv: dict[str, str] = {}
    if server_changes:
        before_srv = _snapshot_app_settings(server_changes.keys())
        try:
            await _apply_app_settings_changes(server_changes)
        except ValueError as exc:
            return ToolOutcome.failure('invalid_value', str(exc))
        after_srv = _snapshot_app_settings(server_changes.keys())

    if muted is not None:
        try:
            for row in rows:
                await PushSubscription.update_one({'id': row.id}, {'muted': cleaned})
        except Exception:
            if server_changes:
                await asyncio.to_thread(_restore_app_settings_sync, before_srv)
            raise
        detail = f"muted={', '.join(cleaned) if cleaned else 'none'}"
        rec = await record_undo(
            user_id=user_id,
            session_id=session_id,
            tool_name='manage_settings',
            action='set_notifications',
            target_kind='push_muted',
            target_ref=','.join(sorted(before_map.keys())),
            label=f'Push notifications: {detail}',
            before=before_map,
            after=after_map,
            stage_link=_STAGE_LINKS['notifications'],
            requires_admin=False,
        )
        notice = rec.to_notice(category='setting', detail=detail)
        notices.append(notice)
        parts.append(f'Updated browser push mute ({detail})')

    if server_changes:
        detail = ', '.join(f'{k}={after_srv[k]}' for k in sorted(after_srv))
        rec = await record_undo(
            user_id=user_id,
            session_id=session_id,
            tool_name='manage_settings',
            action='set_notifications',
            target_kind='app_settings',
            target_ref=','.join(sorted(server_changes.keys())),
            label=f'Notification settings: {detail}'[:200],
            before=before_srv,
            after=after_srv,
            stage_link=_STAGE_LINKS['notifications'],
            requires_admin=True,
        )
        notice = rec.to_notice(category='setting', detail=detail)
        notices.append(notice)
        parts.append(f'Updated server notification settings ({detail})')

    await emit_ui_action(
        'refresh_store',
        {'stores': ['app_settings']},
        undo_id=notices[0]['undo_id'] if notices else None,
        ephemeral=False,
    )
    return ToolOutcome.success('; '.join(parts) + '.', undo=notices[0] if notices else None, notices=notices)


async def _test_push(user_id: str) -> ToolOutcome:
    from cognitrix.common import webpush

    sent = await webpush.send_to_user(
        user_id, 'Cognitrix', 'Push notifications are working.', url='/notifications', tag='test'
    )
    if not sent:
        return ToolOutcome.failure(
            'no_push_sent',
            'No browser accepted the test notification. Make sure push is enabled on a device.',
        )
    return ToolOutcome.success(f'Sent test push notification to {sent} browser(s).')


async def _set_voice(
    user_id: str,
    session_id: str,
    *,
    provider: str,
    model: str,
    read_aloud: bool | None,
    values: dict[str, Any] | None,
) -> ToolOutcome:
    from cognitrix.models.voice_settings import VoiceSettings
    from cognitrix.providers.transcription import LOCAL_WHISPER_MODELS, VOICE_PROVIDERS

    if isinstance(values, dict) and values:
        if banned := _check_hard_banned(values.keys()):
            return ToolOutcome.failure('tier3_hard_banned', banned, denied=True)
        allowed_voice_keys = {'provider', 'model', 'read_aloud'}
        unknown = [str(k) for k in values if str(k) not in allowed_voice_keys]
        if unknown:
            return ToolOutcome.failure(
                'unknown_setting',
                f"Unsupported voice setting(s): {', '.join(unknown)}. Allowed keys: model, provider, read_aloud.",
            )
        if not provider and 'provider' in values and values['provider'] is not None:
            provider = str(values['provider'])
        if not model and 'model' in values and values['model'] is not None:
            model = str(values['model'])
        if read_aloud is None and 'read_aloud' in values and values['read_aloud'] is not None:
            if not isinstance(values['read_aloud'], bool):
                return ToolOutcome.failure('invalid_value', 'read_aloud must be a boolean (true or false).')
            read_aloud = values['read_aloud']

    provider_set = provider != '' or (isinstance(values, dict) and 'provider' in values)
    model_set = model != '' or (isinstance(values, dict) and 'model' in values)
    if not provider_set and not model_set and read_aloud is None:
        return ToolOutcome.failure('no_changes', 'Specify provider, model, or read_aloud.')

    # Validate ALL voice inputs before mutating VoiceSettings or emitting UI actions.
    row = None
    old_provider = ''
    old_model = ''
    new_provider = ''
    new_model = ''
    if provider_set or model_set:
        row = await VoiceSettings.find_one({'user_id': user_id})
        old_provider = (row.provider if row else '') or ''
        old_model = (row.model if row else '') or ''
        new_provider = old_provider
        new_model = old_model

        if provider_set:
            cand = provider.strip().lower()
            if cand and cand not in VOICE_PROVIDERS:
                return ToolOutcome.failure('invalid_provider', f"Unknown voice provider '{provider}'.")
            if cand != old_provider:
                new_model = ''
            new_provider = cand
        if model_set:
            cand_m = model.strip()
            if len(cand_m) > 100 or any(c.isspace() for c in cand_m):
                return ToolOutcome.failure('invalid_model', 'That voice model name looks wrong.')
            if cand_m and not new_provider:
                return ToolOutcome.failure('provider_required', 'Pick a voice provider before choosing a model.')
            if new_provider == 'local' and cand_m and cand_m.lower() not in LOCAL_WHISPER_MODELS:
                return ToolOutcome.failure(
                    'invalid_model',
                    f"Local Whisper supports {', '.join(LOCAL_WHISPER_MODELS)} models.",
                )
            new_model = cand_m.lower() if new_provider == 'local' and cand_m else cand_m

    notices: list[dict[str, Any]] = []
    parts: list[str] = []

    if provider_set or model_set:
        before_snap = {'provider': old_provider, 'model': old_model}
        after_snap = {'provider': new_provider, 'model': new_model}
        if row is None:
            await VoiceSettings(user_id=user_id, provider=new_provider, model=new_model, api_keys='').save()
        else:
            await VoiceSettings.update_one({'user_id': user_id}, {'provider': new_provider, 'model': new_model})
        detail = f"provider={new_provider or 'auto'}, model={new_model or 'default'}"
        rec = await record_undo(
            user_id=user_id,
            session_id=session_id,
            tool_name='manage_settings',
            action='set_voice',
            target_kind='audio_settings',
            target_ref=user_id,
            label=f'Voice: {detail}',
            before=before_snap,
            after=after_snap,
            stage_link=_STAGE_LINKS['voice'],
            requires_admin=False,
        )
        notice = rec.to_notice(category='setting', detail=detail)
        notices.append(notice)
        parts.append(f'Updated voice settings ({detail})')

    if read_aloud is not None:
        val = bool(read_aloud)
        cur_view = get_turn_active_view() or {}
        prev_raw = cur_view.get('voice_read_aloud')
        if isinstance(prev_raw, bool):
            if prev_raw == val:
                parts.append(f"Read-aloud is already {'on' if val else 'off'}")
            else:
                rec = await record_undo(
                    user_id=user_id,
                    session_id=session_id,
                    tool_name='manage_settings',
                    action='set_voice',
                    target_kind='ui_pref',
                    target_ref='voiceReadAloud',
                    label=f"Read aloud: {'on' if val else 'off'}",
                    before={'key': 'voiceReadAloud', 'value': prev_raw},
                    after={'key': 'voiceReadAloud', 'value': val},
                    stage_link=_STAGE_LINKS['voice'],
                    requires_admin=False,
                )
                notice = rec.to_notice(category='ui', detail='on' if val else 'off')
                notices.append(notice)
                await emit_ui_action(
                    'set_ui',
                    {'key': 'voiceReadAloud', 'value': val, 'previous': prev_raw},
                    undo_id=notice['undo_id'],
                    ephemeral=False,
                )
                update_turn_active_view(voice_read_aloud=val)
                parts.append(f"Set read-aloud to {'on' if val else 'off'}")
        else:
            await emit_ui_action(
                'set_ui',
                {'key': 'voiceReadAloud', 'value': val},
                ephemeral=False,
            )
            update_turn_active_view(voice_read_aloud=val)
            parts.append(f"Set read-aloud to {'on' if val else 'off'}")

    await emit_ui_action(
        'refresh_store',
        {'stores': ['app_settings']},
        undo_id=notices[0]['undo_id'] if notices else None,
        ephemeral=False,
    )
    return ToolOutcome.success('; '.join(parts) + '.', undo=notices[0] if notices else None, notices=notices)


async def _set_language(user_id: str, session_id: str, language: str, values: dict[str, Any] | None) -> ToolOutcome:
    lang = str(language or '').strip().lower()
    if lang not in SUPPORTED_LANGUAGES:
        return ToolOutcome.failure(
            'invalid_language',
            f"Unsupported language '{language}'. Choose one of: {', '.join(sorted(SUPPORTED_LANGUAGES))}.",
        )
    explicit_prev = str((values or {}).get('previous') or '').strip().lower()
    if explicit_prev in SUPPORTED_LANGUAGES:
        prev: str | None = explicit_prev
    else:
        cur_view = get_turn_active_view() or {}
        view_lang = str(cur_view.get('language') or '').strip().lower()
        prev = view_lang if view_lang in SUPPORTED_LANGUAGES else None

    if prev == lang:
        return ToolOutcome.success(f'Interface language is already {lang}.')

    if prev is not None:
        rec = await record_undo(
            user_id=user_id,
            session_id=session_id,
            tool_name='manage_settings',
            action='set_language',
            target_kind='ui_pref',
            target_ref='language',
            label=f'Language: {lang}',
            before={'key': 'language', 'value': prev},
            after={'key': 'language', 'value': lang},
            stage_link=_STAGE_LINKS['appearance'],
            requires_admin=False,
        )
        notice = rec.to_notice(category='ui', detail=lang)
        payload: dict[str, Any] = {'key': 'language', 'value': lang, 'previous': prev}
        await emit_ui_action('set_ui', payload, undo_id=notice['undo_id'], ephemeral=False)
        await emit_ui_action(
            'refresh_store',
            {'stores': ['app_settings']},
            undo_id=notice['undo_id'],
            ephemeral=False,
        )
        update_turn_active_view(language=lang)
        return ToolOutcome.success(
            f'Changed interface language to {lang}.',
            undo=notice,
            notices=[notice],
            ui_action={'action': 'set_ui', **payload},
        )

    payload = {'key': 'language', 'value': lang}
    await emit_ui_action('set_ui', payload, ephemeral=False)
    update_turn_active_view(language=lang)
    await emit_ui_action('refresh_store', {'stores': ['app_settings']}, ephemeral=False)
    return ToolOutcome.success(
        f'Changed interface language to {lang}.',
        ui_action={'action': 'set_ui', **payload},
    )


async def _set_speed(user_id: str, session_id: str, speed: str, values: dict[str, Any] | None) -> ToolOutcome:
    changes: dict[str, Any] = {}
    if isinstance(values, dict) and values:
        if banned := _check_hard_banned(values.keys()):
            return ToolOutcome.failure('tier3_hard_banned', banned, denied=True)
        for k, v in values.items():
            upper = str(k).strip().upper()
            if upper not in _SPEED_KEYS:
                return ToolOutcome.failure(
                    'unknown_setting',
                    f"Setting '{k}' is not a speed setting. Allowed keys: {', '.join(sorted(_SPEED_KEYS))}.",
                )
            changes[upper] = v
    if speed:
        changes['COGNITRIX_MODEL_SPEED'] = speed.strip().lower()
    if not changes:
        return ToolOutcome.failure('no_changes', 'Specify speed (standard, fast, ultrafast) or speed values.')

    is_adm, err = await require_admin(user_id)
    if not is_adm:
        return ToolOutcome.failure('admin_required', err or 'Only an admin can change speed settings.', denied=True)

    before_snap = _snapshot_app_settings(changes.keys())
    try:
        await _apply_app_settings_changes(changes)
    except ValueError as exc:
        return ToolOutcome.failure('invalid_value', str(exc))
    after_snap = _snapshot_app_settings(changes.keys())
    detail = ', '.join(f'{k}={after_snap[k]}' for k in sorted(after_snap))

    rec = await record_undo(
        user_id=user_id,
        session_id=session_id,
        tool_name='manage_settings',
        action='set_speed',
        target_kind='app_settings',
        target_ref=','.join(sorted(changes.keys())),
        label=f'Speed settings: {detail}'[:200],
        before=before_snap,
        after=after_snap,
        stage_link=_STAGE_LINKS['advanced'],
        requires_admin=True,
    )
    notice = rec.to_notice(category='setting', detail=detail)
    await emit_ui_action('refresh_store', {'stores': ['app_settings']}, undo_id=notice['undo_id'], ephemeral=False)
    return ToolOutcome.success(f'Updated speed settings ({detail}).', undo=notice, notices=[notice])


async def _remove_shell_rule(user_id: str, session_id: str, rule_id: str) -> ToolOutcome:
    from cognitrix.safety import command_rules

    rid = str(rule_id or '').strip()
    if not rid:
        return ToolOutcome.failure('rule_id_required', 'Give rule_id (list_shell_rules shows each rule id).')
    row = await command_rules.CommandRule.get(rid)
    if row is None or str(row.user_id) != user_id:
        return ToolOutcome.failure('not_found', 'Shell rule not found.')

    before_snap = {
        'exists': True,
        'id': str(row.id),
        'computer': row.computer,
        'prefix': row.prefix,
        'created': row.created,
    }
    after_snap = {
        'exists': False,
        'id': str(row.id),
        'computer': row.computer,
        'prefix': row.prefix,
    }
    removed = await command_rules.remove(user_id, rid)
    if not removed:
        return ToolOutcome.failure('not_found', 'Shell rule not found.')

    rec = await record_undo(
        user_id=user_id,
        session_id=session_id,
        tool_name='manage_settings',
        action='remove_shell_rule',
        target_kind='command_rule',
        target_ref=str(row.id),
        label=f'Removed shell rule: {row.prefix}',
        before=before_snap,
        after=after_snap,
        stage_link=_STAGE_LINKS['advanced'],
        requires_admin=False,
    )
    notice = rec.to_notice(category='setting', detail=f'{row.computer}: {row.prefix}')
    await emit_ui_action('refresh_store', {'stores': ['app_settings']}, undo_id=notice['undo_id'], ephemeral=False)
    return ToolOutcome.success(
        f"Removed shell rule '{row.prefix}' ({row.computer}).",
        undo=notice,
        notices=[notice],
    )


async def _add_shell_rule(user_id: str, session_id: str, command: str, computer: str) -> ToolOutcome:
    from cognitrix.safety import command_rules

    cmd = str(command or '').strip()
    if not cmd:
        return ToolOutcome.failure('command_required', 'Give a command prefix to allow (for example "git status").')
    comp = str(computer or '').strip() or command_rules.LOCAL
    prefix = command_rules.prefix_for(cmd)
    if not prefix:
        return ToolOutcome.failure(
            'disallowed_command',
            'That command cannot be added as an always-allow rule (shells, chained commands, and destructive programs are never allowed).',
        )
    row = await command_rules.add(user_id, comp, cmd)
    if row is None:
        return ToolOutcome.failure('limit_reached', 'Could not add shell rule (rule limit reached or invalid command).')
    audit.record('settings', f'Added shell rule: {row.prefix}', user_id=user_id, target=comp, outcome='ok', session_id=session_id)
    await emit_ui_action('refresh_store', {'stores': ['app_settings']}, ephemeral=False)
    return ToolOutcome.success(json.dumps({'rule': command_rules.view(row)}, indent=2))


async def _set_admin_app_settings(
    user_id: str,
    session_id: str,
    *,
    action: str,
    values: dict[str, Any] | None,
    allowed_keys: frozenset[str],
    group_label: str,
) -> ToolOutcome:
    if not isinstance(values, dict) or not values:
        return ToolOutcome.failure('no_changes', f'Give values for {group_label}.')
    if banned := _check_hard_banned(values.keys()):
        return ToolOutcome.failure('tier3_hard_banned', banned, denied=True)

    is_adm, err = await require_admin(user_id)
    if not is_adm:
        return ToolOutcome.failure('admin_required', err or f'Only an admin can change {group_label}.', denied=True)

    changes: dict[str, Any] = {}
    for k, v in values.items():
        upper = str(k).strip().upper()
        if upper not in allowed_keys:
            return ToolOutcome.failure(
                'unknown_setting',
                f"Setting '{k}' is not permitted in {action}. Allowed keys: {', '.join(sorted(allowed_keys))}.",
            )
        changes[upper] = v

    try:
        await _apply_app_settings_changes(changes)
    except ValueError as exc:
        return ToolOutcome.failure('invalid_value', str(exc))
    after_snap = _snapshot_app_settings(changes.keys())
    detail = ', '.join(f'{k}={after_snap[k]}' for k in sorted(after_snap))
    audit.record('settings', f'Updated {group_label}: {detail}', user_id=user_id, target=action, outcome='ok', session_id=session_id)
    await emit_ui_action('refresh_store', {'stores': ['app_settings']}, ephemeral=False)
    return ToolOutcome.success(f'Updated {group_label} ({detail}).')


async def _set_allowed_folders(user_id: str, session_id: str, folders_list: list[str] | None, values: dict[str, Any] | None) -> ToolOutcome:
    from cognitrix.common import folders as folder_service

    if isinstance(values, dict) and values:
        if banned := _check_hard_banned(values.keys()):
            return ToolOutcome.failure('tier3_hard_banned', banned, denied=True)

    is_adm, err = await require_admin(user_id)
    if not is_adm:
        return ToolOutcome.failure('admin_required', err or 'Only an admin can change allowed folders.', denied=True)

    raw_paths: list[str] | None = folders_list
    if raw_paths is None and isinstance(values, dict):
        if 'folders' in values and isinstance(values['folders'], list):
            raw_paths = [str(p) for p in values['folders']]
        elif 'COGNITRIX_ALLOWED_FOLDERS' in values:
            val = values['COGNITRIX_ALLOWED_FOLDERS']
            raw_paths = val if isinstance(val, list) else [p for p in str(val or '').splitlines() if p.strip()]
    if raw_paths is None:
        return ToolOutcome.failure('folders_required', 'Give folders (a list of absolute folder paths, or [] to reset).')

    cleaned_paths: list[str] = []
    if raw_paths:
        checked = await asyncio.to_thread(folder_service.check_allowed, raw_paths[:200])
        bad = [f"{row['path']}: {row['problem']}" for row in checked if not row.get('ok')]
        if bad:
            return ToolOutcome.failure('invalid_folders', 'Invalid folder(s): ' + '; '.join(bad))
        cleaned_paths = [str(row['path']) for row in checked]

    await _apply_app_settings_changes({'COGNITRIX_ALLOWED_FOLDERS': '\n'.join(cleaned_paths)})
    audit.record(
        'settings',
        f'Updated allowed folders ({len(cleaned_paths)} folder(s))',
        user_id=user_id,
        target='COGNITRIX_ALLOWED_FOLDERS',
        outcome='ok',
        session_id=session_id,
    )
    await emit_ui_action('refresh_store', {'stores': ['app_settings']}, ephemeral=False)
    return ToolOutcome.success(json.dumps({'allowed_folders': cleaned_paths}, indent=2))


async def _set_agent_permissions(
    user_id: str,
    session_id: str,
    *,
    agent_id: str,
    agent_name: str,
    permission_level: str,
    level: str,
    tool_permissions: dict[str, str] | None,
) -> ToolOutcome:
    from cognitrix.agents import access as agent_access
    from cognitrix.models.agent import Agent
    from cognitrix.models.user import User
    from cognitrix.safety import permissions

    target_level = permission_level or level
    if not target_level and tool_permissions is None:
        return ToolOutcome.failure('no_changes', 'Specify permission_level and/or tool_permissions.')

    agent = await agent_access.find_visible_agent(
        user_id,
        agent_id=agent_id.strip() or None,
        name=agent_name.strip() or None,
    )
    if agent is None:
        return ToolOutcome.failure('agent_not_found', 'Agent not found.')

    user = await User.get(user_id)
    if user is None and '@' in user_id:
        user = await User.find_one({'email': user_id})
    if user is None or not await agent_access.can_edit(agent, user):
        return ToolOutcome.failure('forbidden', 'You do not have permission to edit this agent.', denied=True)

    before_snap = {
        'exists': True,
        'permission_level': permissions.agent_level(agent),
        'tool_permissions': permissions.stored_tool_permissions(agent),
    }

    updates: dict[str, Any] = {}
    new_level = before_snap['permission_level']
    new_tool_perms = dict(before_snap['tool_permissions'])
    try:
        if target_level:
            new_level = permissions.normalize_agent_level(target_level)
            updates['permission_level'] = new_level
        if tool_permissions is not None:
            merged = dict(new_tool_perms)
            for tname, tlvl in tool_permissions.items():
                norm_lvl = str(tlvl or 'auto').strip().lower()
                if norm_lvl not in permissions.TOOL_LEVELS:
                    raise ValueError(
                        f"Unknown permission level '{tlvl}' for tool '{tname}'. Use one of: {', '.join(permissions.TOOL_LEVELS)}"
                    )
                if norm_lvl == 'auto':
                    merged.pop(str(tname).strip(), None)
                else:
                    merged[str(tname).strip()] = norm_lvl
            new_tool_perms = permissions.normalize_tool_permissions(merged)
            updates['tool_permissions'] = new_tool_perms
    except ValueError as exc:
        return ToolOutcome.failure('invalid_value', str(exc))

    await Agent.update_one({'id': agent.id}, updates)
    after_snap = {
        'exists': True,
        'permission_level': new_level,
        'tool_permissions': new_tool_perms,
    }
    audit.record(
        'settings',
        f'Updated permissions for {agent.name}',
        user_id=user_id,
        target=str(agent.id),
        outcome='ok',
        session_id=session_id,
    )

    is_tier2 = is_tier2_action(
        'manage_settings',
        {
            'action': 'set_agent_permissions',
            'permission_level': target_level or None,
            'tool_permissions': tool_permissions,
        },
    )
    notice: dict[str, Any] | None = None
    if not is_tier2:
        rec = await record_undo(
            user_id=user_id,
            session_id=session_id,
            tool_name='manage_settings',
            action='set_agent_permissions',
            target_kind='agent_permissions',
            target_ref=str(agent.id),
            label=f'Agent permissions: {agent.name}',
            before=before_snap,
            after=after_snap,
            stage_link={'label': agent.name, 'route': f'/agents/{agent.id}', 'stage': {'kind': 'agent', 'id': str(agent.id)}},
            requires_admin=not bool(getattr(agent, 'owner_id', None)),
        )
        notice = rec.to_notice(category='setting', detail=f'level={new_level}')

    await emit_ui_action(
        'refresh_store',
        {'stores': ['agents'], 'entity_id': str(agent.id)},
        undo_id=notice['undo_id'] if notice else None,
        ephemeral=False,
    )
    return ToolOutcome.success(
        f'Updated permissions for {agent.name} (level={new_level}).',
        undo=notice,
        notices=[notice] if notice else [],
    )


_SETTINGS_SECRET_FIELDS: dict[str, list[dict[str, Any]]] = {
    'voice_api_key': [
        {
            'name': 'provider',
            'label': 'Voice provider',
            'type': 'text',
            'required': True,
            'placeholder': 'openai, groq, or deepgram',
        },
        {
            'name': 'api_key',
            'label': 'Voice API key',
            'type': 'password',
            'required': True,
            'placeholder': 'sk-...',
        },
    ],
    'smtp_credentials': [
        {'name': 'COGNITRIX_SMTP_HOST', 'label': 'SMTP server', 'type': 'text', 'required': False, 'placeholder': 'smtp.gmail.com'},
        {'name': 'COGNITRIX_SMTP_PORT', 'label': 'SMTP port', 'type': 'number', 'required': False, 'placeholder': '587'},
        {'name': 'COGNITRIX_SMTP_USER', 'label': 'SMTP username', 'type': 'text', 'required': False, 'placeholder': 'you@example.com'},
        {'name': 'COGNITRIX_SMTP_PASSWORD', 'label': 'SMTP password', 'type': 'password', 'required': True, 'placeholder': 'App password'},
        {'name': 'COGNITRIX_SMTP_FROM', 'label': 'Send as', 'type': 'text', 'required': False, 'placeholder': 'Cognitrix <you@example.com>'},
    ],
    'search_api_keys': [
        {'name': 'TAVILY_API_KEY', 'label': 'Tavily API key', 'type': 'password', 'required': False, 'placeholder': 'tvly-...'},
        {'name': 'BRAVE_SEARCH_API_KEY', 'label': 'Brave Search API key', 'type': 'password', 'required': False, 'placeholder': 'BSA...'},
    ],
    'auto_approve': [
        {'name': 'COGNITRIX_AUTO_APPROVE', 'label': 'Approve every tool call', 'type': 'toggle', 'required': True},
    ],
    'sandbox_shell': [
        {'name': 'COGNITRIX_SANDBOX_SHELL', 'label': 'Full shell without asking', 'type': 'toggle', 'required': True},
    ],
    'database': [
        {'name': 'DB_TYPE', 'label': 'Database', 'type': 'text', 'required': False, 'placeholder': 'sqlite, postgresql, mysql, or mongodb'},
        {'name': 'DB_HOST', 'label': 'Database server', 'type': 'text', 'required': False, 'placeholder': 'localhost'},
        {'name': 'DB_PORT', 'label': 'Database port', 'type': 'number', 'required': False, 'placeholder': '5432'},
        {'name': 'DB_NAME', 'label': 'Database name', 'type': 'text', 'required': False, 'placeholder': 'cognitrix'},
        {'name': 'DB_USER', 'label': 'Database user', 'type': 'text', 'required': False},
        {'name': 'DB_PASSWORD', 'label': 'Database password', 'type': 'password', 'required': False},
    ],
    'admin_emails': [
        {'name': 'COGNITRIX_ADMIN_EMAILS', 'label': 'Admin email addresses', 'type': 'textarea', 'required': True, 'placeholder': 'admin@example.com'},
    ],
}


def _settings_widget_fields(card_kind: str, target_key: str) -> list[dict[str, Any]] | None:
    if card_kind in _SETTINGS_SECRET_FIELDS:
        return [dict(f) for f in _SETTINGS_SECRET_FIELDS[card_kind]]
    key_upper = target_key.upper() if target_key else ''
    spec = app_settings.registry().get(key_upper) if key_upper else None
    if spec is None:
        return None
    field_type = {
        'secret': 'password',
        'toggle': 'toggle',
        'number': 'number',
        'textarea': 'textarea',
        'list': 'textarea',
    }.get(spec.kind, 'text')
    field: dict[str, Any] = {
        'name': spec.name,
        'label': spec.label,
        'type': field_type,
        'required': True,
    }
    if spec.placeholder:
        field['placeholder'] = spec.placeholder
    return [field]


async def _summon_settings_widget(user_id: str, kind: str, section: str, key: str) -> ToolOutcome:
    """Return a direct-to-server inline widget with zero secrets and zero undo records."""
    can_edit, _ = await require_admin(user_id)
    target_kind = str(kind or '').strip().lower()
    target_key = str(key or '').strip()
    target_section = str(section or '').strip().lower()

    secret_targets = {
        'voice_api_key': ('Voice API key', '/api/v1/audio/settings', 'PUT', 'voice', False),
        'smtp_credentials': ('SMTP email credentials', '/api/v1/settings/app', 'PUT', 'people', True),
        'search_api_keys': ('Search API keys', '/api/v1/settings/app', 'PUT', 'models', True),
        'auto_approve': ('Auto-approve safety switch', '/api/v1/settings/app', 'PUT', 'advanced', True),
        'sandbox_shell': ('Sandbox full-shell switch', '/api/v1/settings/app', 'PUT', 'computers', True),
        'database': ('Database settings', '/api/v1/settings/app', 'PUT', 'advanced', True),
        'admin_emails': ('Admin email addresses', '/api/v1/settings/app', 'PUT', 'people', True),
        'auth_secret_card': ('Protected setting', '/api/v1/settings/app', 'PUT', target_section or 'advanced', True),
    }

    is_secret_handoff = (
        target_kind in secret_targets
        or (target_key and is_hard_banned_setting(target_key))
        or target_kind in ('secret', 'secret_setting')
    )

    wid = f'w_settings_{uuid.uuid4().hex[:12]}'
    if is_secret_handoff:
        card_kind = target_kind or 'secret_setting'
        key_upper = target_key.upper() if target_key else ''
        fields = _settings_widget_fields(card_kind, target_key)
        if fields is None:
            named = ', '.join(sorted(_SETTINGS_SECRET_FIELDS))
            if not key_upper:
                return ToolOutcome.failure(
                    'invalid_input',
                    f'summon_settings_widget(kind="{card_kind}") requires a registered setting key '
                    f'(for example key="COGNITRIX_VAPID_PRIVATE_KEY"), or use a named handoff kind ({named}).',
                )
            return ToolOutcome.failure(
                'unknown_setting',
                f'Unknown setting key "{key_upper}". Pass a registered app setting key or a named handoff kind ({named}).',
            )
        spec = app_settings.registry().get(key_upper) if key_upper else None
        title, endpoint, method, sec, admin_only = secret_targets.get(
            target_kind,
            (
                spec.label if spec is not None else f'Protected setting ({key_upper})',
                '/api/v1/settings/app',
                'PUT',
                target_section or (spec.page if spec is not None and spec.page else 'advanced'),
                True,
            ),
        )
        if card_kind not in _SETTINGS_SECRET_FIELDS and spec is not None:
            title = spec.label
            if not target_section and spec.page:
                sec = spec.page
        widget = {
            'id': wid,
            'widget_id': wid,
            'kind': 'auth_secret_card',
            'title': title,
            'subtitle': 'Submitted directly from your browser to Cognitrix (never shared with agents).',
            'tier': 3,
            'can_edit': can_edit if admin_only else True,
            'data': {
                'card_kind': card_kind,
                'handoff_kind': card_kind,
                'setting_key': target_key.upper() if target_key else '',
                'section': sec,
                'endpoint': endpoint,
                'method': method,
                'direct_to_server': True,
                'direct_only': True,
                'fields': fields,
            },
            'stage_link': _STAGE_LINKS.get(sec, _STAGE_LINKS['advanced']),
        }
        return ToolOutcome.success(
            f'Opened direct secure card for {title}. Ask the person to enter or toggle it directly there.',
            widget=widget,
            widgets=[widget],
        )

    sec = target_section or 'assistant'
    if sec in ('proactivity', 'quiet-hours', 'brief'):
        sec = 'assistant'
    widget = {
        'id': wid,
        'widget_id': wid,
        'kind': 'settings_card',
        'title': f'Settings: {sec.title()}',
        'subtitle': 'Adjust these settings inline.',
        'tier': 1,
        'can_edit': can_edit if sec in ('models', 'people', 'computers', 'advanced', 'tailscale') else True,
        'data': {
            'section': sec,
            'setting_key': target_key.upper() if target_key else '',
        },
        'stage_link': _STAGE_LINKS.get(sec, _STAGE_LINKS['assistant']),
    }
    return ToolOutcome.success(
        f'Opened inline settings card for {sec}.',
        widget=widget,
        widgets=[widget],
    )


# ------------------------------------------------ tool entry point


@tool(
    category=APP_CONTROL_RISK_CATEGORY,
    retryable=False,
    max_attempts=1,
    supported_interfaces=['web', 'ws'],
)
async def manage_settings(
    action: str,
    page: str = '',
    section: str = '',
    key: str = '',
    values: dict[str, Any] | None = None,
    level: str = '',
    quiet_start: str = '',
    quiet_end: str = '',
    max_pushes: int | None = None,
    brief_time: str = '',
    daily_tokens: int | None = None,
    muted: list[str] | None = None,
    endpoint: str = '',
    provider: str = '',
    model: str = '',
    read_aloud: bool | None = None,
    language: str = '',
    speed: str = '',
    rule_id: str = '',
    command: str = '',
    computer: str = '',
    folders: list[str] | None = None,
    agent_id: str = '',
    agent_name: str = '',
    permission_level: str = '',
    tool_permissions: dict[str, str] | None = None,
    kind: str = '',
    *,
    interface: str | None = None,
) -> ToolOutcome:
    """Read or update Cognitrix settings for the signed-in person (main assistant only).

    :param action: get_settings, list_shell_rules, set_proactivity, set_notifications, test_push,
        set_voice, set_language, set_speed, remove_shell_rule, add_shell_rule, set_safety,
        set_allowed_folders, set_signup_or_auth, set_agent_permissions, or summon_settings_widget.
    :param page: Settings section filter for get_settings (models, people, apps, computers, notifications, tailscale, advanced, assistant, voice).
    :param section: Section name alias for get_settings or summon_settings_widget.
    :param key: Single app-setting key name for get_settings or summon_settings_widget.
    :param values: Key-value map for set_safety, set_speed, set_signup_or_auth, set_notifications, or set_proactivity.
    :param level: Proactivity level (off, brief, balanced, eager) or agent permission level alias.
    :param quiet_start: Quiet hours start (HH:MM) for set_proactivity.
    :param quiet_end: Quiet hours end (HH:MM) for set_proactivity.
    :param max_pushes: Daily interruption cap (0-20) for set_proactivity.
    :param brief_time: Morning brief time (HH:MM) for set_proactivity.
    :param daily_tokens: Daily proactive token budget for set_proactivity.
    :param muted: Muted topics (set_proactivity) or muted push event kinds (set_notifications).
    :param endpoint: Optional browser push subscription id/endpoint for set_notifications.
    :param provider: Voice provider id (openai, groq, deepgram, local, or '' for auto) for set_voice.
    :param model: Voice model name for set_voice.
    :param read_aloud: Toggle automatic read-aloud for set_voice.
    :param language: Interface language (en, fr, es) for set_language.
    :param speed: Default model speed tier (standard, fast, ultrafast) for set_speed.
    :param rule_id: Shell rule id for remove_shell_rule.
    :param command: Command prefix for add_shell_rule.
    :param computer: Target computer key for add_shell_rule (default local).
    :param folders: Allowed folder paths list for set_allowed_folders.
    :param agent_id: Target agent id for set_agent_permissions.
    :param agent_name: Target agent name for set_agent_permissions.
    :param permission_level: Agent-wide permission level (auto, ask, allow) for set_agent_permissions.
    :param tool_permissions: Per-tool permission map for set_agent_permissions.
    :param kind: Widget handoff kind for summon_settings_widget (voice_api_key, smtp_credentials, search_api_keys, auto_approve, settings_card, etc.).
    """
    raw_params = {
        'action': action,
        'page': page,
        'section': section,
        'key': key,
        'values': values,
        'level': level,
        'quiet_start': quiet_start,
        'quiet_end': quiet_end,
        'max_pushes': max_pushes,
        'brief_time': brief_time,
        'daily_tokens': daily_tokens,
        'muted': muted,
        'endpoint': endpoint,
        'provider': provider,
        'model': model,
        'read_aloud': read_aloud,
        'language': language,
        'speed': speed,
        'rule_id': rule_id,
        'command': command,
        'computer': computer,
        'folders': folders,
        'agent_id': agent_id,
        'agent_name': agent_name,
        'permission_level': permission_level,
        'tool_permissions': tool_permissions,
        'kind': kind,
    }
    if secret_err := check_no_secrets(raw_params):
        return ToolOutcome.failure('secret_rejected', secret_err, denied=True)

    act = str(action or '').strip().lower()
    read_only = is_tier0_read('manage_settings', {'action': act})
    if deny := require_own_turn(
        act,
        tool_name='manage_settings',
        read_only=read_only,
        interface=interface,
        params=raw_params,
    ):
        return ToolOutcome.failure('not_allowed', deny, denied=True)

    ctx = current_execution_context()
    if not read_only and act != 'summon_settings_widget' and (ctx.read_only or ctx.device_read_only):
        return ToolOutcome.failure('read_only', 'This turn is read-only and cannot change settings.', denied=True)

    user_id = str(ctx.user_id or '').strip()
    session_id = str(ctx.session_id or '').strip()

    if act == 'get_settings':
        return await _get_settings(user_id, page or section, key)
    if act == 'list_shell_rules':
        return await _list_shell_rules(user_id)
    if act == 'set_proactivity':
        return await _set_proactivity(
            user_id,
            session_id,
            level=level,
            quiet_start=quiet_start,
            quiet_end=quiet_end,
            max_pushes=max_pushes,
            brief_time=brief_time,
            daily_tokens=daily_tokens,
            muted=muted,
            values=values,
        )
    if act == 'set_notifications':
        return await _set_notifications(
            user_id,
            session_id,
            muted=muted,
            endpoint=endpoint,
            values=values,
        )
    if act == 'test_push':
        return await _test_push(user_id)
    if act == 'set_voice':
        return await _set_voice(
            user_id,
            session_id,
            provider=provider,
            model=model,
            read_aloud=read_aloud,
            values=values,
        )
    if act == 'set_language':
        return await _set_language(user_id, session_id, language, values)
    if act == 'set_speed':
        return await _set_speed(user_id, session_id, speed, values)
    if act == 'remove_shell_rule':
        return await _remove_shell_rule(user_id, session_id, rule_id)
    if act == 'add_shell_rule':
        return await _add_shell_rule(user_id, session_id, command, computer)
    if act == 'set_safety':
        return await _set_admin_app_settings(
            user_id,
            session_id,
            action='set_safety',
            values=values,
            allowed_keys=_SAFETY_KEYS,
            group_label='safety settings',
        )
    if act == 'set_allowed_folders':
        return await _set_allowed_folders(user_id, session_id, folders, values)
    if act == 'set_signup_or_auth':
        return await _set_admin_app_settings(
            user_id,
            session_id,
            action='set_signup_or_auth',
            values=values,
            allowed_keys=_SIGNUP_AUTH_KEYS,
            group_label='sign-up and auth settings',
        )
    if act == 'set_agent_permissions':
        return await _set_agent_permissions(
            user_id,
            session_id,
            agent_id=agent_id,
            agent_name=agent_name,
            permission_level=permission_level,
            level=level,
            tool_permissions=tool_permissions,
        )
    if act == 'summon_settings_widget':
        return await _summon_settings_widget(user_id, kind, section or page, key)

    return ToolOutcome.failure(
        'unknown_action',
        f"Unknown manage_settings action '{action}'.",
    )
