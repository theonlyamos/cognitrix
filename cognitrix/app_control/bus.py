"""Session-scoped live ``ui_action`` SSE event bus.

Mirrors ``switch_model._tell_chat_window``: reads ``web_turn_ctx``, requires an
``emit`` callback and a matching session id whenever the running session is
known (so helper agents and swarm workers cannot hijack a lead chat's UI),
suppresses hijack-sensitive actions on unattended, guest, public, limited, or
API-key turns, assigns a monotonic per-turn sequence number, and never raises.
"""
from __future__ import annotations

import inspect
import logging
import re
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote

logger = logging.getLogger('cognitrix.log')

EPHEMERAL_ACTIONS = frozenset({
    'open_stage',
    'close_stage',
    'navigate',
    'highlight_widget',
})

HIJACK_SENSITIVE_ACTIONS = frozenset({
    'open_stage',
    'close_stage',
    'navigate',
    'set_ui',
    'highlight_widget',
    'manage_thread',
})

_ALLOWED_ORIGINS = frozenset({'web', 'desktop', 'quick_ask'})
_SAFE_NAVIGATE_PATH = re.compile(r'^/(?!/)[A-Za-z0-9/_?=&.%+-]{0,512}$')

ALLOWED_INTERNAL_ROUTE_ROOTS: frozenset[str] = frozenset({
    'home',
    'dashboard',
    'chill',
    'chat',
    'agents',
    'tasks',
    'teams',
    'api-keys',
    'inbox',
    'automations',
    'apps',
    'artifacts',
    'knowledge',
    'projects',
    'meetings',
    'swarms',
    'board',
    'payments',
    'arena',
    'notifications',
    'settings',
})


def _fully_unquote(segment: str, *, max_rounds: int = 5) -> str | None:
    """Percent-decode a route segment until stable; returns None if still changing after max_rounds."""
    cur = segment
    for _ in range(max_rounds):
        nxt = unquote(cur)
        if nxt == cur:
            return cur
        cur = nxt
    return None if unquote(cur) != cur else cur


def is_allowed_internal_route(path: Any) -> bool:
    """True only for safe, allowlisted internal Cognitrix app routes."""
    if not isinstance(path, str):
        return False
    raw = path.strip()
    if not raw or not raw.startswith('/') or raw.startswith('//'):
        return False
    if '\\' in raw or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        return False
    if not _SAFE_NAVIGATE_PATH.match(raw):
        return False
    path_only = raw.split('?', 1)[0]
    if '//' in path_only:
        return False
    segments = [seg for seg in path_only.split('/') if seg]
    if not segments:
        return False
    for seg in segments:
        decoded = _fully_unquote(seg)
        if decoded is None:
            return False
        if decoded in ('.', '..') or '/' in decoded or '\\' in decoded:
            return False
        if any(ord(c) < 32 or ord(c) == 127 for c in decoded):
            return False
    return segments[0].lower() in ALLOWED_INTERNAL_ROUTE_ROOTS


def _active_session_id(explicit: str | None) -> str:
    if explicit:
        return str(explicit)
    try:
        from cognitrix.sessions.base import live_session

        sess = live_session.get()
        if sess is not None and getattr(sess, 'id', None):
            return str(sess.id)
    except Exception:
        pass
    try:
        from cognitrix.tools.utils import current_execution_context

        ctx = current_execution_context()
        if ctx.session_id:
            return str(ctx.session_id)
    except Exception:
        pass
    return ''


def _suppress_hijack_sensitive(ctx: dict[str, Any]) -> bool:
    """True when the current turn must not drive stage, navigation, or UI prefs."""
    from cognitrix.safety import caller_limits, permissions
    from cognitrix.swarms.tool_sets import worker_scope
    from cognitrix.tools.utils import current_execution_context

    if permissions.unattended_turn.get():
        return True
    if permissions.guest_run.get():
        return True
    if permissions.public_tools.get() is not None:
        return True
    if worker_scope.get() is not None:
        return True
    if (
        ctx.get('unattended_turn')
        or ctx.get('parent_session_id')
        or ctx.get('guest')
        or ctx.get('public')
    ):
        return True
    exec_ctx = current_execution_context()
    if exec_ctx.restricted:
        return True
    if caller_limits.of_turn(exec_ctx):
        return True
    origin = str(ctx.get('origin') or '').strip()
    if origin and origin not in _ALLOWED_ORIGINS:
        return True
    return False


def _next_seq(ctx: dict[str, Any]) -> int:
    seq = int(ctx.get('_ui_seq') or 0) + 1
    ctx['_ui_seq'] = seq
    return seq


async def emit_ui_action(
    action: str,
    payload: dict[str, Any],
    *,
    undo_id: str | None = None,
    ephemeral: bool | None = None,
    session_id: str | None = None,
) -> dict[str, Any] | None:
    """Emit a session-scoped ``ui_action`` SSE event if allowed. Never raises."""
    try:
        from cognitrix.safety.approval_gate import web_turn_ctx

        ctx = web_turn_ctx.get(None)
        if not isinstance(ctx, dict):
            return None
        emit = ctx.get('emit')
        if emit is None or not callable(emit):
            return None

        ctx_session_id = str(ctx.get('session_id') or '')
        known_session_id = _active_session_id(session_id)
        if known_session_id and ctx_session_id != known_session_id:
            return None

        action_name = str(action or '').strip()
        if not action_name:
            return None

        if action_name in HIJACK_SENSITIVE_ACTIONS and _suppress_hijack_sensitive(ctx):
            return None

        clean_payload = dict(payload) if isinstance(payload, dict) else {}
        if action_name == 'navigate':
            raw_path = clean_payload.get('path')
            if not is_allowed_internal_route(raw_path):
                return None
            clean_payload['path'] = raw_path.strip()

        is_ephemeral = (action_name in EPHEMERAL_ACTIONS) if ephemeral is None else bool(ephemeral)
        event: dict[str, Any] = {
            'type': 'ui_action',
            'action_id': f'uia_{uuid.uuid4().hex[:16]}',
            'seq': _next_seq(ctx),
            'action': action_name,
            'payload': clean_payload,
            'undo_id': undo_id,
            'session_id': ctx_session_id or known_session_id,
            'ephemeral': is_ephemeral,
            'emitted_at': datetime.now(UTC).isoformat().replace('+00:00', 'Z'),
        }

        result = emit(event)
        if inspect.isawaitable(result):
            await result
        return event
    except Exception:  # noqa: BLE001 - UI actions are best-effort and must never fail tool execution
        logger.debug('Could not emit ui_action %r', action, exc_info=True)
        return None
