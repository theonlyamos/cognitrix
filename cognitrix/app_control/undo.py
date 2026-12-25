"""Durable, revision-checked Undo store for Cognitrix app self-control.

Every Tier 1 app mutation records an ``AppControlUndo`` row with a canonical
SHA-256 ``after_hash`` of the post-mutation state (after scrubbing any secret
keys or secret-shaped values). Executing an undo verifies ownership, expiry
(30 minutes), current admin role if required, and live state drift (returning
``409 stale_undo`` unless ``force=True``), then claims the row atomically in
SQL before dispatching to the registered domain restorer.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from cognitrix import audit, themes
from cognitrix.app_control.models import ChangeCategory, StageLink
from cognitrix.db import Model, sql

logger = logging.getLogger('cognitrix.log')

UNDO_TTL_SECONDS = 1800
MAX_PENDING_PER_USER = 50
MAX_LIST_PENDING = 20
MAX_BATCH_STATUS = 100

RestorerFn = Callable[
    ['AppControlUndo'],
    Awaitable[dict[str, Any] | list[str] | None] | dict[str, Any] | list[str] | None,
]
ReaderFn = Callable[['AppControlUndo'], Awaitable[Any] | Any]

_RESTORERS: dict[str, RestorerFn] = {}
_READERS: dict[str, ReaderFn] = {}

_SECRET_EXACT_KEYS = frozenset({
    'api_key', 'apikey', 'api-key', 'password', 'passwd', 'token',
    'access_token', 'refresh_token', 'bot_token', 'app_token', 'auth_token',
    'id_token', 'csrf_token', 'session_token', 'secret', 'client_secret',
    'app_secret', 'oauth_secret', 'webhook_secret', 'signing_secret',
    'authorization', 'x-api-key', 'helicone-auth', 'bearer',
    'key_hash', 'callback_url', 'private_key', 'auth_key',
})

_SECRET_KEY_SUFFIXES = (
    '_secret', '_token', '_password', '_passwd', '_api_key', '_apikey',
    '_private_key', '_auth_key', '-secret', '-token', '-password', '-api-key',
)

_SECRET_VALUE_PATTERNS = (
    re.compile(r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)'),
    re.compile(r'\bsk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_-]{16,}\b'),
    re.compile(r'\bgh[pousr]_[A-Za-z0-9]{20,}\b'),
    re.compile(r'\bxox[baprs]-[A-Za-z0-9-]{10,}\b'),
    re.compile(r'\bAIza[0-9A-Za-z_-]{30,}\b'),
    re.compile(r'\bAKIA[0-9A-Z]{16}\b'),
)


class UndoError(Exception):
    """Base error for undo execution."""


class UndoNotFound(UndoError):
    """Missing or foreign undo record (HTTP 404)."""


class UndoForbidden(UndoError):
    """Caller no longer holds required admin privileges (HTTP 403)."""


class UndoExpired(UndoError):
    """Undo window has elapsed (HTTP 410)."""


class UndoStale(UndoError):
    """Live state changed after the mutation was recorded (HTTP 409)."""

    def __init__(
        self,
        *,
        current: Any,
        saved_before: Any,
        stage_link: dict[str, Any] | None = None,
    ) -> None:
        super().__init__('Changed since then — review before reverting.')
        self.current = current
        self.saved_before = saved_before
        self.stage_link = stage_link


def _is_secret_key(key: Any) -> bool:
    if not isinstance(key, str):
        return False
    low = key.strip().lower()
    if low in _SECRET_EXACT_KEYS:
        return True
    return any(low.endswith(suffix) for suffix in _SECRET_KEY_SUFFIXES)


def _redact_string(value: str) -> str:
    out = value
    for pattern in _SECRET_VALUE_PATTERNS:
        out = pattern.sub('[REDACTED]', out)
    return out


def _redact_secrets(data: Any) -> Any:
    """Recursively strip secret-bearing keys and secret-shaped strings."""
    if isinstance(data, dict):
        return {
            k: ('***' if (_is_secret_key(k) and v not in (None, '')) else _redact_secrets(v))
            for k, v in data.items()
        }
    if isinstance(data, list):
        return [_redact_secrets(item) for item in data]
    if isinstance(data, tuple):
        return [_redact_secrets(item) for item in data]
    if isinstance(data, str):
        return _redact_string(data)
    return data


def state_hash(obj: Any) -> str:
    """Canonical SHA-256 digest of a JSON-serializable state snapshot."""
    canonical = json.dumps(obj, sort_keys=True, separators=(',', ':'), default=str, ensure_ascii=False)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), UTC).isoformat().replace('+00:00', 'Z')


def _default_category(target_kind: str) -> ChangeCategory:
    kind = str(target_kind or '').strip().lower()
    if kind == 'theme' or kind.startswith('theme_'):
        return 'theme'
    if kind == 'memory' or kind.startswith('memory_'):
        return 'memory'
    if kind.startswith('session') or kind.startswith('thread'):
        return 'thread'
    if kind.startswith('ui_') or kind == 'ui':
        return 'ui'
    return 'setting'


def _parse_json(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


class AppControlUndo(Model):
    """Durable, user-scoped undo record for a single Tier 1 app-control mutation."""

    __table_name__ = 'app_control_undos'

    user_id: str
    session_id: str = ''
    tool_name: str = ''
    action: str = ''
    target_kind: str
    target_ref: str = ''
    label: str
    before_json: str = '{}'
    after_json: str = '{}'
    after_hash: str = ''
    stage_link_json: str = ''
    requires_admin: bool = False
    status: str = 'pending'
    created_at_ts: float = 0.0
    expires_at_ts: float = 0.0
    undone_at: str | None = None

    def before_data(self) -> Any:
        return _parse_json(self.before_json, {})

    def after_data(self) -> Any:
        return _parse_json(self.after_json, {})

    def stage_link(self) -> dict[str, Any] | None:
        parsed = _parse_json(self.stage_link_json, None)
        return parsed if isinstance(parsed, dict) else None

    def is_expired(self, *, now: float | None = None) -> bool:
        if self.status == 'expired':
            return True
        if self.status == 'undone':
            return False
        current = time.time() if now is None else float(now)
        return bool(self.expires_at_ts) and current > float(self.expires_at_ts)

    def wire_state(self, *, now: float | None = None) -> str:
        if self.status == 'undone':
            return 'undone'
        if self.is_expired(now=now):
            return 'expired'
        return 'applied'

    def expires_at_iso(self) -> str:
        ts = float(self.expires_at_ts or self.created_at_ts or time.time())
        return _iso_utc(ts)

    def to_notice(
        self,
        *,
        category: ChangeCategory | None = None,
        detail: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        return {
            'undo_id': str(self.id),
            'category': category or _default_category(self.target_kind),
            'label': self.label,
            'detail': detail,
            'expires_at': self.expires_at_iso(),
            'state': self.wire_state(now=now),
            'stage_link': self.stage_link(),
        }


def register_restorer(target_kind: str, restorer: RestorerFn, reader: ReaderFn | None = None) -> None:
    """Register a domain restorer (and optional live-state reader for drift checks)."""
    kind = str(target_kind or '').strip()
    if not kind:
        raise ValueError('target_kind must be non-empty')
    _RESTORERS[kind] = restorer
    if reader is not None:
        _READERS[kind] = reader
    else:
        _READERS.pop(kind, None)


def unregister_restorer(target_kind: str) -> None:
    kind = str(target_kind or '').strip()
    _RESTORERS.pop(kind, None)
    _READERS.pop(kind, None)


def _normalize_stage_link(stage_link: StageLink | dict[str, Any] | None) -> str:
    if stage_link is None:
        return ''
    if isinstance(stage_link, StageLink):
        payload = stage_link.model_dump()
    elif isinstance(stage_link, dict):
        payload = StageLink.model_validate(stage_link).model_dump()
    else:
        return ''
    return json.dumps(_redact_secrets(payload), ensure_ascii=False)


async def _prune_pending(user_id: str) -> None:
    rows = await AppControlUndo.find({'user_id': str(user_id), 'status': 'pending'}) or []
    if len(rows) <= MAX_PENDING_PER_USER:
        return
    rows.sort(key=lambda r: (float(r.created_at_ts or 0.0), str(r.id)))
    excess = rows[: len(rows) - MAX_PENDING_PER_USER]
    for row in excess:
        try:
            await AppControlUndo.delete_many({'id': str(row.id), 'user_id': str(user_id)})
        except Exception:
            logger.debug('Could not prune old undo record %s', row.id, exc_info=True)


async def record_undo(
    *,
    user_id: str,
    target_kind: str,
    label: str,
    before: Any,
    after: Any,
    tool_name: str = '',
    action: str = '',
    target_ref: str = '',
    session_id: str = '',
    stage_link: StageLink | dict[str, Any] | None = None,
    requires_admin: bool = False,
    ttl_seconds: int = UNDO_TTL_SECONDS,
    now: float | None = None,
) -> AppControlUndo:
    """Persist a secret-redacted, revision-hashed undo snapshot and prune overflow."""
    owner = str(user_id or '').strip()
    if not owner:
        raise ValueError('user_id is required to record an undo snapshot')
    created_ts = time.time() if now is None else float(now)
    expires_ts = created_ts + max(1, int(ttl_seconds))

    clean_before = _redact_secrets(before)
    clean_after = _redact_secrets(after)
    undo_id = f'und_{uuid.uuid4().hex[:16]}'

    row = AppControlUndo(
        id=undo_id,
        user_id=owner,
        session_id=str(session_id or ''),
        tool_name=str(tool_name or ''),
        action=str(action or ''),
        target_kind=str(target_kind),
        target_ref=str(target_ref or ''),
        label=str(label or '')[:200],
        before_json=json.dumps(clean_before, default=str, ensure_ascii=False),
        after_json=json.dumps(clean_after, default=str, ensure_ascii=False),
        after_hash=state_hash(clean_after),
        stage_link_json=_normalize_stage_link(stage_link),
        requires_admin=bool(requires_admin),
        status='pending',
        created_at_ts=created_ts,
        expires_at_ts=expires_ts,
        undone_at=None,
    )
    await row.save()
    await _prune_pending(owner)
    return row


async def _atomic_claim(undo_id: str, user_id: str, undone_at: str) -> int:
    dbms = sql.backend()
    if dbms in sql.SQL_BACKENDS:
        m = sql.marker(dbms)
        table = AppControlUndo.table_name()
        return await sql.run(
            f"UPDATE {table} SET status = {m('done')}, undone_at = {m('undone_at')} "
            f"WHERE id = {m('id')} AND user_id = {m('user_id')} AND status = {m('pending')}",
            {
                'done': 'undone',
                'undone_at': undone_at,
                'id': str(undo_id),
                'user_id': str(user_id),
                'pending': 'pending',
            },
        )
    return int(
        await AppControlUndo.update_one(
            {'id': str(undo_id), 'user_id': str(user_id), 'status': 'pending'},
            {'status': 'undone', 'undone_at': undone_at},
        )
        or 0
    )


async def _rollback_claim(undo_id: str, user_id: str) -> None:
    try:
        dbms = sql.backend()
        if dbms in sql.SQL_BACKENDS:
            m = sql.marker(dbms)
            table = AppControlUndo.table_name()
            await sql.run(
                f"UPDATE {table} SET status = {m('pending')}, undone_at = NULL "
                f"WHERE id = {m('id')} AND user_id = {m('user_id')} AND status = {m('done')}",
                {
                    'pending': 'pending',
                    'id': str(undo_id),
                    'user_id': str(user_id),
                    'done': 'undone',
                },
            )
        else:
            await AppControlUndo.update_one(
                {'id': str(undo_id), 'user_id': str(user_id), 'status': 'undone'},
                {'status': 'pending', 'undone_at': None},
            )
    except Exception:
        logger.exception('Could not roll back failed undo claim %s', undo_id)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _normalize_restorer_result(result: Any) -> tuple[list[str], list[dict[str, Any]]]:
    if result is None:
        return [], []
    if isinstance(result, list):
        return [str(s) for s in result if s], []
    if isinstance(result, dict):
        stores = [str(s) for s in (result.get('refresh_stores') or []) if s]
        actions = [dict(a) for a in (result.get('ui_actions') or []) if isinstance(a, dict)]
        return stores, actions
    return [], []


def _already_undone_response(record: AppControlUndo) -> dict[str, Any]:
    return {
        'status': 'already_undone',
        'undone': True,
        'already_undone': True,
        'undo_id': str(record.id),
        'label': record.label,
        'refresh_stores': [],
        'ui_actions': [],
    }


async def execute_undo(
    undo_id: str,
    *,
    user_id: str,
    is_admin: bool = False,
    force: bool = False,
    actor: str = '',
    now: float | None = None,
) -> dict[str, Any]:
    """Verify, atomically claim, and revert a recorded app-control change."""
    owner = str(user_id or '').strip()
    record = await AppControlUndo.get(str(undo_id))
    if record is None or str(record.user_id) != owner:
        raise UndoNotFound('Undo record not found.')

    if record.status == 'undone':
        return _already_undone_response(record)

    current_ts = time.time() if now is None else float(now)
    if record.is_expired(now=current_ts):
        if record.status == 'pending':
            try:
                await AppControlUndo.update_one(
                    {'id': str(record.id), 'user_id': owner, 'status': 'pending'},
                    {'status': 'expired'},
                )
            except Exception:
                logger.debug('Could not mark undo record %s expired', record.id, exc_info=True)
        raise UndoExpired('This undo window has expired.')

    if record.requires_admin and not is_admin:
        raise UndoForbidden('Admin access is required to undo this change.')

    restorer = _RESTORERS.get(record.target_kind)
    if restorer is None:
        raise UndoError(f'No undo restorer registered for target kind "{record.target_kind}".')

    reader = _READERS.get(record.target_kind)
    if not force and record.after_hash and reader is not None:
        current_state = _redact_secrets(await _maybe_await(reader(record)))
        if state_hash(current_state) != record.after_hash:
            raise UndoStale(
                current=current_state,
                saved_before=record.before_data(),
                stage_link=record.stage_link(),
            )

    undone_at = _iso_utc(current_ts)
    claimed = await _atomic_claim(str(record.id), owner, undone_at)
    if claimed != 1:
        refreshed = await AppControlUndo.get(str(record.id))
        if refreshed is not None and str(refreshed.user_id) == owner:
            if refreshed.status == 'undone':
                return _already_undone_response(refreshed)
            if refreshed.is_expired(now=current_ts):
                raise UndoExpired('This undo window has expired.')
        raise UndoNotFound('Undo record not found.')

    try:
        raw_result = await _maybe_await(restorer(record))
    except Exception:
        await _rollback_claim(str(record.id), owner)
        raise

    refresh_stores, ui_actions = _normalize_restorer_result(raw_result)
    try:
        audit.record(
            'settings',
            f'Undid: {record.label}',
            user_id=owner,
            actor=actor,
            target=record.target_ref or record.target_kind,
            detail=f'undo_id={record.id}',
            outcome='ok',
            session_id=record.session_id,
        )
    except Exception:
        logger.debug('Could not record undo audit event for %s', record.id, exc_info=True)

    return {
        'status': 'undone',
        'undone': True,
        'already_undone': False,
        'undo_id': str(record.id),
        'label': record.label,
        'refresh_stores': refresh_stores,
        'ui_actions': ui_actions,
    }


async def batch_status(
    user_id: str,
    undo_ids: list[str],
    *,
    now: float | None = None,
) -> dict[str, str]:
    """Return ``{undo_id: 'applied'|'undone'|'expired'}`` for caller-owned records."""
    owner = str(user_id or '').strip()
    current_ts = time.time() if now is None else float(now)
    wanted = list(dict.fromkeys(str(uid).strip() for uid in (undo_ids or []) if str(uid).strip()))[:MAX_BATCH_STATUS]
    if not wanted or not owner:
        return {}
    states: dict[str, str] = {}
    for uid in wanted:
        row = await AppControlUndo.get(uid)
        if row is None or str(row.user_id) != owner:
            continue
        states[str(row.id)] = row.wire_state(now=current_ts)
    return states


async def list_pending(
    user_id: str,
    *,
    session_id: str | None = None,
    limit: int = MAX_LIST_PENDING,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Return up to ``limit`` (default 20) unexpired pending records for the caller."""
    owner = str(user_id or '').strip()
    if not owner:
        return []
    current_ts = time.time() if now is None else float(now)
    capped = max(1, min(int(limit or MAX_LIST_PENDING), MAX_LIST_PENDING))
    conditions: dict[str, Any] = {'user_id': owner, 'status': 'pending'}
    if session_id:
        conditions['session_id'] = str(session_id)
    rows = await AppControlUndo.find(conditions) or []
    active = [row for row in rows if not row.is_expired(now=current_ts)]
    active.sort(key=lambda r: (-float(r.created_at_ts or 0.0), str(r.id)))
    items: list[dict[str, Any]] = []
    for row in active[:capped]:
        item = row.to_notice(now=current_ts)
        item.update({
            'session_id': row.session_id,
            'tool_name': row.tool_name,
            'action': row.action,
            'target_kind': row.target_kind,
            'target_ref': row.target_ref,
        })
        items.append(item)
    return items


