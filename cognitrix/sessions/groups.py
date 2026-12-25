"""Thread grouping state: pin, snooze (with automatic resurfacing), and settle.

Snoozed threads store ``snoozed_until`` as a UTC ISO-8601 timestamp
(``YYYY-MM-DDTHH:MM:SSZ``). Once that time passes, reads treat the snooze as
expired so the thread automatically resurfaces into ``active`` (or ``pinned``)
without requiring a background cron job.

Settled threads store ``settled=True`` and ``settled_at`` (UTC ISO-8601) and
can be reopened at any time.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

logger = logging.getLogger(__name__)

ThreadGroup = Literal['archived', 'settled', 'snoozed', 'pinned', 'active']
SnoozePreset = Literal['1h', '3h', 'tomorrow', 'next_week']

SNOOZE_PRESETS: frozenset[str] = frozenset({'1h', '3h', 'tomorrow', 'next_week'})
MAX_SNOOZE_DAYS = 365 * 5
MAX_SNOOZE_MINUTES = MAX_SNOOZE_DAYS * 24 * 60


_MIN_UTC = datetime.min.replace(tzinfo=UTC)


def utc_now() -> datetime:
    """Current UTC timestamp."""
    return datetime.now(UTC)


def utc_now_naive() -> datetime:
    """Current UTC timestamp without tzinfo, safe for SQL TIMESTAMP / DATETIME columns."""
    return datetime.now(UTC).replace(tzinfo=None)


def format_utc(dt: datetime) -> str:
    """Format a datetime as canonical second-precision UTC ISO-8601 (``...Z``)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)
    return dt.replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def parse_utc(raw: Any, *, require_tz: bool = False) -> datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC datetime, or ``None``."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return None if require_tz else raw.replace(tzinfo=UTC)
        return raw.astimezone(UTC)
    text = str(raw).strip()
    if not text:
        return None
    normalized = f'{text[:-1]}+00:00' if text.endswith(('Z', 'z')) else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None if require_tz else parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def parse_chat_timestamp(raw: Any) -> datetime | None:
    """Parse ISO-8601 or legacy ``Session.datetime`` timestamps into aware UTC."""
    parsed = parse_utc(raw)
    if parsed is not None:
        return parsed
    if raw is None or isinstance(raw, datetime):
        return None
    text = str(raw).strip()
    if not text:
        return None
    for fmt in ('%a %b %d %Y %H:%M:%S', '%Y-%m-%d %H:%M:%S'):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def format_utc_iso(raw: Any) -> str:
    """Format any supported timestamp as canonical microsecond UTC ISO-8601 (``...ffffffZ``)."""
    parsed = parse_chat_timestamp(raw)
    if parsed is None:
        return ''
    return parsed.isoformat(timespec='microseconds').replace('+00:00', 'Z')


def timestamp_sort_key(raw: Any) -> datetime:
    """Comparable UTC instant for sorting chat lists (missing/invalid sorts oldest)."""
    return parse_chat_timestamp(raw) or _MIN_UTC


def active_snoozed_until(raw: Any, *, now: datetime | None = None) -> str | None:
    """Return canonical UTC ISO timestamp if still in the future, else ``None``.

    Expired snoozes evaluate to ``None`` so threads resurface automatically
    without a cron job.
    """
    parsed = parse_utc(raw)
    if parsed is None:
        return None
    ref = now if now is not None else utc_now()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=UTC)
    else:
        ref = ref.astimezone(UTC)
    if parsed <= ref:
        return None
    return format_utc(parsed)


def is_snoozed(raw: Any, *, now: datetime | None = None) -> bool:
    return active_snoozed_until(raw, now=now) is not None


def _local_reference(now: datetime | None) -> datetime:
    from cognitrix.common.clock import _zone

    ref_utc = now if now is not None else utc_now()
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=UTC)
    else:
        ref_utc = ref_utc.astimezone(UTC)
    zone, _ = _zone()
    if zone is not None:
        return ref_utc.astimezone(zone)
    return ref_utc if now is not None else ref_utc.astimezone()


