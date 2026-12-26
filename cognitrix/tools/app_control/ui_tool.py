"""App self-control UI tool: ``manage_app_ui``.

Gives the main Assistant safe, session-scoped control over the Cognitrix UI:
- Tier 0: ``get_active_view``
- Tier 1 (undoable, no Tier 2): ``open_stage``, ``close_stage``, ``navigate``,
  ``set_ui``, ``manage_thread`` (never deletes threads).

Enforces ``check_no_secrets``, ``require_own_turn``, strict stage/route
allowlists, DB ownership verification on ``open_stage``, and mid-turn
``live_session`` synchronization on ``manage_thread`` (including undo
restorers) so end-of-turn ``session.save()`` never clobbers thread updates.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from cognitrix import themes
from cognitrix.app_control.active_view import (
    COLOR_MODES,
    LANGUAGES,
    STAGE_KINDS,
    get_turn_active_view,
    normalize_settings_section,
    normalize_shell_mode,
    resolve_owned_title,
    sanitize_id,
    sanitize_inline_text,
    update_turn_active_view,
)
from cognitrix.app_control.bus import (
    ALLOWED_INTERNAL_ROUTE_ROOTS,
    emit_ui_action,
    is_allowed_internal_route,
)
from cognitrix.app_control.guard import (
    APP_CONTROL_RISK_CATEGORY,
    check_no_secrets,
    require_own_turn,
)
from cognitrix.app_control.undo import AppControlUndo, record_undo, register_restorer
from cognitrix.sessions import groups as thread_groups
from cognitrix.sessions import index as chat_index
from cognitrix.sessions.base import Session, live_session
from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome, current_execution_context

logger = logging.getLogger('cognitrix.log')

_STAGE_ID_OWNED_KINDS: frozenset[str] = frozenset({
    'artifact',
    'hosted_app',
    'task',
    'swarm',
    'project',
    'agent',
    'meeting',
    'arena',
})

_THREAD_ALLOWED_OPS: frozenset[str] = frozenset({
    'rename',
    'pin',
    'unpin',
    'archive',
    'unarchive',
    'done',
    'settle',
    'reopen',
    'snooze',
    'unsnooze',
    'move_project',
})

_THREAD_META_FIELDS: tuple[str, ...] = (
    'title',
    'pinned',
    'archived',
    'settled',
    'settled_at',
    'snoozed_until',
)

_STAGE_TABS: frozenset[str] = frozenset({
    'overview', 'chats', 'library', 'changes', 'pulls', 'tasks', 'memory',
    'settings', 'waiting', 'recent', 'apps', 'mcp', 'channels', 'signins',
    'email', 'spend', 'limits', 'helpers', 'all', 'scheduled', 'running',
    'file', 'inspector', 'connections', 'tools', 'permissions',
})
_STAGE_SUBTABS: frozenset[str] = frozenset({'apps', 'mcp', 'channels', 'signins', 'email'})
_STAGE_MODES: frozenset[str] = frozenset({'file', 'changes', 'inspector'})
_STAGE_FOCUSES: frozenset[str] = frozenset({'spend', 'limits', 'helpers'})
_STAGE_FILTERS: frozenset[str] = frozenset({'all', 'scheduled', 'running'})


def _parse_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ('true', '1', 'yes', 'on'):
            return True
        if low in ('false', '0', 'no', 'off'):
            return False
    return None


def _sync_live_session(session_id: str, updates: dict[str, Any]) -> None:
    """Mirror DB metadata mutations onto the active in-memory ``live_session``
    so end-of-turn ``session.save()`` never clobbers mid-turn changes."""
    live = live_session.get()
    if live is None:
        return
    if str(getattr(live, 'id', '') or '') != str(session_id):
        return
    for attr, val in updates.items():
        setattr(live, attr, val)


def _thread_meta_snapshot(session: Any) -> dict[str, Any]:
    return {
        'title': getattr(session, 'title', None),
        'pinned': bool(getattr(session, 'pinned', False)),
        'archived': bool(getattr(session, 'archived', False)),
        'settled': bool(getattr(session, 'settled', False)),
        'settled_at': getattr(session, 'settled_at', None),
        'snoozed_until': getattr(session, 'snoozed_until', None),
    }


def _stage_route_for(target: dict[str, Any]) -> str:
    kind = str(target.get('kind') or '')
    tid = str(target.get('id') or '')
    section = str(target.get('section') or '')
    if kind == 'settings':
        return f'/settings/{section}' if section else '/settings'
    if kind == 'artifact' and tid:
        return f'/artifacts/{tid}'
    if kind == 'hosted_app':
        return f'/apps/{tid}' if tid else '/apps'
    if kind == 'task':
        return f'/tasks/{tid}' if tid else '/tasks'
    if kind == 'swarm':
        return '/swarms'
    if kind == 'project':
        return f'/projects/{tid}' if tid else '/projects'
    if kind == 'inbox':
        return '/inbox'
    if kind == 'usage':
        return '/settings/usage'
    if kind == 'connections':
        return '/settings/apps'
    if kind == 'agent':
        return f'/agents/{tid}' if tid else '/agents'
    if kind == 'meeting':
        return '/meetings'
    if kind == 'board':
        return '/board'
    if kind == 'arena':
        return f'/arena/{tid}' if tid else '/arena'
    return '/home'


async def _verify_stage_ownership(kind: str, target_id: str, user_id: str) -> tuple[bool, str | None]:
    """Verify that ``(kind, target_id)`` exists and belongs/is visible to ``user_id``."""
    try:
        if kind == 'artifact':
            from cognitrix.artifact_pages import store as page_store

            page = await page_store.get_page(target_id)
            if page is None or page_store.role_of(page, user_id) is None:
                return False, None
            return True, sanitize_inline_text(getattr(page, 'title', None)) or None

        if kind == 'hosted_app':
            from cognitrix.hosted_apps import store as app_store

            app = await app_store.find(target_id)
            if app is None or app_store.role_of(app, user_id) is None:
                return False, None
            return True, sanitize_inline_text(getattr(app, 'name', None) or getattr(app, 'title', None)) or None

        if kind == 'project':
            from cognitrix.projects.store import project_of

            proj = await project_of(user_id, target_id)
            if proj is None:
                return False, None
            return True, sanitize_inline_text(getattr(proj, 'name', None)) or None

        if kind == 'task':
            from cognitrix.tasks.base import Task

            row = await Task.get(target_id)
            if row is None or str(getattr(row, 'owner_id', '') or '') != user_id:
                return False, None
            return True, sanitize_inline_text(getattr(row, 'title', None)) or None

        if kind == 'agent':
            from cognitrix.agents import access as agent_access
            from cognitrix.models.agent import Agent

            row = await Agent.get(target_id)
            if row is None or not agent_access.can_view(row, user_id):
                return False, None
            return True, sanitize_inline_text(getattr(row, 'name', None)) or None

        if kind == 'swarm':
            from cognitrix.swarms.models import Swarm

            row = await Swarm.get(target_id)
            if row is None or str(getattr(row, 'user_id', '') or '') != user_id:
                return False, None
            return True, sanitize_inline_text(getattr(row, 'title', None)) or None

        if kind == 'meeting':
            from cognitrix.meetings.notes import MeetingNote

            row = await MeetingNote.get(target_id)
            if row is None or str(getattr(row, 'user_id', '') or '') != user_id:
                return False, None
            return True, sanitize_inline_text(getattr(row, 'title', None)) or None

        if kind == 'arena':
            from cognitrix.arena.models import ArenaMatch

            row = await ArenaMatch.get(target_id)
            if row is None or str(getattr(row, 'user_id', '') or '') != user_id:
                return False, None
            return True, sanitize_inline_text(getattr(row, 'title', None)) or None
    except Exception:
        logger.debug('Ownership check failed for %s:%s', kind, target_id, exc_info=True)
        return False, None
    return True, None


# ── Undo restorers & drift readers ───────────────────────────────────────────


async def _restore_ui_stage(record: AppControlUndo) -> dict[str, Any]:
    before = record.before_data() if isinstance(record.before_data(), dict) else {}
    after = record.after_data() if isinstance(record.after_data(), dict) else {}
    prev_stage = before.get('stage')
    if isinstance(prev_stage, dict) and prev_stage.get('kind') in STAGE_KINDS:
        return {
            'refresh_stores': [],
            'ui_actions': [{'action': 'open_stage', 'payload': {'target': prev_stage}}],
        }
    after_stage = after.get('stage') if isinstance(after.get('stage'), dict) else {}
    return {
        'refresh_stores': [],
        'ui_actions': [{
            'action': 'close_stage',
            'payload': {
                'kind': after_stage.get('kind'),
                'id': after_stage.get('id'),
            },
        }],
    }


async def _restore_ui_navigate(record: AppControlUndo) -> dict[str, Any]:
    before = record.before_data() if isinstance(record.before_data(), dict) else {}
    prev_path = before.get('path')
    if is_allowed_internal_route(prev_path):
        return {
            'refresh_stores': [],
            'ui_actions': [{'action': 'navigate', 'payload': {'path': prev_path, 'replace': True}}],
        }
    return {'refresh_stores': [], 'ui_actions': []}


def _active_theme_value(theme_state: dict[str, Any]) -> str | None:
    """Derive the active theme id consistently for light-only, dark-only, and dual themes."""
    if theme_state.get('mode') == 'light':
        return theme_state.get('light') or theme_state.get('dark')
    return theme_state.get('dark') or theme_state.get('light')


async def _read_ui_pref(record: AppControlUndo) -> Any:
    after = record.after_data() if isinstance(record.after_data(), dict) else {}
    if isinstance(after.get('theme_state'), dict):
        from cognitrix.app_control.undo import VersionedState

        row = await themes.get_settings(record.user_id)
        live = themes.project(row)
        key = str(after.get('key') or '')
        if key == 'themeMode':
            live_val: Any = live.get('mode') or 'system'
        elif key == 'theme':
            live_val = _active_theme_value(live)
        else:
            live_val = after.get('value')
        return VersionedState(
            {
                'key': key,
                'value': live_val,
                'theme_state': {
                    'mode': live['mode'],
                    'light': live['light'],
                    'dark': live['dark'],
                },
            },
            themes.row_version(row),
        )
    # Client-only UI preferences (localStorage/DOM state) cannot be read on the server.
    return after


async def _restore_ui_pref(
    record: AppControlUndo,
    *,
    expected_version: int | None = None,
) -> dict[str, Any]:
    before = record.before_data() if isinstance(record.before_data(), dict) else {}
    after = record.after_data() if isinstance(record.after_data(), dict) else {}
    key = str(before.get('key') or '')
    prev_val = before.get('value')
    refresh_stores: list[str] = []
    ui_actions: list[dict[str, Any]] = []

    theme_prev = before.get('theme_state')
    if isinstance(theme_prev, dict):
        await themes.restore_snapshot(
            record.user_id,
            {
                'mode': theme_prev.get('mode'),
                'light': theme_prev.get('light'),
                'dark': theme_prev.get('dark'),
            },
            expected_version=expected_version,
        )
        refresh_stores.append('theme')
        if key == 'themeMode' and prev_val is not None:
            ui_actions.append({
                'action': 'set_ui',
                'payload': {
                    'key': 'themeMode',
                    'value': prev_val,
                    'previous': after.get('value'),
                },
            })
    elif key:
        if prev_val is not None or 'value' in before:
            ui_actions.append({
                'action': 'set_ui',
                'payload': {
                    'key': key,
                    'value': prev_val,
                    'previous': after.get('value'),
                },
            })
        if record.tool_name == 'manage_settings':
            refresh_stores.append('app_settings')

    return {'refresh_stores': refresh_stores, 'ui_actions': ui_actions}


async def _read_session_meta(record: AppControlUndo) -> dict[str, Any]:
    sid = str(record.target_ref or '')
    sess = await Session.get(sid) if sid else None
    if sess is None or str(getattr(sess, 'user_id', '') or '') != str(record.user_id):
        return {}
    return _thread_meta_snapshot(sess)


async def _restore_session_meta(record: AppControlUndo) -> dict[str, Any]:
    sid = str(record.target_ref or '')
    before = record.before_data() if isinstance(record.before_data(), dict) else {}
    if not sid:
        return {'refresh_stores': ['sessions'], 'ui_actions': []}
    sess = await Session.get(sid)
    if sess is None or str(getattr(sess, 'user_id', '') or '') != str(record.user_id):
        return {'refresh_stores': ['sessions'], 'ui_actions': []}

    updates: dict[str, Any] = {
        field: before.get(field)
        for field in _THREAD_META_FIELDS
        if field in before
    }
    if updates:
        await Session.update_one({'id': sid}, updates)
        _sync_live_session(sid, updates)
        await chat_index.refresh(sid, preserve_changed=True)
    return {'refresh_stores': ['sessions'], 'ui_actions': []}


async def _read_session_project(record: AppControlUndo) -> dict[str, Any]:
    sid = str(record.target_ref or '')
    sess = await Session.get(sid) if sid else None
    if sess is None or str(getattr(sess, 'user_id', '') or '') != str(record.user_id):
        return {}
    return {'project_id': getattr(sess, 'project_id', None)}


async def _restore_session_project(record: AppControlUndo) -> dict[str, Any]:
    sid = str(record.target_ref or '')
    before = record.before_data() if isinstance(record.before_data(), dict) else {}
    if not sid:
        return {'refresh_stores': ['sessions', 'projects'], 'ui_actions': []}
    sess = await Session.get(sid)
    if sess is None or str(getattr(sess, 'user_id', '') or '') != str(record.user_id):
        return {'refresh_stores': ['sessions', 'projects'], 'ui_actions': []}

    prev_project_id = before.get('project_id')
    if prev_project_id:
        from cognitrix.projects.store import project_of

        if await project_of(record.user_id, prev_project_id) is None:
            prev_project_id = None

    updates = {'project_id': prev_project_id or None}
    await Session.update_one({'id': sid}, updates)
    _sync_live_session(sid, updates)
    await chat_index.refresh(sid, preserve_changed=True)
    return {'refresh_stores': ['sessions', 'projects'], 'ui_actions': []}


def register_restorers() -> None:
    """Register all ``manage_app_ui`` domain undo restorers and live readers."""
    register_restorer('ui_stage', _restore_ui_stage)
    register_restorer('ui_navigate', _restore_ui_navigate)
    register_restorer('ui_pref', _restore_ui_pref, reader=_read_ui_pref)
    register_restorer('session_meta', _restore_session_meta, reader=_read_session_meta)
    register_restorer('session_project', _restore_session_project, reader=_read_session_project)


register_restorers()


# ── Action handlers ──────────────────────────────────────────────────────────


async def _handle_get_active_view(user_id: str) -> ToolOutcome:
    clean = get_turn_active_view()
    if not clean:
        return ToolOutcome.success('No active view metadata is available for this turn.')
    result = dict(clean)
    stage = clean.get('stage') if isinstance(clean.get('stage'), dict) else None
    title: str | None = None
    if stage and stage.get('kind') and stage.get('id'):
        title = await resolve_owned_title(stage['kind'], stage['id'], user_id)
    elif clean.get('entity_kind') and clean.get('entity_id'):
        title = await resolve_owned_title(clean['entity_kind'], clean['entity_id'], user_id)
    if title:
        result['title'] = title
    return ToolOutcome.success(json.dumps(result, ensure_ascii=False))


async def _handle_open_stage(
    user_id: str,
    session_id: str,
    *,
    kind: str = '',
    target_id: str = '',
    section: str = '',
    tab: str = '',
    subtab: str = '',
    mode: str = '',
    focus: str = '',
    filter_name: str = '',
    expanded: bool = False,
    focus_stage: bool = True,
) -> ToolOutcome:
    norm_kind = str(kind or '').strip().lower()
    if norm_kind not in STAGE_KINDS:
        return ToolOutcome.failure(
            'invalid_stage_kind',
            f"Unsupported stage kind '{kind}'. Must be one of: {', '.join(sorted(STAGE_KINDS))}.",
        )

    target: dict[str, Any] = {'kind': norm_kind}
    clean_id: str | None = None
    if str(target_id or '').strip():
        clean_id = sanitize_id(str(target_id))
        if not clean_id:
            return ToolOutcome.failure('invalid_id', 'Target id is invalid.')
        target['id'] = clean_id

    resolved_title: str | None = None
    if clean_id and norm_kind in _STAGE_ID_OWNED_KINDS:
        allowed, resolved_title = await _verify_stage_ownership(norm_kind, clean_id, user_id)
        if not allowed:
            return ToolOutcome.failure(
                'not_found',
                f"Cannot open {norm_kind} '{clean_id}': item not found or not accessible.",
            )

    if norm_kind == 'settings':
        if str(section or '').strip():
            norm_sec = normalize_settings_section(section)
            if not norm_sec:
                return ToolOutcome.failure('invalid_section', f"Unknown settings section '{section}'.")
            target['section'] = norm_sec
        else:
            target['section'] = 'assistant'

    if str(tab or '').strip():
        t_val = str(tab).strip().lower()
        if t_val not in _STAGE_TABS:
            return ToolOutcome.failure('invalid_tab', f"Unknown stage tab '{tab}'.")
        target['tab'] = t_val

    if str(subtab or '').strip():
        st_val = str(subtab).strip().lower()
        if st_val not in _STAGE_SUBTABS:
            return ToolOutcome.failure('invalid_subtab', f"Unknown stage subtab '{subtab}'.")
        target['subtab'] = st_val

    if str(mode or '').strip():
        m_val = str(mode).strip().lower()
        if m_val not in _STAGE_MODES:
            return ToolOutcome.failure('invalid_mode', f"Unknown stage mode '{mode}'.")
        target['mode'] = m_val

    if str(focus or '').strip():
        f_val = str(focus).strip().lower()
        if f_val not in _STAGE_FOCUSES:
            return ToolOutcome.failure('invalid_focus', f"Unknown stage focus '{focus}'.")
        target['focus'] = f_val

    if str(filter_name or '').strip():
        flt_val = str(filter_name).strip().lower()
        if flt_val not in _STAGE_FILTERS:
            return ToolOutcome.failure('invalid_filter', f"Unknown stage filter '{filter_name}'.")
        target['filter'] = flt_val

    if resolved_title:
        target['label'] = resolved_title

    cur_view = get_turn_active_view() or {}
    prev_stage = cur_view.get('stage') if isinstance(cur_view.get('stage'), dict) else None
    label = f"Opened {resolved_title or norm_kind.replace('_', ' ')} in Stage"
    stage_link = {
        'label': resolved_title or norm_kind.replace('_', ' ').title(),
        'route': _stage_route_for(target),
        'stage': target,
    }

    record = await record_undo(
        user_id=user_id,
        session_id=session_id,
        tool_name='manage_app_ui',
        action='open_stage',
        target_kind='ui_stage',
        target_ref=f'{norm_kind}:{clean_id}' if clean_id else norm_kind,
        label=label,
        before={'stage': prev_stage},
        after={'stage': target},
        stage_link=stage_link,
        requires_admin=False,
    )
    notice = record.to_notice(category='ui')
    event = await emit_ui_action(
        'open_stage',
        {'target': target, 'expanded': bool(expanded), 'focus': bool(focus_stage)},
        undo_id=notice['undo_id'],
        ephemeral=True,
    )
    update_turn_active_view(stage=target)
    return ToolOutcome.success(
        f'{label}.',
        undo=notice,
        notices=[notice],
        ui_action=event,
    )


async def _handle_close_stage(
    user_id: str,
    session_id: str,
    *,
    kind: str = '',
    target_id: str = '',
) -> ToolOutcome:
    payload: dict[str, Any] = {}
    if str(kind or '').strip():
        norm_kind = str(kind).strip().lower()
        if norm_kind not in STAGE_KINDS:
            return ToolOutcome.failure('invalid_stage_kind', f"Unsupported stage kind '{kind}'.")
        payload['kind'] = norm_kind
    if str(target_id or '').strip():
        clean_id = sanitize_id(str(target_id))
        if not clean_id:
            return ToolOutcome.failure('invalid_id', 'Target id is invalid.')
        payload['id'] = clean_id

    cur_view = get_turn_active_view() or {}
    prev_stage = cur_view.get('stage') if isinstance(cur_view.get('stage'), dict) else None
    closes_prev = bool(
        prev_stage
        and (not payload.get('kind') or prev_stage.get('kind') == payload['kind'])
        and (not payload.get('id') or prev_stage.get('id') == payload['id'])
    )
    notice: dict[str, Any] | None = None
    if prev_stage and closes_prev:
        record = await record_undo(
            user_id=user_id,
            session_id=session_id,
            tool_name='manage_app_ui',
            action='close_stage',
            target_kind='ui_stage',
            target_ref=str(prev_stage.get('kind') or 'stage'),
            label='Closed Stage',
            before={'stage': prev_stage},
            after={'stage': None},
            requires_admin=False,
        )
        notice = record.to_notice(category='ui')

    event = await emit_ui_action(
        'close_stage',
        payload,
        undo_id=notice['undo_id'] if notice else None,
        ephemeral=True,
    )
    if closes_prev:
        update_turn_active_view(stage=None)
    return ToolOutcome.success(
        'Closed Stage.',
        undo=notice,
        notices=[notice] if notice else [],
        ui_action=event,
    )


async def _handle_navigate(
    user_id: str,
    session_id: str,
    *,
    path: str = '',
    replace: bool = False,
) -> ToolOutcome:
    raw_path = str(path or '').strip()
    if not is_allowed_internal_route(raw_path):
        return ToolOutcome.failure(
            'invalid_route',
            'Navigation is limited to allowlisted internal Cognitrix routes (e.g. /home, /settings, /tasks). External URLs and unsafe paths are not allowed.',
        )

    cur_view = get_turn_active_view() or {}
    prev_route = cur_view.get('route') if is_allowed_internal_route(cur_view.get('route')) else None
    notice: dict[str, Any] | None = None
    if prev_route:
        record = await record_undo(
            user_id=user_id,
            session_id=session_id,
            tool_name='manage_app_ui',
            action='navigate',
            target_kind='ui_navigate',
            target_ref=raw_path,
            label=f'Navigated to {raw_path}',
            before={'path': prev_route},
            after={'path': raw_path},
            requires_admin=False,
        )
        notice = record.to_notice(category='ui')

    event = await emit_ui_action(
        'navigate',
        {'path': raw_path, 'replace': bool(replace)},
        undo_id=notice['undo_id'] if notice else None,
        ephemeral=True,
    )
    update_turn_active_view(route=raw_path)
    return ToolOutcome.success(
        f'Navigated to {raw_path}.',
        undo=notice,
        notices=[notice] if notice else [],
        ui_action=event,
    )


async def _handle_set_ui(
    user_id: str,
    session_id: str,
    *,
    key: str = '',
    value: Any = None,
) -> ToolOutcome:
    raw_key = str(key or '').strip()
    norm_key = raw_key.lower().replace('-', '_')
    cur_view = get_turn_active_view() or {}

    if norm_key in ('shellmode', 'shell_mode', 'uimode', 'ui_mode'):
        mode_val = normalize_shell_mode(value)
        if not mode_val:
            return ToolOutcome.failure('invalid_value', "shellMode must be 'stage' or 'classic'.")
        prev = cur_view.get('shell_mode') or ('classic' if mode_val == 'stage' else 'stage')
        record = await record_undo(
            user_id=user_id,
            session_id=session_id,
            tool_name='manage_app_ui',
            action='set_ui',
            target_kind='ui_pref',
            target_ref='shellMode',
            label=f'Shell mode: {mode_val}',
            before={'key': 'shellMode', 'value': prev},
            after={'key': 'shellMode', 'value': mode_val},
            requires_admin=False,
        )
        notice = record.to_notice(category='ui')
        event = await emit_ui_action(
            'set_ui',
            {'key': 'shellMode', 'value': mode_val, 'previous': prev},
            undo_id=notice['undo_id'],
            ephemeral=False,
        )
        update_turn_active_view(shell_mode=mode_val)
        return ToolOutcome.success(
            f'Set shellMode to {mode_val}.',
            undo=notice,
            notices=[notice],
            ui_action=event,
        )

    if norm_key in ('voice_read_aloud', 'voicereadaloud'):
        bval = _parse_bool(value)
        if bval is None:
            return ToolOutcome.failure('invalid_value', 'voice_read_aloud must be true or false.')
        prev_raw = cur_view.get('voice_read_aloud')
        if isinstance(prev_raw, bool):
            if prev_raw == bval:
                return ToolOutcome.success(
                    f"Voice read aloud is already {'enabled' if bval else 'disabled'}.",
                )
            record = await record_undo(
                user_id=user_id,
                session_id=session_id,
                tool_name='manage_app_ui',
                action='set_ui',
                target_kind='ui_pref',
                target_ref='voiceReadAloud',
                label=f"Voice read aloud: {'on' if bval else 'off'}",
                before={'key': 'voiceReadAloud', 'value': prev_raw},
                after={'key': 'voiceReadAloud', 'value': bval},
                requires_admin=False,
            )
            notice = record.to_notice(category='ui')
            event = await emit_ui_action(
                'set_ui',
                {'key': 'voiceReadAloud', 'value': bval, 'previous': prev_raw},
                undo_id=notice['undo_id'],
                ephemeral=False,
            )
            update_turn_active_view(voice_read_aloud=bval)
            return ToolOutcome.success(
                f"Voice read aloud {'enabled' if bval else 'disabled'}.",
                undo=notice,
                notices=[notice],
                ui_action=event,
            )
        event = await emit_ui_action(
            'set_ui',
            {'key': 'voiceReadAloud', 'value': bval},
            ephemeral=False,
        )
        update_turn_active_view(voice_read_aloud=bval)
        return ToolOutcome.success(
            f"Voice read aloud {'enabled' if bval else 'disabled'}.",
            ui_action=event,
        )

    if norm_key in ('sidebaropen', 'sidebar_open'):
        bval = _parse_bool(value)
        if bval is None:
            return ToolOutcome.failure('invalid_value', 'sidebarOpen must be true or false.')
        prev_raw = cur_view.get('sidebar_open')
        if isinstance(prev_raw, bool):
            if prev_raw == bval:
                return ToolOutcome.success(
                    f"Sidebar is already {'open' if bval else 'collapsed'}.",
                )
            record = await record_undo(
                user_id=user_id,
                session_id=session_id,
                tool_name='manage_app_ui',
                action='set_ui',
                target_kind='ui_pref',
                target_ref='sidebarOpen',
                label=f"Sidebar: {'open' if bval else 'collapsed'}",
                before={'key': 'sidebarOpen', 'value': prev_raw},
                after={'key': 'sidebarOpen', 'value': bval},
                requires_admin=False,
            )
            notice = record.to_notice(category='ui')
            event = await emit_ui_action(
                'set_ui',
                {'key': 'sidebarOpen', 'value': bval, 'previous': prev_raw},
                undo_id=notice['undo_id'],
                ephemeral=False,
            )
            update_turn_active_view(sidebar_open=bval)
            return ToolOutcome.success(
                f"Sidebar {'opened' if bval else 'collapsed'}.",
                undo=notice,
                notices=[notice],
                ui_action=event,
            )
        event = await emit_ui_action(
            'set_ui',
            {'key': 'sidebarOpen', 'value': bval},
            ephemeral=False,
        )
        update_turn_active_view(sidebar_open=bval)
        return ToolOutcome.success(
            f"Sidebar {'opened' if bval else 'collapsed'}.",
            ui_action=event,
        )

    if norm_key == 'language':
        lang = str(value or '').strip().lower().split('-', 1)[0]
        if lang not in LANGUAGES:
            return ToolOutcome.failure('invalid_value', f"language must be one of: {', '.join(sorted(LANGUAGES))}.")
        prev = cur_view.get('language') or 'en'
        record = await record_undo(
            user_id=user_id,
            session_id=session_id,
            tool_name='manage_app_ui',
            action='set_ui',
            target_kind='ui_pref',
            target_ref='language',
            label=f'Language: {lang}',
            before={'key': 'language', 'value': prev},
            after={'key': 'language', 'value': lang},
            requires_admin=False,
        )
        notice = record.to_notice(category='ui')
        event = await emit_ui_action(
            'set_ui',
            {'key': 'language', 'value': lang, 'previous': prev},
            undo_id=notice['undo_id'],
            ephemeral=False,
        )
        update_turn_active_view(language=lang)
        return ToolOutcome.success(
            f'Language set to {lang}.',
            undo=notice,
            notices=[notice],
            ui_action=event,
        )

    if norm_key in ('color_mode', 'colormode', 'thememode', 'theme_mode'):
        mode_val = str(value or '').strip().lower()
        if mode_val in ('auto', 'os', 'computer'):
            mode_val = 'system'
        if mode_val not in COLOR_MODES:
            return ToolOutcome.failure('invalid_value', "color_mode must be 'light', 'dark', or 'system'.")
        before_theme = themes.project(await themes.get_settings(user_id))
        after_theme = await themes.set_selection(user_id, mode=mode_val)
        prev_mode = before_theme.get('mode') or 'system'
        record = await record_undo(
            user_id=user_id,
            session_id=session_id,
            tool_name='manage_app_ui',
            action='set_ui',
            target_kind='ui_pref',
            target_ref='themeMode',
            label=f'Color mode: {mode_val}',
            before={
                'key': 'themeMode',
                'value': prev_mode,
                'theme_state': {
                    'mode': before_theme['mode'],
                    'light': before_theme['light'],
                    'dark': before_theme['dark'],
                },
            },
            after={
                'key': 'themeMode',
                'value': mode_val,
                'theme_state': {
                    'mode': after_theme['mode'],
                    'light': after_theme['light'],
                    'dark': after_theme['dark'],
                },
            },
            stage_link={'label': 'Appearance', 'route': '/settings/appearance', 'stage': {'kind': 'settings', 'section': 'appearance'}},
            requires_admin=False,
        )
        notice = record.to_notice(category='theme')
        event = await emit_ui_action(
            'set_ui',
            {'key': 'themeMode', 'value': mode_val, 'previous': prev_mode},
            undo_id=notice['undo_id'],
            ephemeral=False,
        )
        await emit_ui_action('refresh_store', {'stores': ['theme']}, undo_id=notice['undo_id'], ephemeral=False)
        update_turn_active_view(color_mode=mode_val)
        return ToolOutcome.success(
            f'Color mode set to {mode_val}.',
            undo=notice,
            notices=[notice],
            ui_action=event,
        )

    if norm_key == 'theme':
        theme_query = str(value or '').strip()
        if not theme_query:
            return ToolOutcome.failure('invalid_value', 'Give a theme name or id.')
        before_theme = themes.project(await themes.get_settings(user_id))
        custom = before_theme['themes']
        theme_id = themes.find_theme(theme_query, custom)
        if not theme_id:
            return ToolOutcome.failure('no_theme', f'There is no theme called "{theme_query}".')
        modes = themes.theme_modes(theme_id, custom)
        mode_arg = modes[0] if len(modes) == 1 else None
        after_theme = await themes.set_selection(
            user_id,
            mode=mode_arg,
            light=theme_id if 'light' in modes else None,
            dark=theme_id if 'dark' in modes else None,
        )
        theme_label = themes.theme_name(theme_id, custom)
        record = await record_undo(
            user_id=user_id,
            session_id=session_id,
            tool_name='manage_app_ui',
            action='set_ui',
            target_kind='ui_pref',
            target_ref=f'theme:{theme_id}',
            label=f'Theme: {theme_label}',
            before={
                'key': 'theme',
                'value': _active_theme_value(before_theme),
                'theme_state': {
                    'mode': before_theme['mode'],
                    'light': before_theme['light'],
                    'dark': before_theme['dark'],
                },
            },
            after={
                'key': 'theme',
                'value': _active_theme_value(after_theme) or theme_id,
                'theme_state': {
                    'mode': after_theme['mode'],
                    'light': after_theme['light'],
                    'dark': after_theme['dark'],
                },
            },
            stage_link={'label': 'Appearance', 'route': '/settings/appearance', 'stage': {'kind': 'settings', 'section': 'appearance'}},
            requires_admin=False,
        )
        notice = record.to_notice(category='theme')
        event = await emit_ui_action(
            'refresh_store',
            {'stores': ['theme']},
            undo_id=notice['undo_id'],
            ephemeral=False,
        )
        return ToolOutcome.success(
            f'Theme set to {theme_label}.',
            undo=notice,
            notices=[notice],
            ui_action=event,
        )

    return ToolOutcome.failure(
        'invalid_ui_key',
        f"Unsupported UI preference key '{key}'. Supported keys: shellMode, theme, color_mode, voice_read_aloud, language, sidebarOpen.",
    )


async def _handle_manage_thread(
    user_id: str,
    current_session_id: str,
    *,
    op: str = '',
    target_session_id: str = '',
    title: str = '',
    project_id: str | None = None,
    snoozed_until: str = '',
    snooze_preset: str = '',
    duration_minutes: int | None = None,
) -> ToolOutcome:
    norm_op = str(op or '').strip().lower()
    if norm_op in ('delete', 'remove', 'destroy', 'purge', 'clear'):
        return ToolOutcome.failure(
            'unsupported_op',
            'Deleting threads is not permitted via manage_app_ui.',
            denied=True,
        )
    if norm_op not in _THREAD_ALLOWED_OPS:
        return ToolOutcome.failure(
            'unsupported_op',
            f"Unsupported thread op '{op}'. Allowed: rename, pin, unpin, archive, unarchive, done, reopen, snooze, unsnooze, move_project.",
        )

    raw_target = str(target_session_id or '').strip()
    if not raw_target or raw_target.lower() == 'this':
        live = live_session.get()
        sid = str(getattr(live, 'id', '') or '') or current_session_id
    else:
        sid = sanitize_id(raw_target) or ''
    if not sid:
        return ToolOutcome.failure('missing_session', 'No target conversation session could be identified.')

    target = await Session.get(sid)
    if target is None or str(getattr(target, 'user_id', '') or '') != user_id:
        return ToolOutcome.failure('not_found', 'Conversation not found.')
    if getattr(target, 'task_id', None) or getattr(target, 'run_id', None):
        return ToolOutcome.failure('unsupported_session', 'Task run sessions cannot be modified here.')

    wire_op = 'settle' if norm_op == 'done' else norm_op

    if norm_op == 'move_project':
        clean_proj_id: str | None = None
        proj_name = 'No project'
        if project_id is not None and str(project_id).strip():
            clean_proj_id = sanitize_id(str(project_id))
            if not clean_proj_id:
                return ToolOutcome.failure('invalid_project', 'Project id is invalid.')
            from cognitrix.projects.store import project_of

            proj = await project_of(user_id, clean_proj_id)
            if proj is None:
                return ToolOutcome.failure('not_found', 'Project not found.')
            clean_proj_id = str(proj.id)
            proj_name = sanitize_inline_text(getattr(proj, 'name', None)) or clean_proj_id

        before_proj = {'project_id': getattr(target, 'project_id', None)}
        after_proj = {'project_id': clean_proj_id}
        await Session.update_one({'id': sid}, after_proj)
        _sync_live_session(sid, after_proj)
        await chat_index.refresh(sid, preserve_changed=True)

        label = f'Moved chat to {proj_name}' if clean_proj_id else 'Removed chat from project'
        record = await record_undo(
            user_id=user_id,
            session_id=current_session_id,
            tool_name='manage_app_ui',
            action='manage_thread',
            target_kind='session_project',
            target_ref=sid,
            label=label,
            before=before_proj,
            after=after_proj,
            requires_admin=False,
        )
        notice = record.to_notice(category='thread')
        event = await emit_ui_action(
            'manage_thread',
            {'op': 'move_project', 'target_session_id': sid, 'project_id': clean_proj_id},
            undo_id=notice['undo_id'],
            ephemeral=False,
        )
        await emit_ui_action(
            'refresh_store',
            {'stores': ['sessions', 'projects'], 'entity_id': sid},
            undo_id=notice['undo_id'],
            ephemeral=False,
        )
        return ToolOutcome.success(
            f'{label}.',
            undo=notice,
            notices=[notice],
            ui_action=event,
        )

    before_meta = _thread_meta_snapshot(target)
    updates: dict[str, Any] = {}
    label = ''

    if norm_op == 'rename':
        clean_title = sanitize_inline_text(title, max_len=160)
        if not clean_title:
            return ToolOutcome.failure('invalid_title', 'Provide a non-empty title to rename the chat.')
        target.title = clean_title
        updates = {'title': clean_title}
        label = f'Renamed chat to "{clean_title}"'
    elif norm_op == 'pin':
        thread_groups.set_pinned(target, True)
        updates = {'pinned': True}
        label = 'Pinned chat'
    elif norm_op == 'unpin':
        thread_groups.set_pinned(target, False)
        updates = {'pinned': False}
        label = 'Unpinned chat'
    elif norm_op == 'archive':
        target.archived = True
        updates = {'archived': True}
        label = 'Archived chat'
    elif norm_op == 'unarchive':
        target.archived = False
        updates = {'archived': False}
        label = 'Unarchived chat'
    elif norm_op in ('done', 'settle'):
        stamp = thread_groups.settle_session(target)
        updates = {'settled': True, 'settled_at': stamp, 'snoozed_until': None}
        label = 'Marked chat done'
    elif norm_op == 'reopen':
        thread_groups.reopen_session(target)
        updates = {'settled': False, 'settled_at': None}
        label = 'Reopened chat'
    elif norm_op == 'snooze':
        try:
            until_iso = thread_groups.snooze_session(
                target,
                preset=str(snooze_preset).strip() or None if snooze_preset else None,
                until=str(snoozed_until).strip() or None if snoozed_until else None,
                duration_minutes=duration_minutes,
            )
        except ValueError as exc:
            return ToolOutcome.failure('invalid_snooze', str(exc))
        updates = {'snoozed_until': until_iso, 'settled': False, 'settled_at': None}
        label = f'Snoozed chat until {until_iso}'
    elif norm_op == 'unsnooze':
        thread_groups.unsnooze_session(target)
        updates = {'snoozed_until': None}
        label = 'Unsnoozed chat'

    after_meta = _thread_meta_snapshot(target)
    await Session.update_one({'id': sid}, updates)
    _sync_live_session(sid, updates)
    await chat_index.refresh(sid, preserve_changed=True)

    record = await record_undo(
        user_id=user_id,
        session_id=current_session_id,
        tool_name='manage_app_ui',
        action='manage_thread',
        target_kind='session_meta',
        target_ref=sid,
        label=label,
        before=before_meta,
        after=after_meta,
        requires_admin=False,
    )
    notice = record.to_notice(category='thread')
    wire_payload: dict[str, Any] = {'op': wire_op, 'target_session_id': sid}
    if norm_op == 'rename':
        wire_payload['title'] = updates.get('title')
    if norm_op == 'snooze':
        wire_payload['snoozed_until'] = updates.get('snoozed_until')
    event = await emit_ui_action(
        'manage_thread',
        wire_payload,
        undo_id=notice['undo_id'],
        ephemeral=False,
    )
    await emit_ui_action(
        'refresh_store',
        {'stores': ['sessions'], 'entity_id': sid},
        undo_id=notice['undo_id'],
        ephemeral=False,
    )
    return ToolOutcome.success(
        f'{label}.',
        undo=notice,
        notices=[notice],
        ui_action=event,
    )


@tool(
    category=APP_CONTROL_RISK_CATEGORY,
    retryable=False,
    max_attempts=1,
    occupies_execution_slot=False,
    supported_interfaces=['web', 'ws'],
)
async def manage_app_ui(
    action: str,
    kind: str = '',
    target_id: str = '',
    section: str = '',
    tab: str = '',
    subtab: str = '',
    mode: str = '',
    focus: str = '',
    filter: str = '',
    expanded: bool = False,
    focus_stage: bool = True,
    path: str = '',
    replace: bool = False,
    key: str = '',
    value: Any = None,
    op: str = '',
    session_id: str = '',
    title: str = '',
    project_id: str | None = None,
    snoozed_until: str = '',
    snooze_preset: str = '',
    duration_minutes: int | None = None,
) -> ToolOutcome:
    """Inspect and control the Cognitrix UI for the signed-in person's active chat.

    Actions:
    - "get_active_view": read the sanitized active route, stage, and UI state.
    - "open_stage": open one of the 15 canonical Stage kinds (artifact, hosted_app,
      computer, settings, task, swarm, project, inbox, usage, connections, agent,
      meeting, board, arena, files) with ownership verification and Undo.
    - "close_stage": close the Dynamic Stage (optionally scoped to kind/target_id).
    - "navigate": navigate to an allowlisted internal Cognitrix route (no external URLs).
    - "set_ui": update UI preferences (shellMode, theme, color_mode, voice_read_aloud,
      language, sidebarOpen) with Undo.
    - "manage_thread": rename, pin, unpin, archive, unarchive, done, reopen, snooze,
      unsnooze, or move_project on a thread (use session_id="this" for the current chat).
      Deleting threads is not supported.
    """
    raw_params: dict[str, Any] = {
        'action': action,
        'kind': kind,
        'target_id': target_id,
        'section': section,
        'tab': tab,
        'subtab': subtab,
        'mode': mode,
        'focus': focus,
        'filter': filter,
        'expanded': expanded,
        'focus_stage': focus_stage,
        'path': path,
        'replace': replace,
        'key': key,
        'value': value,
        'op': op,
        'session_id': session_id,
        'title': title,
        'project_id': project_id,
        'snoozed_until': snoozed_until,
        'snooze_preset': snooze_preset,
        'duration_minutes': duration_minutes,
    }
    secret_err = check_no_secrets(raw_params)
    if secret_err is not None:
        return ToolOutcome.failure('secret_rejected', secret_err, denied=True)

    norm_action = str(action or '').strip().lower()
    read_only = norm_action == 'get_active_view'
    turn_err = require_own_turn(
        norm_action,
        tool_name='manage_app_ui',
        read_only=read_only,
        params=raw_params,
    )
    if turn_err is not None:
        return ToolOutcome.failure('permission_denied', turn_err, denied=True)

    ctx = current_execution_context()
    user_id = str(ctx.user_id or '').strip()
    current_sid = str(ctx.session_id or '').strip()
    if not current_sid:
        live = live_session.get()
        if live is not None and getattr(live, 'id', None):
            current_sid = str(live.id)

    if norm_action == 'get_active_view':
        return await _handle_get_active_view(user_id)

    if norm_action == 'open_stage':
        return await _handle_open_stage(
            user_id,
            current_sid,
            kind=kind,
            target_id=target_id,
            section=section,
            tab=tab,
            subtab=subtab,
            mode=mode,
            focus=focus,
            filter_name=filter,
            expanded=expanded,
            focus_stage=focus_stage,
        )

    if norm_action == 'close_stage':
        return await _handle_close_stage(
            user_id,
            current_sid,
            kind=kind,
            target_id=target_id,
        )

    if norm_action == 'navigate':
        return await _handle_navigate(
            user_id,
            current_sid,
            path=path,
            replace=replace,
        )

    if norm_action == 'set_ui':
        return await _handle_set_ui(
            user_id,
            current_sid,
            key=key,
            value=value,
        )

    if norm_action == 'manage_thread':
        return await _handle_manage_thread(
            user_id,
            current_sid,
            op=op,
            target_session_id=session_id,
            title=title,
            project_id=project_id,
            snoozed_until=snoozed_until,
            snooze_preset=snooze_preset,
            duration_minutes=duration_minutes,
        )

    return ToolOutcome.failure(
        'unknown_action',
        f"Unknown action '{action}'. Use get_active_view, open_stage, close_stage, navigate, set_ui, or manage_thread.",
    )


# Match canonical display name required by the Option A specification.
manage_app_ui.name = 'Manage App UI'
