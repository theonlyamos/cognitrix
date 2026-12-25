"""App self-control tool: ``Manage Skills``.

Inspect and manage personal/shared skills, skill drafts, standing assistant
check-in settings, and manual check-in/brief triggers. Enforces secret-free
skill content (requiring ``{{secret:name}}`` placeholders) and durable undo
snapshots including restorable ``delete_skill``.
"""
from __future__ import annotations

import json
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
from cognitrix.app_control.models import StageLink
from cognitrix.app_control.risk import is_tier0_read
from cognitrix.app_control.undo import AppControlUndo, UndoConflict, record_undo, register_restorer
from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome, current_execution_context

TOOL_NAME = 'manage_skills'

_STAGE_SKILLS = StageLink(
    label='Skills',
    route='/settings/memory#skills',
    stage={'kind': 'settings', 'section': 'memory', 'anchor': 'skills'},
)
_STAGE_ASSISTANT = StageLink(
    label='Assistant',
    route='/settings/assistant',
    stage={'kind': 'settings', 'section': 'assistant'},
)


# ---------------------------------------------------------------------------
# Undo restorers & live readers
# ---------------------------------------------------------------------------


async def _read_personal_skill(record: AppControlUndo) -> dict[str, Any]:
    after = record.after_data()
    before = record.before_data()
    skill_id = str(
        (after if isinstance(after, dict) else {}).get('id')
        or (before if isinstance(before, dict) else {}).get('id')
        or record.target_ref
        or ''
    )
    expected_name = str(
        (after if isinstance(after, dict) else {}).get('name')
        or (before if isinstance(before, dict) else {}).get('name')
        or ''
    )
    return await services.read_personal_skill_state(record.user_id, skill_id, expected_name)


async def _restore_personal_skill(record: AppControlUndo) -> dict[str, Any]:
    before = record.before_data()
    if isinstance(before, dict):
        try:
            await services.restore_personal_skill(record.user_id, before, record.target_ref)
        except services.ServiceError as exc:
            if exc.status == 409 or exc.code == 'conflict':
                raise UndoConflict(exc.message) from None
            raise
    return {'refresh_stores': ['skills'], 'ui_actions': []}


async def _read_standing(record: AppControlUndo) -> dict[str, Any]:
    after = record.after_data()
    agent_id = str((after if isinstance(after, dict) else {}).get('agent_id') or record.target_ref or '')
    displaced = after.get('displaced_primaries') if isinstance(after, dict) else None
    displaced_ids = list(displaced.keys()) if isinstance(displaced, dict) else None
    return await services.read_standing_state(record.user_id, agent_id, displaced_ids=displaced_ids)


async def _restore_standing(record: AppControlUndo) -> dict[str, Any]:
    before = record.before_data()
    agent_id = str((before if isinstance(before, dict) else {}).get('agent_id') or record.target_ref or '')
    if agent_id and isinstance(before, dict):
        await services.restore_standing(record.user_id, agent_id, before)
    return {'refresh_stores': ['agents', 'tasks'], 'ui_actions': []}


def register_restorers() -> None:
    """Register all skills and standing assistant undo restorers and live readers."""
    register_restorer('personal_skill_create', _restore_personal_skill, reader=_read_personal_skill)
    register_restorer('personal_skill', _restore_personal_skill, reader=_read_personal_skill)
    register_restorer('personal_skill_delete', _restore_personal_skill, reader=_read_personal_skill)
    register_restorer('standing', _restore_standing, reader=_read_standing)


register_restorers()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _json_summary(data: Any) -> str:
    return json.dumps(redact_secrets(data), ensure_ascii=False, default=str)


def _merge_field(explicit: Any, cfg: dict[str, Any] | None, key: str) -> Any:
    if explicit is not None:
        return explicit
    if isinstance(cfg, dict) and key in cfg:
        return cfg[key]
    return None


# ---------------------------------------------------------------------------
# Tool definition
# ---------------------------------------------------------------------------