def resolve_snooze_until(
    *,
    preset: str | None = None,
    until: str | None = None,
    duration_minutes: int | None = None,
    now: datetime | None = None,
) -> str:
    """Resolve a snooze request (preset, duration_minutes, or explicit ISO UTC
    timestamp) to a canonical future UTC ISO-8601 string. Raises ``ValueError``
    for invalid or non-future inputs."""
    provided = sum(1 for item in (preset, until, duration_minutes) if item is not None)
    if provided != 1:
        raise ValueError('Provide exactly one of preset, until, or duration_minutes')

    ref_utc = now if now is not None else utc_now()
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=UTC)
    else:
        ref_utc = ref_utc.astimezone(UTC)

    if preset is not None:
        key = str(preset).strip().lower()
        if key not in SNOOZE_PRESETS:
            raise ValueError(f'Unknown snooze preset: {preset!r}')
        if key == '1h':
            target = ref_utc + timedelta(hours=1)
        elif key == '3h':
            target = ref_utc + timedelta(hours=3)
        elif key == 'tomorrow':
            local_ref = _local_reference(now)
            tomorrow_9am = (local_ref + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
            target = tomorrow_9am.astimezone(UTC)
        else:  # next_week -> next Monday at 09:00 local time
            local_ref = _local_reference(now)
            days_ahead = 7 - local_ref.weekday()
            next_mon_9am = (local_ref + timedelta(days=days_ahead)).replace(hour=9, minute=0, second=0, microsecond=0)
            target = next_mon_9am.astimezone(UTC)
        return format_utc(target)

    if duration_minutes is not None:
        if isinstance(duration_minutes, bool) or not isinstance(duration_minutes, int):
            raise ValueError('duration_minutes must be a positive integer')
        if duration_minutes < 1 or duration_minutes > MAX_SNOOZE_MINUTES:
            raise ValueError(f'duration_minutes must be between 1 and {MAX_SNOOZE_MINUTES}')
        return format_utc(ref_utc + timedelta(minutes=duration_minutes))

    parsed = parse_utc(until, require_tz=True)
    if parsed is None:
        raise ValueError('snoozed_until must be a valid ISO-8601 timestamp with timezone (e.g. 2026-12-16T18:00:00Z)')
    if parsed <= ref_utc:
        raise ValueError('snoozed_until must be in the future')
    if parsed > ref_utc + timedelta(days=MAX_SNOOZE_DAYS):
        raise ValueError(f'snoozed_until cannot be more than {MAX_SNOOZE_DAYS} days in the future')
    return format_utc(parsed)


def thread_group_of(
    *,
    pinned: bool = False,
    archived: bool = False,
    snoozed_until: str | None = None,
    settled: bool = False,
    now: datetime | None = None,
) -> ThreadGroup:
    """Effective sidebar group for a thread."""
    if archived:
        return 'archived'
    if settled:
        return 'settled'
    if active_snoozed_until(snoozed_until, now=now) is not None:
        return 'snoozed'
    if pinned:
        return 'pinned'
    return 'active'


def group_summary_fields(source: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """Consistent thread-group projection for Session and ChatIndex rows."""
    pinned = bool(getattr(source, 'pinned', False))
    archived = bool(getattr(source, 'archived', False))
    settled = bool(getattr(source, 'settled', False))
    raw_settled_at = getattr(source, 'settled_at', None)
    parsed_settled_at = parse_utc(raw_settled_at) if settled else None
    settled_at = format_utc(parsed_settled_at) if parsed_settled_at is not None else None
    raw_snoozed = None if settled else getattr(source, 'snoozed_until', None)
    snoozed = active_snoozed_until(raw_snoozed, now=now)
    group = thread_group_of(
        pinned=pinned,
        archived=archived,
        snoozed_until=snoozed,
        settled=settled,
        now=now,
    )
    return {
        'pinned': pinned,
        'archived': archived,
        'snoozed_until': snoozed,
        'settled': settled,
        'settled_at': settled_at,
        'thread_group': group,
    }


def set_pinned(session: Any, pinned: bool) -> None:
    session.pinned = bool(pinned)


def snooze_session(
    session: Any,
    *,
    preset: str | None = None,
    until: str | None = None,
    duration_minutes: int | None = None,
    now: datetime | None = None,
) -> str:
    target = resolve_snooze_until(preset=preset, until=until, duration_minutes=duration_minutes, now=now)
    session.snoozed_until = target
    session.settled = False
    session.settled_at = None
    return target


def unsnooze_session(session: Any) -> None:
    session.snoozed_until = None


def settle_session(session: Any, *, now: datetime | None = None) -> str:
    existing = parse_utc(getattr(session, 'settled_at', None)) if getattr(session, 'settled', False) else None
    stamp = format_utc(existing) if existing is not None else format_utc(now if now is not None else utc_now())
    session.settled = True
    session.settled_at = stamp
    session.snoozed_until = None
    return stamp


def reopen_session(session: Any) -> None:
    session.settled = False
    session.settled_at = None


async def reopen_for_new_message(session: Any) -> bool:
    """Reopen a settled chat when the person sends it a new message.

    Called at the start of the turn. Writes ``settled`` and ``settled_at``
    together (one ``THREAD_STATE`` change for device sync) and updates this
    copy too, so the turn's own save at the end keeps it open. A failed
    write doesn't stop the turn: that save reopens it then.
    """
    if not getattr(session, 'settled', False):
        return False
    reopen_session(session)
    if getattr(session, 'id', None):
        try:
            await type(session).update_one({'id': str(session.id)}, {'settled': False, 'settled_at': None})
        except Exception:
            logger.warning('Could not reopen chat %s at the start of its turn', session.id, exc_info=True)
    return True


def apply_thread_group_changes(session: Any, changes: dict[str, Any], *, now: datetime | None = None) -> None:
    """Apply validated partial updates from PATCH /sessions/{id} or team chat PATCH."""
    has_snooze = 'snoozed_until' in changes
    raw_snooze = changes.get('snoozed_until')
    wants_snooze = has_snooze and raw_snooze is not None and str(raw_snooze).strip() != ''
    wants_settle = changes.get('settled') is True
    if wants_snooze and wants_settle:
        raise ValueError('A thread cannot be both settled and snoozed at the same time')

    if changes.get('pinned') is not None:
        set_pinned(session, bool(changes['pinned']))
    if changes.get('archived') is not None:
        session.archived = bool(changes['archived'])
    if has_snooze:
        if wants_snooze:
            snooze_session(session, until=str(raw_snooze), now=now)
        else:
            unsnooze_session(session)
    if changes.get('settled') is not None:
        if bool(changes['settled']):
            settle_session(session, now=now)
        else:
            reopen_session(session)
