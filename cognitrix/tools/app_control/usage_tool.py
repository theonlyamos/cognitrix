"""Manage Usage: app self-control tool for usage, budgets, provider health, and helper caps.

Enforces the 4-tier safety model from Option A:
- Tier 0 (reads; also permitted on ``task`` turns): ``get_usage``,
  ``get_limits_and_budgets``, ``provider_health``, ``list_held_messages``.
- Tier 1 (apply + durable undo): ``set_helper_caps`` (personal swarm caps;
  ``COGNITRIX_MAX_HELPERS`` Admin), ``set_backup_model`` (Admin),
  ``lower_spending_cap`` (Admin; strictly rejects raising or removing caps),
  ``cancel_held_message``.
- Tier 2 (person-only device-bound approval via ``app_control`` risk):
  ``set_spending_cap`` (Admin; raising/removing cap or changing mode),
  ``remove_provider_key`` (Admin; NEVER writes an undo record).
- Tier 3 (direct-to-server widget handoff only; zero secrets, zero undo):
  ``summon_provider_key_widget`` (``provider_key_entry``,
  ``chatgpt_plan_signin``, ``vertex_json``, ``composio_key``).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from cognitrix import app_settings, audit, usage
from cognitrix.app_control.bus import emit_ui_action
from cognitrix.app_control.guard import (
    APP_CONTROL_RISK_CATEGORY,
    check_no_secrets,
    redact_secrets,
    require_admin,
    require_own_turn,
)
from cognitrix.app_control.risk import is_tier0_read
from cognitrix.tools.app_control.settings_tool import _apply_app_settings_changes, _snapshot_app_settings
from cognitrix.app_control.undo import AppControlUndo, record_undo, register_restorer
from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome, current_execution_context

logger = logging.getLogger('cognitrix.log')

_SWARM_PERSONAL_KEYS: tuple[str, ...] = (
    'enabled',
    'concurrency',
    'max_workers',
    'token_budget',
    'auto_start',
    'reader_cap',
    'editor_cap',
    'worker_models',
    'worker_effort',
    'blocked_providers',
)

_USAGE_STAGE_LINK = {
    'label': 'Usage & Limits',
    'route': '/settings/usage',
    'stage': {'kind': 'usage', 'focus': 'limits'},
}

_HELPERS_STAGE_LINK = {
    'label': 'Helpers & Swarms',
    'route': '/settings/usage',
    'stage': {'kind': 'usage', 'focus': 'helpers'},
}

_MODELS_STAGE_LINK = {
    'label': 'Models & Keys',
    'route': '/settings/models',
    'stage': {'kind': 'settings', 'section': 'models'},
}

_CONNECTED_APPS_STAGE_LINK = {
    'label': 'Connected apps',
    'route': '/settings/apps',
    'stage': {'kind': 'connections', 'subtab': 'apps'},
}

_WIDGET_HANDOFFS: dict[str, dict[str, Any]] = {
    'provider_key_entry': {
        'title': 'Add model provider API key',
        'endpoint': '/api/v1/providers/keys/{provider}',
        'method': 'PUT',
        'admin_only': True,
        'stage_link': _MODELS_STAGE_LINK,
        'fields': [
            {
                'name': 'api_key',
                'label': 'API key',
                'type': 'password',
                'required': True,
                'placeholder': 'Paste provider API key',
            },
            {
                'name': 'device_only',
                'label': 'Keep on this device only',
                'type': 'toggle',
                'required': False,
            },
        ],
    },
    'chatgpt_plan_signin': {
        'title': 'Sign in with ChatGPT plan',
        'endpoint': '/api/v1/providers/chatgpt/plan/sign-in',
        'method': 'POST',
        'admin_only': True,
        'stage_link': _MODELS_STAGE_LINK,
        'fields': [
            {
                'name': 'new_account',
                'label': 'Sign in with a different ChatGPT account',
                'type': 'toggle',
                'required': False,
            },
        ],
    },
    'vertex_json': {
        'title': 'Upload Google Vertex AI service-account JSON',
        'endpoint': '/api/v1/providers/keys/vertex',
        'method': 'PUT',
        'admin_only': True,
        'stage_link': _MODELS_STAGE_LINK,
        'fields': [
            {
                'name': 'api_key',
                'label': 'Service-account JSON',
                'type': 'textarea',
                'required': True,
                'placeholder': '{"type": "service_account", ...}',
            },
            {
                'name': 'device_only',
                'label': 'Keep on this device only',
                'type': 'toggle',
                'required': False,
            },
        ],
    },
    'composio_key': {
        'title': 'Add Composio API key',
        'endpoint': '/api/v1/mcp/composio/key',
        'method': 'PUT',
        'admin_only': False,
        'stage_link': _CONNECTED_APPS_STAGE_LINK,
        'fields': [
            {
                'name': 'api_key',
                'label': 'Composio API key',
                'type': 'password',
                'required': True,
                'placeholder': 'Paste your Composio API key',
            },
        ],
    },
    'sandbox_plan_signin': {
        'title': 'Connect coding agent CLI plan in sandbox',
        'endpoint': '/api/v1/computer/sandbox/plan-signins/{provider}',
        'method': 'PUT',
        'admin_only': False,
        'stage_link': _MODELS_STAGE_LINK,
        'fields': [
            {
                'name': 'token',
                'label': 'Plan sign-in token',
                'type': 'password',
                'required': True,
                'placeholder': 'Paste your CLI setup token',
            },
        ],
    },
}


# ------------------------------------------------ domain undo restorers & readers


# `token_budget` starts with `token_`, which undo's secret scrubber redacts as
# a credential key. Store it under a non-secret snapshot key so undo and drift
# checks preserve the exact integer budget.
_SWARM_SNAPSHOT_ENCODE: dict[str, str] = {'token_budget': 'swarm_budget'}
_SWARM_SNAPSHOT_DECODE: dict[str, str] = {'swarm_budget': 'token_budget'}


def _encode_swarm_snapshot(data: dict[str, Any]) -> dict[str, Any]:
    return {_SWARM_SNAPSHOT_ENCODE.get(k, k): v for k, v in data.items()}


def _decode_swarm_snapshot(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in data.items():
        real_key = _SWARM_SNAPSHOT_DECODE.get(k, k)
        if real_key in _SWARM_PERSONAL_KEYS:
            out[real_key] = v
    return out


async def _read_swarm_settings_state(record: AppControlUndo) -> dict[str, Any]:
    from cognitrix.swarms import service as swarm_service

    after = _decode_swarm_snapshot(record.after_data())
    keys = list(after.keys()) if after else list(_SWARM_PERSONAL_KEYS)
    pub = swarm_service.public_settings(await swarm_service.get_settings(record.user_id))
    return _encode_swarm_snapshot({k: pub.get(k) for k in sorted(set(keys)) if k in _SWARM_PERSONAL_KEYS})


async def _restore_swarm_settings(record: AppControlUndo) -> dict[str, Any]:
    from cognitrix.swarms import service as swarm_service

    before = _decode_swarm_snapshot(record.before_data())
    if before:
        changes = {
            k: v
            for k, v in before.items()
            if k in _SWARM_PERSONAL_KEYS and not (k == 'token_budget' and v == '***')
        }
        if changes:
            await swarm_service.save_settings(record.user_id, changes)
    return {'refresh_stores': ['swarms', 'app_settings'], 'ui_actions': []}


async def _read_spending_cap_state(record: AppControlUndo) -> dict[str, Any]:
    from cognitrix.usage import caps

    target = str(record.target_ref or record.user_id)
    row = await caps.get_row(target)
    if row is None:
        return {
            'exists': False,
            'user_id': target,
            'mode': 'default',
            'monthly_cost': 0.0,
            'monthly_tokens': 0,
        }
    return {
        'exists': True,
        'user_id': target,
        'mode': str(row.mode or 'default'),
        'monthly_cost': round(float(row.monthly_cost or 0), 2),
        'monthly_tokens': int(row.monthly_tokens or 0),
    }


async def _restore_spending_cap(record: AppControlUndo) -> dict[str, Any]:
    from cognitrix.usage import caps

    before = record.before_data()
    target = str((before.get('user_id') if isinstance(before, dict) else '') or record.target_ref or record.user_id)
    if not isinstance(before, dict) or not before.get('exists'):
        await caps.SpendingCap.delete_many({'user_id': target})
        caps.forget()
    else:
        await caps.save(
            target,
            mode=str(before.get('mode') or 'default'),
            monthly_cost=float(before.get('monthly_cost') or 0.0),
            monthly_tokens=int(before.get('monthly_tokens') or 0),
            by=record.user_id,
        )
    return {'refresh_stores': ['app_settings'], 'ui_actions': []}


async def _read_held_message_state(record: AppControlUndo) -> dict[str, Any]:
    from cognitrix.usage import harness_limits

    item_id = str(record.target_ref or '')
    waiting = harness_limits.waiting_for(record.user_id)
    exists = any(str(w.get('id')) == item_id for w in waiting)
    return {'exists': exists, 'id': item_id}


async def _restore_held_message(record: AppControlUndo) -> dict[str, Any]:
    from cognitrix.usage import harness_limits

    before = record.before_data()
    if not isinstance(before, dict) or not before.get('exists'):
        return {'refresh_stores': ['app_settings'], 'ui_actions': []}

    item_id = str(before.get('id') or record.target_ref or '')
    when = harness_limits.parse_time(before.get('at')) or (datetime.now(UTC) + timedelta(minutes=1))
    now = datetime.now(UTC)
    if when <= now:
        when = now + timedelta(seconds=30)

    restored = {
        'id': item_id or uuid.uuid4().hex[:12],
        'user_key': record.user_id,
        'session_id': str(before.get('session_id') or ''),
        'agent_id': str(before.get('agent_id') or ''),
        'text': str(before.get('text') or ''),
        'at': harness_limits.iso(when),
        'made': str(before.get('made') or harness_limits.iso(now)),
        'turn': int(before.get('turn', -1)),
        'generation': int(before.get('generation', 0)),
        'attempts': int(before.get('attempts', 0)),
    }
    if before.get('provider'):
        restored['provider'] = str(before['provider'])
        restored['model'] = str(before.get('model') or '')

    with harness_limits._locked():
        data = harness_limits._load()
        rows = [w for w in data.get('waiting') or [] if isinstance(w, dict)]
        if not any(str(w.get('id')) == restored['id'] and w.get('user_key') == record.user_id for w in rows):
            rows.append(restored)
            data['waiting'] = rows
            harness_limits._save(data)
    return {'refresh_stores': ['app_settings'], 'ui_actions': []}


def register_restorers() -> None:
    """Register all ``manage_usage`` domain undo restorers and live readers."""
    register_restorer('swarm_settings', _restore_swarm_settings, reader=_read_swarm_settings_state)
    register_restorer('spending_cap', _restore_spending_cap, reader=_read_spending_cap_state)
    register_restorer('held_message', _restore_held_message, reader=_read_held_message_state)


register_restorers()


# ------------------------------------------------ action handlers


async def _get_usage(user_id: str, days: int, group_by: str) -> ToolOutcome:
    from cognitrix.agents import access as agent_access
    from cognitrix.usage import caps

    window = max(1, min(int(days or 30), 365))
    summary = await usage.summary(user_id, window)
    names = await agent_access.visible_agent_names(user_id)
    for row in summary['by_agent']:
        row['agent_name'] = names.get(row['agent_id']) or ('Deleted agent' if row['agent_id'] else 'Other')
    try:
        summary['spending_cap'] = await caps.status(user_id)
    except Exception:
        summary['spending_cap'] = None

    group = str(group_by or '').strip().lower()
    if group == 'day':
        out = {
            'days': summary['days'],
            'total': summary['total'],
            'by_day': summary['by_day'],
            'spending_cap': summary['spending_cap'],
        }
    elif group == 'agent':
        out = {
            'days': summary['days'],
            'total': summary['total'],
            'by_agent': summary['by_agent'],
            'spending_cap': summary['spending_cap'],
        }
    elif group == 'model':
        out = {
            'days': summary['days'],
            'total': summary['total'],
            'by_model': summary['by_model'],
            'spending_cap': summary['spending_cap'],
        }
    elif group == 'provider':
        out = {
            'days': summary['days'],
            'total': summary['total'],
            'by_provider': summary['by_provider'],
            'spending_cap': summary['spending_cap'],
        }
    else:
        out = summary

    return ToolOutcome.success(json.dumps(redact_secrets(out), indent=2))


async def _get_limits_and_budgets(user_id: str, target_user_id: str) -> ToolOutcome:
    from cognitrix.swarms import service as swarm_service
    from cognitrix.tools.utils import HostProcessMode, signed_in_host_process_mode
    from cognitrix.usage import caps, harness_limits

    is_adm, _ = await require_admin(user_id)
    target = user_id
    if target_user_id and str(target_user_id).strip() != user_id:
        if not is_adm:
            return ToolOutcome.failure(
                'admin_required',
                'Only an admin can inspect another person\'s spending limits.',
                denied=True,
            )
        target = str(target_user_id).strip()

    spending = await caps.status(target) if target != caps.DEFAULT_KEY else None
    default_row = await caps.get_row(caps.DEFAULT_KEY) if is_adm else None
    swarm_pub = swarm_service.public_settings(await swarm_service.get_settings(user_id))
    local = signed_in_host_process_mode() != HostProcessMode.DENY
    cli_snap = harness_limits.snapshot(local=local)

    payload: dict[str, Any] = {
        'spending_cap': spending,
        'swarm_settings': swarm_pub,
        'max_helpers': int(app_settings.get('COGNITRIX_MAX_HELPERS', '10') or 10),
        'backup': {
            'enabled': app_settings.get_bool('COGNITRIX_BACKUP_ON', True),
            'model': app_settings.get('COGNITRIX_BACKUP_MODEL', ''),
        },
        'harness_limits': cli_snap,
        'can_edit_admin': is_adm,
    }
    if default_row is not None:
        payload['default_member_cap'] = {
            'mode': default_row.mode,
            'monthly_cost': round(float(default_row.monthly_cost or 0), 2),
            'monthly_tokens': int(default_row.monthly_tokens or 0),
        }
    return ToolOutcome.success(json.dumps(redact_secrets(payload), indent=2))


async def _provider_health(user_id: str, provider: str, probe: bool) -> ToolOutcome:
    from cognitrix.agents import engines as eng
    from cognitrix.api.routes import providers as providers_route
    from cognitrix.providers import chatgpt_plan, harness
    from cognitrix.tools.utils import host_clis_allowed
    from cognitrix.usage import harness_limits

    prov = str(provider or '').strip().lower()
    cli_key = harness.harness_key(prov) if prov else ''
    builtin_clis = tuple(harness.HARNESSES.keys())
    known_names = (*providers_route.KEY_PROVIDERS, 'chatgpt', *builtin_clis)
    if prov and prov not in providers_route.KEY_PROVIDERS and prov != 'chatgpt' and cli_key not in harness.HARNESSES:
        return ToolOutcome.failure(
            'unknown_provider',
            f"Unknown provider '{provider}'. Known providers: {', '.join(known_names)}.",
        )

    is_single_cli = bool(prov) and cli_key in harness.HARNESSES
    rows: list[dict[str, Any]] = []
    if not is_single_cli:
        targets = [prov] if (prov and prov != 'chatgpt') else ([] if prov == 'chatgpt' else list(providers_route.KEY_PROVIDERS))
        for name in targets:
            row = providers_route._key_row(name)
            if probe and row.get('source') in ('saved', 'local'):
                row['probe'] = await providers_route._async_probe(name)
            rows.append(row)

    chatgpt_info: dict[str, Any] | None = None
    if not prov or prov == 'chatgpt':
        info = await asyncio.to_thread(chatgpt_plan.status)
        owner = info.pop('owner_id', None)
        info['yours'] = bool(owner) and owner == user_id
        if probe and info.get('connected'):
            try:
                models = await chatgpt_plan.list_models()
                info['probe'] = {'ok': True, 'message': f'Works. {len(models)} models on plan.' if models else 'Works.'}
            except Exception as exc:
                info['probe'] = {'ok': False, 'message': str(exc)[:200] or type(exc).__name__}
        chatgpt_info = info

    harness_rows: list[dict[str, Any]] | None = None
    if not prov or is_single_cli:
        cli_targets = [cli_key] if is_single_cli else list(builtin_clis)
        allowed = host_clis_allowed()
        installed_map = await asyncio.to_thread(harness.installed) if allowed else {}
        if probe and allowed:
            to_probe = [k for k in cli_targets if k in installed_map and k in harness_limits.PROBED]
            if to_probe:
                try:
                    await harness_limits.refresh(to_probe, force=True)
                except Exception:
                    logger.debug('Could not probe CLI limits during provider_health', exc_info=True)
        snap = harness_limits.snapshot(local=allowed)
        readings = {c['key']: c for c in (snap.get('clis') or []) if isinstance(c, dict) and c.get('key')}
        harness_rows = []
        for key in cli_targets:
            spec = harness.HARNESSES[key]
            is_installed = key in installed_map
            reading = readings.get(key)
            info = eng.cli_engine(
                key,
                spec.label,
                spec.models,
                installed=is_installed,
                reading=reading,
                reports_limits=key in harness_limits.PROBED,
            )
            default_model = spec.models[0] if spec.models else ''
            limit_state = harness_limits.blocking(key, default_model) if (allowed and is_installed) else {'blocked': False}
            ready = bool(allowed and is_installed and info.get('signed_in') is not False and not limit_state.get('blocked'))
            harness_rows.append({
                'id': key,
                'label': spec.label,
                'harness': True,
                'installed': is_installed,
                'allowed': allowed,
                'ready': ready,
                'signed_in': info.get('signed_in'),
                'plan': info.get('plan') or '',
                'blocked': bool(limit_state.get('blocked')),
                'windows': info.get('windows') or [],
                'error': (reading or {}).get('error') or '',
            })

    payload: dict[str, Any] = {'providers': rows}
    if chatgpt_info is not None:
        payload['chatgpt_plan'] = chatgpt_info
    if harness_rows is not None:
        payload['harnesses'] = harness_rows
    return ToolOutcome.success(json.dumps(redact_secrets(payload), indent=2))


async def _list_held_messages(user_id: str, session_id: str) -> ToolOutcome:
    from cognitrix.usage import harness_limits

    waiting = harness_limits.waiting_for(user_id, session_id.strip() or None)
    return ToolOutcome.success(json.dumps(redact_secrets({'waiting': waiting, 'count': len(waiting)}), indent=2))


async def _set_helper_caps(
    user_id: str,
    session_id: str,
    *,
    enabled: bool | None,
    concurrency: int | None,
    max_workers: int | None,
    token_budget: int | None,
    auto_start: int | None,
    reader_cap: int | None,
    editor_cap: int | None,
    worker_effort: str | None,
    worker_models: dict[str, str] | None,
    blocked_providers: list[str] | None,
    max_helpers: int | None,
) -> ToolOutcome:
    from cognitrix.swarms import service as swarm_service

    personal: dict[str, Any] = {}
    for k, v in (
        ('enabled', enabled),
        ('concurrency', concurrency),
        ('max_workers', max_workers),
        ('token_budget', token_budget),
        ('auto_start', auto_start),
        ('reader_cap', reader_cap),
        ('editor_cap', editor_cap),
        ('worker_effort', worker_effort),
        ('worker_models', worker_models),
        ('blocked_providers', blocked_providers),
    ):
        if v is not None:
            personal[k] = v

    if not personal and max_helpers is None:
        return ToolOutcome.failure(
            'no_changes',
            'Specify at least one helper cap (enabled, concurrency, max_workers, token_budget, auto_start, reader_cap, editor_cap, worker_effort, worker_models, blocked_providers, or max_helpers).',
        )

    max_helpers_str: str | None = None
    if max_helpers is not None:
        is_adm, err = await require_admin(user_id)
        if not is_adm:
            return ToolOutcome.failure(
                'admin_required',
                err or 'Only an admin can change COGNITRIX_MAX_HELPERS.',
                denied=True,
            )
        if isinstance(max_helpers, bool) or (isinstance(max_helpers, float) and not max_helpers.is_integer()):
            return ToolOutcome.failure('invalid_value', 'max_helpers must be an integer between 1 and 50.')
        try:
            max_helpers_int = int(max_helpers)
        except (TypeError, ValueError):
            return ToolOutcome.failure('invalid_value', 'max_helpers must be an integer between 1 and 50.')
        if not 1 <= max_helpers_int <= 50:
            return ToolOutcome.failure('invalid_value', 'max_helpers must be an integer between 1 and 50.')
        max_helpers_str = str(max_helpers_int)
        spec = app_settings.registry().get('COGNITRIX_MAX_HELPERS')
        try:
            app_settings._clean(spec, 'COGNITRIX_MAX_HELPERS', max_helpers_str)
        except ValueError as exc:
            return ToolOutcome.failure('invalid_value', str(exc))

    # Mutate all targets before recording undo rows, rolling back personal caps
    # if applying the server setting fails.
    before_snap: dict[str, Any] = {}
    after_snap: dict[str, Any] = {}
    if personal:
        before_pub = swarm_service.public_settings(await swarm_service.get_settings(user_id))
        before_snap = {k: before_pub.get(k) for k in sorted(personal)}
        try:
            saved = await swarm_service.save_settings(user_id, personal)
        except swarm_service.SwarmError as exc:
            return ToolOutcome.failure(exc.code, exc.message)
        after_pub = swarm_service.public_settings(saved)
        after_snap = {k: after_pub.get(k) for k in sorted(personal)}

    before_srv: dict[str, str] = {}
    after_srv: dict[str, str] = {}
    if max_helpers_str is not None:
        before_srv = _snapshot_app_settings(['COGNITRIX_MAX_HELPERS'])
        try:
            await _apply_app_settings_changes({'COGNITRIX_MAX_HELPERS': max_helpers_str})
        except ValueError as exc:
            if personal:
                await swarm_service.save_settings(user_id, before_snap)
            return ToolOutcome.failure('invalid_value', str(exc))
        after_srv = _snapshot_app_settings(['COGNITRIX_MAX_HELPERS'])

    notices: list[dict[str, Any]] = []
    parts: list[str] = []

    if personal:
        detail = ', '.join(f'{k}={after_snap[k]}' for k in sorted(after_snap))
        rec = await record_undo(
            user_id=user_id,
            session_id=session_id,
            tool_name='manage_usage',
            action='set_helper_caps',
            target_kind='swarm_settings',
            target_ref=user_id,
            label=f'Helper caps: {detail}'[:200],
            before=_encode_swarm_snapshot(before_snap),
            after=_encode_swarm_snapshot(after_snap),
            stage_link=_HELPERS_STAGE_LINK,
            requires_admin=False,
        )
        notice = rec.to_notice(category='setting', detail=detail)
        notices.append(notice)
        parts.append(f'Updated swarm helper caps ({detail})')

    if max_helpers_str is not None:
        detail = f'COGNITRIX_MAX_HELPERS={after_srv["COGNITRIX_MAX_HELPERS"]}'
        rec = await record_undo(
            user_id=user_id,
            session_id=session_id,
            tool_name='manage_usage',
            action='set_helper_caps',
            target_kind='app_settings',
            target_ref='COGNITRIX_MAX_HELPERS',
            label=f'Max helpers: {max_helpers_str}',
            before=before_srv,
            after=after_srv,
            stage_link=_HELPERS_STAGE_LINK,
            requires_admin=True,
        )
        notice = rec.to_notice(category='setting', detail=detail)
        notices.append(notice)
        parts.append(f'Updated server max helpers ({detail})')

    await emit_ui_action(
        'refresh_store',
        {'stores': ['swarms', 'app_settings']},
        undo_id=notices[0]['undo_id'] if notices else None,
        ephemeral=False,
    )
    return ToolOutcome.success('; '.join(parts) + '.', undo=notices[0] if notices else None, notices=notices)


async def _set_backup_model(
    user_id: str,
    session_id: str,
    *,
    backup_on: bool | None,
    backup_model: str | None,
) -> ToolOutcome:
    is_adm, err = await require_admin(user_id)
    if not is_adm:
        return ToolOutcome.failure('admin_required', err or 'Only an admin can change the backup model.', denied=True)

    changes: dict[str, Any] = {}
    if backup_on is not None:
        changes['COGNITRIX_BACKUP_ON'] = bool(backup_on)
    if backup_model is not None:
        text = backup_model.strip()
        if text:
            if ':' not in text or any(c.isspace() for c in text):
                return ToolOutcome.failure(
                    'invalid_backup_model',
                    'backup_model must be formatted as "provider:model" (or "" to use automatic selection).',
                )
            prov_part, _, model_part = text.partition(':')
            if not prov_part.strip() or not model_part.strip():
                return ToolOutcome.failure(
                    'invalid_backup_model',
                    'backup_model must include both provider and model ("provider:model").',
                )
        changes['COGNITRIX_BACKUP_MODEL'] = text

    if not changes:
        return ToolOutcome.failure('no_changes', 'Specify backup_on and/or backup_model.')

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
        tool_name='manage_usage',
        action='set_backup_model',
        target_kind='app_settings',
        target_ref=','.join(sorted(changes.keys())),
        label=f'Backup model: {detail}'[:200],
        before=before_snap,
        after=after_snap,
        stage_link=_MODELS_STAGE_LINK,
        requires_admin=True,
    )
    notice = rec.to_notice(category='setting', detail=detail)
    await emit_ui_action('refresh_store', {'stores': ['app_settings']}, undo_id=notice['undo_id'], ephemeral=False)
    return ToolOutcome.success(f'Updated backup model settings ({detail}).', undo=notice, notices=[notice])


async def _lower_spending_cap(
    user_id: str,
    session_id: str,
    *,
    target_user_id: str,
    mode: str,
    monthly_cost: float | None,
    monthly_tokens: int | None,
) -> ToolOutcome:
    from cognitrix.usage import caps

    is_adm, err = await require_admin(user_id)
    if not is_adm:
        return ToolOutcome.failure('admin_required', err or 'Only an admin can change spending caps.', denied=True)

    if mode and str(mode).strip().lower() != 'custom':
        return ToolOutcome.failure(
            'cannot_raise_cap',
            'lower_spending_cap cannot switch cap mode to none or default. Use set_spending_cap instead.',
            denied=True,
        )
    if monthly_cost is None and monthly_tokens is None:
        return ToolOutcome.failure('no_changes', 'Specify a positive monthly_cost and/or monthly_tokens to lower the cap.')

    target = str(target_user_id or '').strip() or user_id
    row = await caps.get_row(target)
    eff = await caps.effective(target) if target != caps.DEFAULT_KEY else {
        'monthly_cost': round(float(row.monthly_cost or 0), 2) if row else 0.0,
        'monthly_tokens': int(row.monthly_tokens or 0) if row else 0,
    }
    cur_mode = row.mode if row is not None and row.mode in caps.MODES else 'default'
    cur_cost = round(float(row.monthly_cost or 0), 2) if (row is not None and cur_mode == 'custom') else round(float(eff.get('monthly_cost') or 0), 2)
    cur_tokens = int(row.monthly_tokens or 0) if (row is not None and cur_mode == 'custom') else int(eff.get('monthly_tokens') or 0)

    final_cost = cur_cost
    final_tokens = cur_tokens

    if monthly_cost is not None:
        if isinstance(monthly_cost, bool) or not math.isfinite(float(monthly_cost)) or monthly_cost <= 0:
            return ToolOutcome.failure(
                'cannot_remove_cap',
                'lower_spending_cap requires a positive monthly_cost; removing a cap requires set_spending_cap.',
                denied=True,
            )
        new_cost = round(float(monthly_cost), 2)
        if new_cost <= 0:
            return ToolOutcome.failure(
                'cannot_remove_cap',
                'lower_spending_cap requires a monthly_cost of at least $0.01; removing a cap requires set_spending_cap.',
                denied=True,
            )
        if cur_cost > 0 and new_cost >= cur_cost:
            return ToolOutcome.failure(
                'cannot_raise_cap',
                f'Refused: monthly_cost (${new_cost:,.2f}) is not lower than the current cap (${cur_cost:,.2f}). Use set_spending_cap to raise a cap.',
                denied=True,
            )
        final_cost = new_cost

    if monthly_tokens is not None:
        if isinstance(monthly_tokens, bool) or not math.isfinite(float(monthly_tokens)) or monthly_tokens <= 0:
            return ToolOutcome.failure(
                'cannot_remove_cap',
                'lower_spending_cap requires a positive monthly_tokens; removing a cap requires set_spending_cap.',
                denied=True,
            )
        new_tokens = int(monthly_tokens)
        if new_tokens <= 0:
            return ToolOutcome.failure(
                'cannot_remove_cap',
                'lower_spending_cap requires a monthly_tokens of at least 1; removing a cap requires set_spending_cap.',
                denied=True,
            )
        if cur_tokens > 0 and new_tokens >= cur_tokens:
            return ToolOutcome.failure(
                'cannot_raise_cap',
                f'Refused: monthly_tokens ({new_tokens:,}) is not lower than the current cap ({cur_tokens:,}). Use set_spending_cap to raise a cap.',
                denied=True,
            )
        final_tokens = new_tokens

    before_snap = {
        'exists': row is not None,
        'user_id': target,
        'mode': str(row.mode or 'default') if row is not None else 'default',
        'monthly_cost': round(float(row.monthly_cost or 0), 2) if row is not None else 0.0,
        'monthly_tokens': int(row.monthly_tokens or 0) if row is not None else 0,
    }
    saved = await caps.save(
        target,
        mode='custom',
        monthly_cost=final_cost,
        monthly_tokens=final_tokens,
        by=user_id,
    )
    after_snap = {
        'exists': True,
        'user_id': target,
        'mode': str(saved.mode),
        'monthly_cost': round(float(saved.monthly_cost or 0), 2),
        'monthly_tokens': int(saved.monthly_tokens or 0),
    }

    parts = []
    if after_snap['monthly_cost']:
        parts.append(f"${after_snap['monthly_cost']:,.2f}/mo")
    if after_snap['monthly_tokens']:
        parts.append(f"{after_snap['monthly_tokens']:,} tokens/mo")
    detail = ', '.join(parts)
    rec = await record_undo(
        user_id=user_id,
        session_id=session_id,
        tool_name='manage_usage',
        action='lower_spending_cap',
        target_kind='spending_cap',
        target_ref=target,
        label=f'Lowered spending cap ({detail})',
        before=before_snap,
        after=after_snap,
        stage_link=_USAGE_STAGE_LINK,
        requires_admin=True,
    )
    notice = rec.to_notice(category='setting', detail=detail)
    await emit_ui_action('refresh_store', {'stores': ['app_settings']}, undo_id=notice['undo_id'], ephemeral=False)
    return ToolOutcome.success(
        f'Lowered spending cap for {target} to {detail}.',
        undo=notice,
        notices=[notice],
    )


async def _cancel_held_message(user_id: str, session_id: str, item_id: str) -> ToolOutcome:
    from cognitrix.usage import harness_limits

    iid = str(item_id or '').strip()
    if not iid:
        return ToolOutcome.failure('item_id_required', 'Give item_id (list_held_messages shows each held message id).')

    raw_item = next(
        (
            dict(w)
            for w in harness_limits._load().get('waiting') or []
            if isinstance(w, dict) and str(w.get('id')) == iid and str(w.get('user_key')) == user_id
        ),
        None,
    )
    if raw_item is None or not harness_limits.cancel_waiting(user_id, iid):
        return ToolOutcome.failure('not_found', 'Held message not found.')

    before_snap = {
        'exists': True,
        'id': str(raw_item.get('id') or iid),
        'session_id': str(raw_item.get('session_id') or ''),
        'agent_id': str(raw_item.get('agent_id') or ''),
        'text': str(raw_item.get('text') or ''),
        'at': str(raw_item.get('at') or ''),
        'made': str(raw_item.get('made') or ''),
        'provider': str(raw_item.get('provider') or ''),
        'model': str(raw_item.get('model') or ''),
        'turn': int(raw_item.get('turn', -1)),
        'generation': int(raw_item.get('generation', 0)),
        'attempts': int(raw_item.get('attempts', 0)),
    }
    after_snap = {'exists': False, 'id': iid}
    rec = await record_undo(
        user_id=user_id,
        session_id=session_id,
        tool_name='manage_usage',
        action='cancel_held_message',
        target_kind='held_message',
        target_ref=iid,
        label=f'Cancelled held message {iid}',
        before=before_snap,
        after=after_snap,
        stage_link=_USAGE_STAGE_LINK,
        requires_admin=False,
    )
    notice = rec.to_notice(category='setting', detail=f'id={iid}')
    await emit_ui_action('refresh_store', {'stores': ['app_settings']}, undo_id=notice['undo_id'], ephemeral=False)
    return ToolOutcome.success(
        f'Cancelled held message {iid}.',
        undo=notice,
        notices=[notice],
    )


async def _set_spending_cap(
    user_id: str,
    session_id: str,
    *,
    target_user_id: str,
    mode: str,
    monthly_cost: float | None,
    monthly_tokens: int | None,
) -> ToolOutcome:
    from cognitrix.usage import caps

    is_adm, err = await require_admin(user_id)
    if not is_adm:
        return ToolOutcome.failure('admin_required', err or 'Only an admin can change spending caps.', denied=True)

    target = str(target_user_id or '').strip() or user_id
    cap_mode = str(mode or '').strip().lower() or 'custom'
    if cap_mode not in caps.MODES:
        return ToolOutcome.failure('invalid_mode', f"mode must be one of: {', '.join(caps.MODES)}.")

    cost_val = 0.0 if monthly_cost is None else float(monthly_cost)
    tokens_val = 0 if monthly_tokens is None else int(monthly_tokens)
    if cost_val < 0 or tokens_val < 0:
        return ToolOutcome.failure('invalid_value', 'monthly_cost and monthly_tokens must be 0 or more.')

    saved = await caps.save(
        target,
        mode=cap_mode,
        monthly_cost=cost_val,
        monthly_tokens=tokens_val,
        by=user_id,
    )
    audit.record(
        'settings',
        f'Set spending cap for {target}: mode={saved.mode}, cost={saved.monthly_cost}, tokens={saved.monthly_tokens}',
        user_id=user_id,
        target=target,
        outcome='ok',
        session_id=session_id,
    )
    await emit_ui_action('refresh_store', {'stores': ['app_settings']}, ephemeral=False)
    return ToolOutcome.success(
        json.dumps(
            {
                'user_id': target,
                'mode': saved.mode,
                'monthly_cost': round(float(saved.monthly_cost or 0), 2),
                'monthly_tokens': int(saved.monthly_tokens or 0),
            },
            indent=2,
        )
    )


async def _remove_provider_key(user_id: str, session_id: str, provider: str) -> ToolOutcome:
    """Remove a saved provider key (Admin, Tier 2). NEVER writes an undo record."""
    from cognitrix.api.routes import providers as providers_route
    from cognitrix.providers.saved_keys import set_saved_key

    is_adm, err = await require_admin(user_id)
    if not is_adm:
        return ToolOutcome.failure('admin_required', err or 'Only an admin can remove provider keys.', denied=True)

    prov = str(provider or '').strip().lower()
    if prov not in providers_route.KEY_PROVIDERS:
        return ToolOutcome.failure('unknown_provider', f"Unknown provider '{provider}'.")
    if prov in providers_route.KEYLESS:
        return ToolOutcome.failure('keyless_provider', f'{prov} runs locally and has no saved API key.')

    set_saved_key(prov, '')
    providers_route._forget_cached_llms()
    try:
        await providers_route._share()
    except Exception:
        logger.debug('Could not broadcast provider key removal for %s', prov, exc_info=True)

    audit.record(
        'settings',
        f'Removed provider key: {prov}',
        user_id=user_id,
        target=prov,
        outcome='ok',
        session_id=session_id,
    )
    await emit_ui_action('refresh_store', {'stores': ['app_settings', 'chat_model']}, ephemeral=False)
    # Intentionally zero undo snapshot (Tier 3 Secret Isolation Invariant #6).
    return ToolOutcome.success(f'Removed the saved API key for {prov}.')


async def _summon_provider_key_widget(user_id: str, kind: str, provider: str) -> ToolOutcome:
    """Return a Tier 3 auth_secret_card widget with zero secrets and zero undo records."""
    from cognitrix.api.routes import providers as providers_route

    can_edit, _ = await require_admin(user_id)
    prov = str(provider or '').strip().lower()
    handoff = str(kind or '').strip().lower()

    if not handoff:
        if prov == 'chatgpt':
            handoff = 'chatgpt_plan_signin'
        elif prov == 'vertex':
            handoff = 'vertex_json'
        elif prov == 'composio':
            handoff = 'composio_key'
        elif prov in ('claude', 'claude-code', 'codex'):
            handoff = 'sandbox_plan_signin'
        else:
            handoff = 'provider_key_entry'

    if handoff not in _WIDGET_HANDOFFS:
        return ToolOutcome.failure(
            'unknown_widget_kind',
            f"Unknown widget kind '{kind}'. Choose one of: {', '.join(sorted(_WIDGET_HANDOFFS))}.",
        )

    meta = _WIDGET_HANDOFFS[handoff]
    title = meta['title']
    endpoint = meta['endpoint']
    method = meta['method']
    fields = [dict(f) for f in meta['fields']]

    if handoff == 'provider_key_entry':
        allowed_key_providers = sorted(
            p for p in providers_route.KEY_PROVIDERS if p not in providers_route.KEYLESS
        )
        if not prov:
            return ToolOutcome.failure(
                'missing_provider',
                f"Specify which provider needs an API key (e.g. {', '.join(allowed_key_providers[:8])}).",
            )
        if prov not in providers_route.KEY_PROVIDERS or prov in providers_route.KEYLESS:
            return ToolOutcome.failure(
                'invalid_provider',
                f"Provider '{provider}' does not use an API key entry card.",
            )
        title = meta['title'] + f' ({prov})'
        endpoint = endpoint.format(provider=prov)
    elif handoff == 'sandbox_plan_signin':
        cli_map = {'claude': 'claude', 'claude-code': 'claude', 'codex': 'codex'}
        cli = cli_map.get(prov, '')
        if not cli:
            return ToolOutcome.failure(
                'invalid_provider',
                "Specify 'claude-code' (or 'claude') or 'codex' for sandbox CLI plan sign-in.",
            )
        if cli == 'claude':
            prov = 'claude-code'
            title = 'Connect Claude Code plan in sandbox'
            endpoint = '/api/v1/computer/sandbox/plan-signins/claude'
            method = 'PUT'
            fields = [
                {
                    'name': 'token',
                    'label': 'Claude Code setup token',
                    'type': 'password',
                    'required': True,
                    'placeholder': 'sk-ant-oat01-...',
                },
            ]
        else:
            prov = 'codex'
            title = 'Sign in Codex plan in sandbox'
            endpoint = '/api/v1/computer/sandbox/plan-signins/codex/login'
            method = 'POST'
            fields = []
    elif handoff == 'vertex_json':
        prov = 'vertex'
    elif handoff == 'chatgpt_plan_signin':
        prov = 'chatgpt'
    elif handoff == 'composio_key':
        prov = 'composio'

    wid = f'w_provider_{uuid.uuid4().hex[:12]}'
    widget = {
        'id': wid,
        'widget_id': wid,
        'kind': 'auth_secret_card',
        'title': title,
        'subtitle': 'Submitted directly from your browser to Cognitrix (never shared with agents).',
        'tier': 3,
        'can_edit': can_edit if meta.get('admin_only', True) else True,
        'data': {
            'card_kind': handoff,
            'handoff_kind': handoff,
            'provider': prov,
            'endpoint': endpoint,
            'method': method,
            'direct_to_server': True,
            'direct_only': True,
            'fields': fields,
        },
        'stage_link': meta['stage_link'],
    }
    return ToolOutcome.success(
        f"Opened direct secure card ({handoff}) for {prov or 'provider'}. Ask the person to complete it directly there.",
        widget=widget,
        widgets=[widget],
    )


# ------------------------------------------------ tool entry point


@tool(
    category=APP_CONTROL_RISK_CATEGORY,
    retryable=False,
    max_attempts=1,
    supported_interfaces=['web', 'ws', 'task'],
)
async def manage_usage(
    action: str,
    days: int = 30,
    group_by: str = '',
    provider: str = '',
    probe: bool = False,
    session_id: str = '',
    item_id: str = '',
    target_user_id: str = '',
    mode: str = '',
    monthly_cost: float | None = None,
    monthly_tokens: int | None = None,
    backup_on: bool | None = None,
    backup_model: str | None = None,
    enabled: bool | None = None,
    concurrency: int | None = None,
    max_workers: int | None = None,
    token_budget: int | None = None,
    auto_start: int | None = None,
    reader_cap: int | None = None,
    editor_cap: int | None = None,
    worker_effort: str | None = None,
    worker_models: dict[str, str] | None = None,
    blocked_providers: list[str] | None = None,
    max_helpers: int | None = None,
    kind: str = '',
    *,
    interface: str | None = None,
) -> ToolOutcome:
    """Inspect usage, budgets, provider health, and adjust helper or spending caps (main assistant only).

    :param action: get_usage, get_limits_and_budgets, provider_health, list_held_messages,
        set_helper_caps, set_backup_model, lower_spending_cap, cancel_held_message,
        set_spending_cap, remove_provider_key, or summon_provider_key_widget.
    :param days: Lookback window in days (1-365) for get_usage.
    :param group_by: Optional breakdown filter for get_usage (day, agent, model, provider).
    :param provider: Provider id for provider_health, remove_provider_key, or summon_provider_key_widget.
    :param probe: Run a live reachability check during provider_health (default false).
    :param session_id: Optional chat session filter for list_held_messages.
    :param item_id: Held message id for cancel_held_message.
    :param target_user_id: Target user id (or '*' for member default) for spending cap actions.
    :param mode: Spending cap mode (default, custom, none) for set_spending_cap.
    :param monthly_cost: Monthly dollar spending limit.
    :param monthly_tokens: Monthly token spending limit.
    :param backup_on: Enable or disable automatic backup model fallback (Admin).
    :param backup_model: Backup model as "provider:model" or "" for automatic (Admin).
    :param enabled: Enable or disable swarms for set_helper_caps.
    :param concurrency: Max concurrent swarm workers for set_helper_caps.
    :param max_workers: Max workers per swarm for set_helper_caps.
    :param token_budget: Per-swarm token budget for set_helper_caps.
    :param auto_start: Max workers auto-started without review for set_helper_caps.
    :param reader_cap: Per-reader-worker token cap for set_helper_caps.
    :param editor_cap: Per-editor-worker token cap for set_helper_caps.
    :param worker_effort: Default worker effort (auto, low, medium, high, xhigh) for set_helper_caps.
    :param worker_models: Per-kind worker model overrides for set_helper_caps.
    :param blocked_providers: Providers workers should not use for set_helper_caps.
    :param max_helpers: Server-wide COGNITRIX_MAX_HELPERS cap (1-50, Admin).
    :param kind: Direct widget kind for summon_provider_key_widget (provider_key_entry, chatgpt_plan_signin, vertex_json, composio_key).
    """
    raw_params = {
        'action': action,
        'days': days,
        'group_by': group_by,
        'provider': provider,
        'probe': probe,
        'session_id': session_id,
        'item_id': item_id,
        'target_user_id': target_user_id,
        'mode': mode,
        'monthly_cost': monthly_cost,
        'monthly_tokens': monthly_tokens,
        'backup_on': backup_on,
        'backup_model': backup_model,
        'enabled': enabled,
        'concurrency': concurrency,
        'max_workers': max_workers,
        'token_budget': token_budget,
        'auto_start': auto_start,
        'reader_cap': reader_cap,
        'editor_cap': editor_cap,
        'worker_effort': worker_effort,
        'worker_models': worker_models,
        'blocked_providers': blocked_providers,
        'max_helpers': max_helpers,
        'kind': kind,
    }
    if secret_err := check_no_secrets(raw_params):
        return ToolOutcome.failure('secret_rejected', secret_err, denied=True)

    act = str(action or '').strip().lower()
    read_only = is_tier0_read('manage_usage', {'action': act})
    if deny := require_own_turn(
        act,
        tool_name='manage_usage',
        read_only=read_only,
        interface=interface,
        params=raw_params,
    ):
        return ToolOutcome.failure('not_allowed', deny, denied=True)

    ctx = current_execution_context()
    if not read_only and act != 'summon_provider_key_widget' and (ctx.read_only or ctx.device_read_only):
        return ToolOutcome.failure('read_only', 'This turn is read-only and cannot change usage limits.', denied=True)

    user_id = str(ctx.user_id or '').strip()
    active_session_id = str(ctx.session_id or '').strip()

    if act == 'get_usage':
        return await _get_usage(user_id, days, group_by)
    if act == 'get_limits_and_budgets':
        return await _get_limits_and_budgets(user_id, target_user_id)
    if act == 'provider_health':
        return await _provider_health(user_id, provider, probe)
    if act == 'list_held_messages':
        return await _list_held_messages(user_id, session_id)
    if act == 'set_helper_caps':
        return await _set_helper_caps(
            user_id,
            active_session_id,
            enabled=enabled,
            concurrency=concurrency,
            max_workers=max_workers,
            token_budget=token_budget,
            auto_start=auto_start,
            reader_cap=reader_cap,
            editor_cap=editor_cap,
            worker_effort=worker_effort,
            worker_models=worker_models,
            blocked_providers=blocked_providers,
            max_helpers=max_helpers,
        )
    if act == 'set_backup_model':
        return await _set_backup_model(
            user_id,
            active_session_id,
            backup_on=backup_on,
            backup_model=backup_model,
        )
    if act == 'lower_spending_cap':
        return await _lower_spending_cap(
            user_id,
            active_session_id,
            target_user_id=target_user_id,
            mode=mode,
            monthly_cost=monthly_cost,
            monthly_tokens=monthly_tokens,
        )
    if act == 'cancel_held_message':
        return await _cancel_held_message(user_id, active_session_id, item_id)
    if act == 'set_spending_cap':
        return await _set_spending_cap(
            user_id,
            active_session_id,
            target_user_id=target_user_id,
            mode=mode,
            monthly_cost=monthly_cost,
            monthly_tokens=monthly_tokens,
        )
    if act == 'remove_provider_key':
        return await _remove_provider_key(user_id, active_session_id, provider)
    if act == 'summon_provider_key_widget':
        return await _summon_provider_key_widget(user_id, kind, provider)

    return ToolOutcome.failure(
        'unknown_action',
        f"Unknown manage_usage action '{action}'.",
    )
