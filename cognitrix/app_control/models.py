"""Shared Pydantic v2 wire models for Cognitrix app self-control.

Covers the Dynamic Stage link contract, Tier 1 ChangeNotice / Undo payloads,
inline native widget envelopes, live ``ui_action`` SSE events, and the
``/api/v1/app-control/undo/*`` request bodies.
"""
from __future__ import annotations

import re
from typing import Any, Literal
from urllib.parse import unquote

from pydantic import BaseModel, ConfigDict, Field, field_validator

_SAFE_STAGE_ROUTE = re.compile(r'^/(?!/)[A-Za-z0-9/_?=&.%+-]{0,512}(?:#[A-Za-z0-9_-]{1,64})?$')

StageKind = Literal[
    'artifact',
    'hosted_app',
    'computer',
    'settings',
    'task',
    'swarm',
    'project',
    'inbox',
    'usage',
    'connections',
    'agent',
    'meeting',
    'board',
    'arena',
    'files',
]

StoreKey = Literal[
    'theme',
    'inbox',
    'sessions',
    'agents',
    'tasks',
    'swarms',
    'meetings',
    'hosted_apps',
    'app_settings',
    'connected_apps',
    'channels',
    'credentials',
    'memories',
    'skills',
    'projects',
    'chat_model',
    'sandbox',
]

ChangeCategory = Literal['theme', 'setting', 'memory', 'thread', 'ui']
ChangeState = Literal['applied', 'undone', 'expired', 'stale']

UiActionName = Literal[
    'open_stage',
    'close_stage',
    'navigate',
    'set_ui',
    'refresh_store',
    'change_notice',
    'manage_thread',
    'highlight_widget',
]

WidgetKind = Literal[
    'settings_card',
    'inbox_stack',
    'live_run_strip',
    'auth_secret_card',
]


class StageLink(BaseModel):
    """Link from an inline notice or widget to a Dynamic Stage target or route."""

    label: str
    route: str
    stage: dict[str, Any] | None = None

    @field_validator('route')
    @classmethod
    def _validate_route(cls, value: str) -> str:
        if not isinstance(value, str) or not value:
            raise ValueError('StageLink.route must be a non-empty internal path starting with "/".')
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
            raise ValueError('StageLink.route must not contain control characters.')
        if not _SAFE_STAGE_ROUTE.match(value):
            raise ValueError('StageLink.route must be a safe internal path starting with "/".')
        path_only = value.split('?', 1)[0].split('#', 1)[0]
        decoded_path = unquote(path_only)
        if '\\' in decoded_path or '..' in path_only.split('/') or '..' in decoded_path.split('/'):
            raise ValueError('StageLink.route must not contain path traversal segments.')
        return value


class ChangeNoticePayload(BaseModel):
    """Structured Tier 1 change notice embedded in ToolOutcome and Undo APIs."""

    undo_id: str
    category: ChangeCategory
    label: str
    detail: str | None = None
    expires_at: str
    state: ChangeState = 'applied'
    stage_link: StageLink | None = None


class InlineWidgetPayload(BaseModel):
    """Structured inline native widget rendered under a tool call."""

    model_config = ConfigDict(extra='allow')

    widget_id: str
    kind: WidgetKind
    title: str | None = None
    subtitle: str | None = None
    tier: Literal[0, 1, 2, 3] = 1
    data: dict[str, Any] = Field(default_factory=dict)
    can_edit: bool = True
    undo_id: str | None = None
    stage_link: StageLink | None = None


class UiActionEvent(BaseModel):
    """Live session-scoped ``ui_action`` SSE event envelope."""

    type: Literal['ui_action'] = 'ui_action'
    action_id: str
    seq: int
    action: UiActionName
    payload: dict[str, Any] = Field(default_factory=dict)
    undo_id: str | None = None
    session_id: str = ''
    ephemeral: bool = False
    emitted_at: str


class UndoExecuteRequest(BaseModel):
    """Optional request body for ``POST /api/v1/app-control/undo/{undo_id}``."""

    force: bool = False


class UndoBatchStatusRequest(BaseModel):
    """Request body for ``POST /api/v1/app-control/undo/status``."""

    undo_ids: list[str] = Field(default_factory=list, max_length=100)