@tool(
    category=APP_CONTROL_RISK_CATEGORY,
    retryable=False,
    max_attempts=1,
    supported_interfaces=['web', 'ws', 'task'],
)
async def manage_skills(
    action: str,
    name: str = '',
    skill_id: str = '',
    description: str | None = None,
    body: str | None = None,
    draft_id: str = '',
    everyone: bool = False,
    include_drafts: bool = False,
    agent_id: str = '',
    enabled: bool | None = None,
    brief: dict[str, str] | None = None,
    every_minutes: int | None = None,
    offers: bool | None = None,
    acts: bool | None = None,
    primary: bool | None = None,
    notes: str | None = None,
    config: dict[str, Any] | None = None,
) -> ToolOutcome:
    """Inspect and manage skills, skill drafts, and standing assistant check-ins.

    Actions:
    - Tier 0 (read; also allowed on task turns): "list_skills", "read_skill", "get_standing".
    - Tier 1 (apply + undo): "create_skill", "edit_skill", "configure_standing"
      (enabled/brief/every_minutes/offers/primary/notes), "trigger_checkin", "trigger_brief".
    - Tier 2 (device-bound approval): "delete_skill" (restorable via undo), "share_skill" (Admin),
      "approve_skill_draft", "reject_skill_draft", "configure_standing" (acts=True).

    Skill content must never include raw secrets; use {{secret:name}} placeholders instead.
    """
    raw_params: dict[str, Any] = {
        'action': action,
        'name': name,
        'skill_id': skill_id,
        'description': description,
        'body': body,
        'draft_id': draft_id,
        'everyone': everyone,
        'include_drafts': include_drafts,
        'agent_id': agent_id,
        'enabled': enabled,
        'brief': brief,
        'every_minutes': every_minutes,
        'offers': offers,
        'acts': acts,
        'primary': primary,
        'notes': notes,
        'config': config,
    }

    # 1. Secret guard first (never echoes matched secrets).
    secret_err = check_no_secrets(raw_params)
    if secret_err is not None:
        return ToolOutcome.failure(
            'secret_rejected',
            'Skill and standing parameters cannot contain raw secrets, API keys, tokens, or private keys. '
            'Use {{secret:name}} references instead.',
            denied=True,
        )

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
        # ---- Tier 0 Reads (also allowed on task turns) ----
        if act == 'list_skills':
            data = await services.list_skills(user_id, include_drafts=bool(include_drafts))
            return ToolOutcome.success(_json_summary(data))

        if act == 'read_skill':
            data = await services.read_skill(user_id, name or skill_id)
            return ToolOutcome.success(_json_summary(data))

        if act == 'get_standing':
            data = await services.get_standing(user_id, agent_id=agent_id or None)
            return ToolOutcome.success(_json_summary(data))

        # ---- Tier 1 (+ Undo) ----
        if act == 'create_skill':
            created, before, after = await services.create_personal_skill(
                user_id,
                name=name,
                description=description or '',
                body=body or '',
            )
            record = await record_undo(
                user_id=user_id,
                session_id=session_id,
                tool_name=TOOL_NAME,
                action=act,
                target_kind='personal_skill_create',
                target_ref=str(created.get('id') or created.get('name') or ''),
                label=f'Created skill /{created.get("name")}',
                before=before,
                after=after,
                stage_link=_STAGE_SKILLS,
                requires_admin=False,
            )
            notice = record.to_notice(
                category='setting',
                detail=f'Skill: /{created.get("name")}',
            )
            await emit_ui_action(
                'refresh_store',
                {'stores': ['skills']},
                undo_id=notice['undo_id'],
                ephemeral=False,
            )
            return ToolOutcome.success(_json_summary(created), undo=notice, notices=[notice])

        if act == 'edit_skill':
            target_ref = skill_id or name
            new_name = name if (skill_id and name) else None
            updated, before, after = await services.edit_personal_skill(
                user_id,
                target_ref,
                name=new_name,
                description=description,
                body=body,
            )
            record = await record_undo(
                user_id=user_id,
                session_id=session_id,
                tool_name=TOOL_NAME,
                action=act,
                target_kind='personal_skill',
                target_ref=str(updated.get('id') or target_ref),
                label=f'Edited skill /{updated.get("name")}',
                before=before,
                after=after,
                stage_link=_STAGE_SKILLS,
                requires_admin=False,
            )
            notice = record.to_notice(
                category='setting',
                detail=f'Skill: /{updated.get("name")}',
            )
            await emit_ui_action(
                'refresh_store',
                {'stores': ['skills']},
                undo_id=notice['undo_id'],
                ephemeral=False,
            )
            return ToolOutcome.success(_json_summary(updated), undo=notice, notices=[notice])

        if act == 'configure_standing':
            eff_enabled = _merge_field(enabled, config, 'enabled')
            eff_brief = _merge_field(brief, config, 'brief')
            eff_every = _merge_field(every_minutes, config, 'every_minutes')
            eff_offers = _merge_field(offers, config, 'offers')
            eff_acts = _merge_field(acts, config, 'acts')
            eff_primary = _merge_field(primary, config, 'primary')
            eff_notes = _merge_field(notes, config, 'notes')
            eff_agent = agent_id or (str(config.get('agent_id') or '') if isinstance(config, dict) else '')

            view, before, after, resolved_agent_id, req_admin = await services.configure_standing(
                user_id,
                agent_id=eff_agent or None,
                enabled=eff_enabled,
                brief=eff_brief,
                every_minutes=eff_every,
                offers=eff_offers,
                acts=eff_acts,
                primary=eff_primary,
                notes=eff_notes,
            )
            record = await record_undo(
                user_id=user_id,
                session_id=session_id,
                tool_name=TOOL_NAME,
                action=act,
                target_kind='standing',
                target_ref=resolved_agent_id,
                label=f'Updated check-ins for {view.get("agent_name") or "assistant"}',
                before=before,
                after=after,
                stage_link=_STAGE_ASSISTANT,
                requires_admin=req_admin,
            )
            notice = record.to_notice(
                category='setting',
                detail=f'Check-ins {"on" if after.get("enabled") else "off"} (every {after.get("every_minutes")}m)',
            )
            await emit_ui_action(
                'refresh_store',
                {'stores': ['agents', 'tasks']},
                undo_id=notice['undo_id'],
                ephemeral=False,
            )
            return ToolOutcome.success(_json_summary(view), undo=notice, notices=[notice])

        if act == 'trigger_checkin':
            result = await services.trigger_checkin(user_id, agent_id=agent_id or None)
            await emit_ui_action('refresh_store', {'stores': ['tasks']}, ephemeral=False)
            return ToolOutcome.success(_json_summary(result))

        if act == 'trigger_brief':
            result = await services.trigger_brief(user_id)
            await emit_ui_action('refresh_store', {'stores': ['tasks']}, ephemeral=False)
            return ToolOutcome.success(_json_summary(result))

        # ---- Tier 2 ----
        if act == 'delete_skill':
            target_ref = skill_id or name
            deleted, before, after = await services.delete_personal_skill(user_id, target_ref)
            record = await record_undo(
                user_id=user_id,
                session_id=session_id,
                tool_name=TOOL_NAME,
                action=act,
                target_kind='personal_skill_delete',
                target_ref=str(deleted.get('id') or target_ref),
                label=f'Deleted skill /{deleted.get("name")}',
                before=before,
                after=after,
                stage_link=_STAGE_SKILLS,
                requires_admin=False,
            )
            notice = record.to_notice(
                category='setting',
                detail=f'Deleted /{deleted.get("name")} (restorable)',
            )
            await emit_ui_action(
                'refresh_store',
                {'stores': ['skills']},
                undo_id=notice['undo_id'],
                ephemeral=False,
            )
            return ToolOutcome.success(_json_summary(deleted), undo=notice, notices=[notice])

        if act == 'share_skill':
            is_admin, admin_err = await require_admin(user_id)
            if not is_admin:
                return ToolOutcome.failure(
                    'admin_required',
                    admin_err or 'Only an admin can share a skill with everyone.',
                    denied=True,
                )
            result = await services.share_personal_skill(user_id, skill_id or name, is_admin=True)
            await emit_ui_action('refresh_store', {'stores': ['skills']}, ephemeral=False)
            return ToolOutcome.success(_json_summary(result))

        if act == 'approve_skill_draft':
            is_admin, admin_err = await require_admin(user_id)
            if everyone and not is_admin:
                return ToolOutcome.failure(
                    'admin_required',
                    admin_err or 'Only an admin can save a skill for everyone.',
                    denied=True,
                )
            result = await services.approve_skill_draft(
                user_id,
                draft_id,
                everyone=bool(everyone),
                is_admin=is_admin,
            )
            await emit_ui_action('refresh_store', {'stores': ['skills', 'inbox']}, ephemeral=False)
            return ToolOutcome.success(_json_summary(result))

        if act == 'reject_skill_draft':
            result = await services.reject_skill_draft(user_id, draft_id)
            await emit_ui_action('refresh_store', {'stores': ['inbox']}, ephemeral=False)
            return ToolOutcome.success(_json_summary(result))

        return ToolOutcome.failure('unknown_action', f'Unknown Manage Skills action "{act}".')
    except services.ServiceError as exc:
        return ToolOutcome.failure(
            exc.code,
            exc.message,
            denied=(exc.status == 403 or exc.code == 'secret_rejected'),
        )