# ---------------------------------------------------------------- built-in 'theme' restorer & reader


async def _read_theme_state(record: AppControlUndo) -> dict[str, Any]:
    live = themes.project(await themes.get_settings(record.user_id))
    after = record.after_data()
    before = record.before_data()
    snapshot: dict[str, Any] = {
        'mode': live['mode'],
        'light': live['light'],
        'dark': live['dark'],
    }

    after_theme = after.get('theme') if isinstance(after, dict) else None
    before_theme = before.get('theme') if isinstance(before, dict) else None
    created_id = before.get('created') if isinstance(before, dict) else None
    theme_id: str | None = None
    if isinstance(after_theme, dict) and after_theme.get('id'):
        theme_id = str(after_theme['id'])
    elif isinstance(before_theme, dict) and before_theme.get('id'):
        theme_id = str(before_theme['id'])
    elif isinstance(created_id, str) and created_id:
        theme_id = created_id
    if theme_id is not None:
        snapshot['theme'] = next((t for t in live['themes'] if t['id'] == theme_id), None)

    art_keys: set[str] = set()
    if isinstance(after, dict) and isinstance(after.get('artwork'), dict):
        art_keys.update(str(k) for k in after['artwork'])
    if isinstance(before, dict) and isinstance(before.get('artwork'), dict):
        art_keys.update(str(k) for k in before['artwork'])
    if art_keys:
        snapshot['artwork'] = {k: live['artwork'].get(k) for k in sorted(art_keys)}

    return snapshot


