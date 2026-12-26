"""Durable, revision-checked Undo store for Cognitrix app self-control.

Every Tier 1 app mutation records an ``AppControlUndo`` row with a canonical
SHA-256 ``after_hash`` of the post-mutation state (after scrubbing any secret
keys or secret-shaped values). Executing an undo verifies ownership, expiry
(30 minutes), current admin role if required, and live state drift (returning
``409 stale_undo`` unless ``force=True``), then claims the row atomically in
SQL before dispatching to the registered domain restorer.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from pydantic import field_validator

from cognitrix import audit, themes
from cognitrix.app_control import guard
from cognitrix.app_control.models import ChangeCategory, StageLink
from cognitrix.db import Model, sql

logger = logging.getLogger('cognitrix.log')

UNDO_TTL_SECONDS = 1800
UNDO_CLAIM_LEASE_SECONDS = 30
MAX_PENDING_PER_USER = 50
MAX_LIST_PENDING = 20
MAX_BATCH_STATUS = 100

RestorerFn = Callable[..., Awaitable[dict[str, Any] | list[str] | None] | dict[str, Any] | list[str] | None]
ReaderFn = Callable[['AppControlUndo'], Awaitable[Any] | Any]
BeforeProjectorFn = Callable[['AppControlUndo'], Any]

_RESTORERS: dict[str, RestorerFn] = {}
_READERS: dict[str, ReaderFn] = {}
_REFRESH_STORES: dict[str, tuple[str, ...]] = {}
_BEFORE_PROJECTORS: dict[str, BeforeProjectorFn] = {}

# Extra undo-specific secret keys beyond guard._is_secret_key (e.g. HTTP auth headers).
_EXTRA_SECRET_KEYS = frozenset({
    'authorization', 'x-api-key', 'helicone-auth', 'bearer',
    'key_hash', 'callback_url',
})

# Multi-line PEM blocks and extended token prefixes layered on top of guard._SECRET_VALUE_RE.
_EXTRA_SECRET_VALUE_PATTERNS = (
    re.compile(r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)'),
    re.compile(r'\bgh[usr]_[A-Za-z0-9]{20,}\b'),
    re.compile(r'\bxox[ars]-[A-Za-z0-9-]{10,}\b'),
)


class VersionedState:
    """Live-state snapshot paired with an optimistic-concurrency version token."""

    __slots__ = ('state', 'version')

    def __init__(self, state: Any, version: Any) -> None:
        self.state = state
        self.version = version


class UndoError(Exception):
    """Base error for undo execution."""


class UndoNotFound(UndoError):
    """Missing or foreign undo record (HTTP 404)."""


class UndoForbidden(UndoError):
    """Caller no longer holds required admin privileges (HTTP 403)."""


class UndoExpired(UndoError):
    """Undo window has elapsed (HTTP 410)."""


class UndoInProgress(UndoError):
    """Another undo execution for this record is currently in flight (HTTP 409)."""


class UndoConflict(UndoError):
    """Restoring the prior state conflicts with another existing resource (HTTP 409)."""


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
    return low in _EXTRA_SECRET_KEYS or guard._is_secret_key(low)


def _redact_string(value: str) -> str:
    out = value
    for pattern in _EXTRA_SECRET_VALUE_PATTERNS:
        out = pattern.sub('[REDACTED]', out)
    return guard._SECRET_VALUE_RE.sub('[REDACTED]', out)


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


def _claim_is_active(claimed_at_ts: Any, *, now: float) -> bool:
    try:
        claimed = float(claimed_at_ts or 0.0)
    except (TypeError, ValueError):
        return False
    return claimed > 0.0 and (now - claimed) < UNDO_CLAIM_LEASE_SECONDS


def _wire_state_from_fields(
    status: Any,
    expires_at_ts: Any,
    *,
    now: float,
    claimed_at_ts: Any = None,
) -> str:
    st = str(status or '')
    if st == 'undone':
        return 'undone'
    if st == 'expired':
        return 'expired'
    if st == 'undoing' and _claim_is_active(claimed_at_ts, now=now):
        return 'applied'
    try:
        exp = float(expires_at_ts or 0.0)
    except (TypeError, ValueError):
        exp = 0.0
    if exp and now > exp:
        return 'expired'
    return 'applied'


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
    claimed_at_ts: float = 0.0
    undone_at: str | None = None
    result_json: str = ''

    @field_validator('result_json', mode='before')
    @classmethod
    def _coerce_result_json(cls, value: Any) -> str:
        return '' if value is None else str(value)

    @field_validator('claimed_at_ts', mode='before')
    @classmethod
    def _coerce_claimed_at_ts(cls, value: Any) -> float:
        return 0.0 if value is None else float(value)

    def before_data(self) -> Any:
        return _parse_json(self.before_json, {})

    def after_data(self) -> Any:
        return _parse_json(self.after_json, {})

    def stage_link(self) -> dict[str, Any] | None:
        parsed = _parse_json(self.stage_link_json, None)
        return parsed if isinstance(parsed, dict) else None

    def result_data(self) -> tuple[list[str], list[dict[str, Any]]] | None:
        parsed = _parse_json(self.result_json, None)
        if not isinstance(parsed, dict):
            return None
        return _normalize_restorer_result(parsed)

    def is_claim_active(self, *, now: float | None = None) -> bool:
        if self.status != 'undoing':
            return False
        current = time.time() if now is None else float(now)
        return _claim_is_active(self.claimed_at_ts, now=current)

    def is_expired(self, *, now: float | None = None) -> bool:
        if self.status == 'expired':
            return True
        if self.status == 'undone':
            return False
        current = time.time() if now is None else float(now)
        if self.status == 'undoing' and _claim_is_active(self.claimed_at_ts, now=current):
            return False
        return bool(self.expires_at_ts) and current > float(self.expires_at_ts)

    def wire_state(self, *, now: float | None = None) -> str:
        current = time.time() if now is None else float(now)
        return _wire_state_from_fields(
            self.status,
            self.expires_at_ts,
            now=current,
            claimed_at_ts=self.claimed_at_ts,
        )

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


def register_restorer(
    target_kind: str,
    restorer: RestorerFn,
    reader: ReaderFn | None = None,
    *,
    refresh_stores: Sequence[str] | None = None,
    before_projector: BeforeProjectorFn | None = None,
) -> None:
    """Register a domain restorer (and optional live-state reader / fallback refresh stores)."""
    kind = str(target_kind or '').strip()
    if not kind:
        raise ValueError('target_kind must be non-empty')
    _RESTORERS[kind] = restorer
    if reader is not None:
        _READERS[kind] = reader
    else:
        _READERS.pop(kind, None)
    if refresh_stores is not None:
        _REFRESH_STORES[kind] = tuple(str(s) for s in refresh_stores if s)
    else:
        _REFRESH_STORES.pop(kind, None)
    if before_projector is not None:
        _BEFORE_PROJECTORS[kind] = before_projector
    else:
        _BEFORE_PROJECTORS.pop(kind, None)


def unregister_restorer(target_kind: str) -> None:
    kind = str(target_kind or '').strip()
    _RESTORERS.pop(kind, None)
    _READERS.pop(kind, None)
    _REFRESH_STORES.pop(kind, None)
    _BEFORE_PROJECTORS.pop(kind, None)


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
        claimed_at_ts=0.0,
        undone_at=None,
        result_json='',
    )
    await row.save()
    await _prune_pending(owner)
    return row


async def _atomic_claim(
    undo_id: str,
    user_id: str,
    *,
    claimed_at_ts: float,
    stale_before_ts: float | None = None,
) -> int:
    """Atomically transition ``pending`` (or stale ``undoing``) -> ``undoing``."""
    dbms = sql.backend()
    if dbms in sql.SQL_BACKENDS:
        m = sql.marker(dbms)
        table = AppControlUndo.table_name()
        if stale_before_ts is not None:
            return await sql.run(
                f"UPDATE {table} SET status = {m('undoing')}, claimed_at_ts = {m('claimed_at_ts')} "
                f"WHERE id = {m('id')} AND user_id = {m('user_id')} "
                f"AND (status = {m('pending')} OR (status = {m('undoing_match')} "
                f"AND (claimed_at_ts IS NULL OR claimed_at_ts <= {m('stale_before')})))",
                {
                    'undoing': 'undoing',
                    'claimed_at_ts': float(claimed_at_ts),
                    'id': str(undo_id),
                    'user_id': str(user_id),
                    'pending': 'pending',
                    'undoing_match': 'undoing',
                    'stale_before': float(stale_before_ts),
                },
            )
        return await sql.run(
            f"UPDATE {table} SET status = {m('undoing')}, claimed_at_ts = {m('claimed_at_ts')} "
            f"WHERE id = {m('id')} AND user_id = {m('user_id')} AND status = {m('pending')}",
            {
                'undoing': 'undoing',
                'claimed_at_ts': float(claimed_at_ts),
                'id': str(undo_id),
                'user_id': str(user_id),
                'pending': 'pending',
            },
        )
    claimed = int(
        await AppControlUndo.update_one(
            {'id': str(undo_id), 'user_id': str(user_id), 'status': 'pending'},
            {'status': 'undoing', 'claimed_at_ts': float(claimed_at_ts)},
        )
        or 0
    )
    if claimed == 0 and stale_before_ts is not None:
        claimed = int(
            await AppControlUndo.update_one(
                {
                    'id': str(undo_id),
                    'user_id': str(user_id),
                    'status': 'undoing',
                    'claimed_at_ts': {'$lte': float(stale_before_ts)},
                },
                {'status': 'undoing', 'claimed_at_ts': float(claimed_at_ts)},
            )
            or 0
        )
    return claimed


async def _finalize_claim(
    undo_id: str,
    user_id: str,
    undone_at: str,
    result_json: str = '',
) -> int:
    """Transition ``undoing -> undone`` and record ``undone_at``/``result_json`` after restorer succeeds."""
    dbms = sql.backend()
    if dbms in sql.SQL_BACKENDS:
        m = sql.marker(dbms)
        table = AppControlUndo.table_name()
        return await sql.run(
            f"UPDATE {table} SET status = {m('done')}, undone_at = {m('undone_at')}, "
            f"result_json = {m('result_json')}, claimed_at_ts = 0 "
            f"WHERE id = {m('id')} AND user_id = {m('user_id')} AND status = {m('undoing')}",
            {
                'done': 'undone',
                'undone_at': undone_at,
                'result_json': result_json,
                'id': str(undo_id),
                'user_id': str(user_id),
                'undoing': 'undoing',
            },
        )
    return int(
        await AppControlUndo.update_one(
            {'id': str(undo_id), 'user_id': str(user_id), 'status': 'undoing'},
            {'status': 'undone', 'undone_at': undone_at, 'result_json': result_json, 'claimed_at_ts': 0.0},
        )
        or 0
    )


async def _rollback_claim(undo_id: str, user_id: str) -> None:
    """Roll back an in-flight ``undoing`` claim to ``pending`` on restorer error/conflict."""
    try:
        dbms = sql.backend()
        if dbms in sql.SQL_BACKENDS:
            m = sql.marker(dbms)
            table = AppControlUndo.table_name()
            await sql.run(
                f"UPDATE {table} SET status = {m('pending')}, undone_at = NULL, claimed_at_ts = 0 "
                f"WHERE id = {m('id')} AND user_id = {m('user_id')} AND status = {m('undoing')}",
                {
                    'pending': 'pending',
                    'id': str(undo_id),
                    'user_id': str(user_id),
                    'undoing': 'undoing',
                },
            )
        else:
            await AppControlUndo.update_one(
                {'id': str(undo_id), 'user_id': str(user_id), 'status': 'undoing'},
                {'status': 'pending', 'undone_at': None, 'claimed_at_ts': 0.0},
            )
    except Exception:
        logger.exception('Could not roll back failed undo claim %s', undo_id)


async def _live_matches_before(record: AppControlUndo, reader: ReaderFn | None) -> bool:
    """True when a live read confirms the restorer already committed the restored state."""
    if reader is None or not record.after_hash:
        return False
    projector = _BEFORE_PROJECTORS.get(record.target_kind)
    expected_before = projector(record) if projector is not None else record.before_data()
    before_hash = state_hash(_redact_secrets(expected_before))
    if before_hash == record.after_hash:
        return False
    try:
        raw_current = await _maybe_await(reader(record))
        current_state = _redact_secrets(
            raw_current.state if isinstance(raw_current, VersionedState) else raw_current
        )
        return state_hash(current_state) == before_hash
    except Exception:
        logger.debug('Could not check live state during claim recovery for %s', record.id, exc_info=True)
        return False


async def _recover_interrupted_claim(
    record: AppControlUndo,
    owner: str,
    reader: ReaderFn | None,
    current_ts: float,
) -> None:
    """Clean up an ``undoing`` claim interrupted by cancellation or non-Exception BaseException."""
    if await _live_matches_before(record, reader):
        fallback_stores = list(_REFRESH_STORES.get(record.target_kind, ()))
        await _finalize_claim(
            str(record.id),
            owner,
            _iso_utc(current_ts),
            result_json=_serialize_undo_result(fallback_stores, []),
        )
        return
    await _rollback_claim(str(record.id), owner)


def _accepts_expected_version(fn: Callable[..., Any]) -> bool:
    try:
        return 'expected_version' in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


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


def _serialize_undo_result(refresh_stores: list[str], ui_actions: list[dict[str, Any]]) -> str:
    payload = _redact_secrets({
        'refresh_stores': list(refresh_stores),
        'ui_actions': list(ui_actions),
    })
    return json.dumps(payload, default=str, ensure_ascii=False)


def _already_undone_response(record: AppControlUndo) -> dict[str, Any]:
    stored = record.result_data()
    if stored is not None:
        refresh_stores, ui_actions = stored
    else:
        refresh_stores = list(_REFRESH_STORES.get(record.target_kind, ()))
        ui_actions = []
    return {
        'status': 'already_undone',
        'undone': True,
        'already_undone': True,
        'undo_id': str(record.id),
        'label': record.label,
        'refresh_stores': refresh_stores,
        'ui_actions': ui_actions,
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

    current_ts = time.time() if now is None else float(now)
    stale_before_ts = current_ts - UNDO_CLAIM_LEASE_SECONDS

    if record.status == 'undone':
        return _already_undone_response(record)
    if record.status == 'undoing' and record.is_claim_active(now=current_ts):
        raise UndoInProgress('This undo is already in progress.')

    # A stale ``undoing`` row (e.g. process crash mid-restorer) may already have committed.
    if record.status == 'undoing':
        reader = _READERS.get(record.target_kind)
        if await _live_matches_before(record, reader):
            fallback_stores = list(_REFRESH_STORES.get(record.target_kind, ()))
            await _finalize_claim(
                str(record.id),
                owner,
                _iso_utc(current_ts),
                result_json=_serialize_undo_result(fallback_stores, []),
            )
            refreshed = await AppControlUndo.get(str(record.id))
            return _already_undone_response(refreshed or record)

    if record.is_expired(now=current_ts):
        if record.status in ('pending', 'undoing'):
            try:
                await AppControlUndo.update_one(
                    {'id': str(record.id), 'user_id': owner, 'status': record.status},
                    {'status': 'expired', 'claimed_at_ts': 0.0},
                )
            except Exception:
                logger.debug('Could not mark undo record %s expired', record.id, exc_info=True)
        raise UndoExpired('This undo window has expired.')

    if record.requires_admin and not is_admin:
        raise UndoForbidden('Admin access is required to undo this change.')

    restorer = _RESTORERS.get(record.target_kind)
    if restorer is None:
        try:
            from cognitrix.tools.app_control import register_restorers as _register_app_control_restorers

            _register_app_control_restorers()
        except Exception:
            logger.debug('Could not lazily load app-control restorers', exc_info=True)
        restorer = _RESTORERS.get(record.target_kind)
    if restorer is None:
        raise UndoError(f'No undo restorer registered for target kind "{record.target_kind}".')

    expected_version: Any = None
    reader = _READERS.get(record.target_kind)
    if not force and record.after_hash and reader is not None:
        raw_current = await _maybe_await(reader(record))
        if isinstance(raw_current, VersionedState):
            expected_version = raw_current.version
            current_state = _redact_secrets(raw_current.state)
        else:
            current_state = _redact_secrets(raw_current)
        if state_hash(current_state) != record.after_hash:
            raise UndoStale(
                current=current_state,
                saved_before=record.before_data(),
                stage_link=record.stage_link(),
            )

    claimed = await _atomic_claim(
        str(record.id),
        owner,
        claimed_at_ts=current_ts,
        stale_before_ts=stale_before_ts,
    )
    if claimed != 1:
        refreshed = await AppControlUndo.get(str(record.id))
        if refreshed is not None and str(refreshed.user_id) == owner:
            if refreshed.status == 'undoing':
                raise UndoInProgress('This undo is already in progress.')
            if refreshed.status == 'undone':
                return _already_undone_response(refreshed)
            if refreshed.is_expired(now=current_ts):
                raise UndoExpired('This undo window has expired.')
        raise UndoNotFound('Undo record not found.')

    try:
        if _accepts_expected_version(restorer):
            raw_result = await _maybe_await(
                restorer(record, expected_version=None if force else expected_version)
            )
        else:
            raw_result = await _maybe_await(restorer(record))
    except themes.ThemeVersionConflict:
        await _rollback_claim(str(record.id), owner)
        live_current: Any = None
        if reader is not None:
            try:
                fresh = await _maybe_await(reader(record))
                live_current = _redact_secrets(
                    fresh.state if isinstance(fresh, VersionedState) else fresh
                )
            except Exception:
                logger.debug('Could not re-read live state after version conflict for %s', record.id, exc_info=True)
        raise UndoStale(
            current=live_current,
            saved_before=record.before_data(),
            stage_link=record.stage_link(),
        ) from None
    except Exception:
        await _rollback_claim(str(record.id), owner)
        raise
    except BaseException:
        try:
            await asyncio.shield(_recover_interrupted_claim(record, owner, reader, current_ts))
        except BaseException:
            logger.debug('Interrupted undo claim recovery did not finish for %s', record.id, exc_info=True)
        raise

    refresh_stores, ui_actions = _normalize_restorer_result(raw_result)
    undone_at = _iso_utc(current_ts)
    await asyncio.shield(
        _finalize_claim(
            str(record.id),
            owner,
            undone_at,
            result_json=_serialize_undo_result(refresh_stores, ui_actions),
        )
    )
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
    dbms = sql.backend()
    if dbms in sql.SQL_BACKENDS:
        m = sql.marker(dbms)
        table = AppControlUndo.table_name()
        placeholders: list[str] = []
        params: dict[str, Any] = {'user_id': owner}
        for idx, uid in enumerate(wanted):
            key = f'id_{idx}'
            placeholders.append(m(key))
            params[key] = uid
        rows = await sql.fetch(
            f"SELECT {sql.column(dbms, 'id')}, {sql.column(dbms, 'status')}, "
            f"{sql.column(dbms, 'expires_at_ts')}, {sql.column(dbms, 'claimed_at_ts')} "
            f"FROM {table} "
            f"WHERE {sql.column(dbms, 'user_id')} = {m('user_id')} "
            f"AND {sql.column(dbms, 'id')} IN ({', '.join(placeholders)})",
            params,
        )
        for row in rows:
            rid = str(row.get('id') or '')
            if rid:
                states[rid] = _wire_state_from_fields(
                    row.get('status'),
                    row.get('expires_at_ts'),
                    now=current_ts,
                    claimed_at_ts=row.get('claimed_at_ts'),
                )
        return states

    rows = await AppControlUndo.find({'user_id': owner, 'id': {'$in': wanted}}) or []
    for row in rows:
        if str(row.user_id) != owner:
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


async def _read_theme_state(record: AppControlUndo) -> VersionedState:
    row = await themes.get_settings(record.user_id)
    live = themes.project(row)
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

    return VersionedState(snapshot, themes.row_version(row))


async def _restore_theme(
    record: AppControlUndo,
    *,
    expected_version: int | None = None,
) -> dict[str, Any]:
    before = record.before_data()
    if not isinstance(before, dict):
        return {'refresh_stores': ['theme'], 'ui_actions': []}

    await themes.restore_snapshot(
        record.user_id,
        before,
        expected_version=expected_version,
    )
    return {'refresh_stores': ['theme'], 'ui_actions': []}


def _project_theme_before(record: AppControlUndo) -> Any:
    """Project stored theme ``before_data`` into the same shape returned by ``_read_theme_state``."""
    before = record.before_data()
    if not isinstance(before, dict):
        return before
    projected: dict[str, Any] = {
        'mode': before.get('mode'),
        'light': before.get('light'),
        'dark': before.get('dark'),
    }
    after = record.after_data()
    after_theme = after.get('theme') if isinstance(after, dict) else None
    before_theme = before.get('theme') if isinstance(before, dict) else None
    created_id = before.get('created') if isinstance(before, dict) else None
    if isinstance(before_theme, dict):
        projected['theme'] = before_theme
    elif (isinstance(created_id, str) and created_id) or (
        isinstance(after_theme, dict) and after_theme.get('id')
    ):
        # Creation undo deletes the created theme, so _read_theme_state yields theme=None.
        projected['theme'] = None
    if isinstance(before.get('artwork'), dict):
        projected['artwork'] = dict(before['artwork'])
    return projected


register_restorer(
    'theme',
    _restore_theme,
    reader=_read_theme_state,
    refresh_stores=('theme',),
    before_projector=_project_theme_before,
)
