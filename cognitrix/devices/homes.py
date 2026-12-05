"""Which device of the group runs a task, and the jobs that run on the clock.

Every device of a person's group has their tasks (they sync), but a task runs
on one: its home device, the one it was made on (``Task.home_device``). When
the home device has been offline for ``TAKE_OVER_S`` and a run is due as long,
another device takes that run, so a run happens once and isn't lost to a
device that is off. Two devices that can't reach each other may then both
run it; that is the price of never losing it.

Background jobs that work on the person's synced things (the morning brief,
chat review, dream mode, nightly health checks) run on one device too: the
first device of the group, by when it joined, that is this one or was seen in
the last ``TAKE_OVER_S``.

On an install without a group everything runs here, as before.
"""
from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

TAKE_OVER_S = 600


def _sync():
    from cognitrix.devices import service as service_module

    svc = service_module._service  # noqa: SLF001 - never start one from here
    if svc is None or svc.engine is None:
        return None
    return svc


def _members(svc) -> list[dict[str, Any]]:
    rows = [d for d in svc.engine.devices() if not d.get('removed_at')]
    return sorted(rows, key=lambda d: (str(d.get('added_at') or ''), d['id']))


def _seen_recently(svc, device_id: str, now: float) -> bool:
    if device_id in svc.channels:
        return True
    info = (svc._settings().get('peers') or {}).get(device_id) or {}  # noqa: SLF001
    seen = max(int(info.get('seen_at') or 0), int(info.get('synced_at') or 0))
    return now - seen < TAKE_OVER_S


def _jobs_device(svc, now: float) -> str:
    me = svc.home.identity().id
    for row in _members(svc):
        if row['id'] == me or _seen_recently(svc, row['id'], now):
            return row['id']
    return me


def jobs_here(now: float | None = None) -> bool:
    """Run the person's background jobs on this device."""
    svc = _sync()
    if svc is None:
        return True
    return _jobs_device(svc, time.time() if now is None else now) == svc.home.identity().id


def jobs_here_for(owner: Any, now: float | None = None) -> bool:
    """Run ``owner``'s background jobs on this device. Only the group
    owner's things sync, so everyone else on this install has theirs run
    here as before."""
    svc = _sync()
    if svc is None or str(owner or '') != str(svc.engine.owner):
        return True
    return jobs_here(now)


def _overdue_s(due: Any, now: float) -> float:
    if not due:
        return 0.0
    try:
        when = datetime.fromisoformat(str(due))
    except ValueError:
        return 0.0
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return now - when.timestamp()


def runs_here(task: Any, due: Any = None, now: float | None = None, authority_kind: str | None = None) -> bool:
    """Run this occurrence of ``task`` (due at ``due``) on this device: it's
    the task's home, or its home has been away long enough to take it over.

    A run set up with an API key (``authority_kind`` 'api_key') runs only on
    its home: the key stays on the install it was made on."""
    svc = _sync()
    if svc is None:
        return True
    now = time.time() if now is None else now
    me = svc.home.identity().id
    home = str(getattr(task, 'home_device', '') or '')
    if not home or home == me:
        return True
    members = {d['id'] for d in _members(svc)}
    if home not in members:
        # Its home left the group: the device that runs the jobs adopts it.
        return _jobs_device(svc, now) == me
    if authority_kind == 'api_key' or _seen_recently(svc, home, now):
        return False
    # Away: one device takes the run over once it's been due as long.
    return _overdue_s(due, now) >= TAKE_OVER_S and _jobs_device_without(svc, home, now) == me


def trigger_due(trigger: Any) -> Any:
    """Since when a polling trigger's next look has been waiting: its last
    look, or when it was made if it never had one (a home that went away
    before its first look is taken over too)."""
    return getattr(trigger, 'checked_at', None) or getattr(trigger, 'created_at', None)


def _jobs_device_without(svc, away: str, now: float) -> str:
    me = svc.home.identity().id
    for row in _members(svc):
        if row['id'] == away:
            continue
        if row['id'] == me or _seen_recently(svc, row['id'], now):
            return row['id']
    return me


def name(device_id: str | None) -> str:
    svc = _sync()
    if svc is None or not device_id:
        return ''
    for row in svc.engine.devices():
        if row['id'] == device_id:
            return str(row.get('name') or '')
    return ''


def grouped() -> bool:
    """This install is in a device group (things may arrive by sync)."""
    return _sync() is not None


def is_member(device_id: str) -> bool:
    svc = _sync()
    return svc is not None and any(d['id'] == device_id for d in _members(svc))