async def _restore_theme(record: AppControlUndo) -> dict[str, Any]:
    before = record.before_data()
    if not isinstance(before, dict):
        return {'refresh_stores': ['theme'], 'ui_actions': []}

    user_id = record.user_id
    created_id = before.get('created')
    if isinstance(created_id, str) and created_id:
        await themes.delete_theme(user_id, created_id)

    replaced_theme = before.get('theme')
    if isinstance(replaced_theme, dict) and replaced_theme.get('id'):
        await themes.save_theme(user_id, replaced_theme, theme_id=str(replaced_theme['id']))

    artwork_map = before.get('artwork')
    if isinstance(artwork_map, dict):
        live = themes.project(await themes.get_settings(user_id))
        custom = live['themes']
        for tid, art in artwork_map.items():
            if tid == created_id:
                continue
            if themes.theme_modes(str(tid), custom):
                await themes.set_artwork(user_id, str(tid), art)

    live = themes.project(await themes.get_settings(user_id))
    custom = live['themes']
    mode = before.get('mode')
    light = before.get('light')
    dark = before.get('dark')
    if light is not None and 'light' not in themes.theme_modes(str(light), custom):
        light = themes.DEFAULT_THEME_ID
    if dark is not None and 'dark' not in themes.theme_modes(str(dark), custom):
        dark = themes.DEFAULT_THEME_ID
    if mode is not None or light is not None or dark is not None:
        await themes.set_selection(
            user_id,
            mode=str(mode) if mode is not None else None,
            light=str(light) if light is not None else None,
            dark=str(dark) if dark is not None else None,
        )

    return {'refresh_stores': ['theme'], 'ui_actions': []}


register_restorer('theme', _restore_theme, reader=_read_theme_state)
