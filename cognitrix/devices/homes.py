"""Which device of the group runs a task, and the jobs that run on the clock.

Every device of a person's group has their tasks (they sync), but a task runs
on one: its home device, the one it was made on (``Task.home_device``). When
the home device has been offline for ``TAKE_OVER_S`` and a run is due as long,
another device takes that run, so a run happens once and isn't lost to a
device that is off. Two devices that can't reach each other may then both
run it; that is the price of never losing it.

Background jobs that work on the person's synced things (the morning brief,
chat review, dream mode) run on one device too: the
first device of the group, by when it joined, that is this one or was seen in
the last ``TAKE_OVER_S``.

On an install without a group everything runs here, as before.
"""
from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

TAKE_OVER_S = 600


def _service():
    from cognitrix.devices import service as service_module

    return service_module._service  # noqa: SLF001 - never start one from here


def _sync():
    svc = _service()
    if svc is None or svc.engine is None or svc.group_removed:
        return None
    return svc


def ready(*, owner: str | None = None) -> bool:
    """A group's startup wait applies only to the account whose data is being synchronized."""
    svc = _service()
    if svc is None or svc.scheduling_ready():
        return True
    if owner is None:
        return False
    group_owner = svc.engine.owner if svc.engine is not None else svc.home.group().get('owner')
    return group_owner is not None and owner != group_owner


def owns_group(owner: str | None) -> bool:
    svc = _sync()
    return bool(owner and svc is not None and str(owner) == svc.engine.owner)


def is_source_device(device_id: str | None) -> bool:
    if not device_id:
        return True
    from cognitrix.devices import identity

    svc = _service()
    home = svc.home if svc is not None else identity.home()
    return str(device_id) == home.identity().id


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


def jobs_here(now: float | None = None, *, owner: str | None = None) -> bool:
    """Run the person's background jobs on this device."""
    svc = _sync()
    if owner is not None and svc is not None and str(owner) != svc.engine.owner:
        return True
    if not ready(owner=owner):
        return False
    if svc is None:
        return True
    return _jobs_device(svc, time.time() if now is None else now) == svc.home.identity().id


def effective_home(task: Any) -> str | None:
    """Where the task is assigned; a departed home is replaced by the jobs device."""
    from cognitrix.devices.tables import UNKNOWN_DEVICE

    home = getattr(task, 'home_device', None)
    if home == UNKNOWN_DEVICE:
        return UNKNOWN_DEVICE
    svc = _sync()
    if svc is None:
        return None
    me = svc.home.identity().id
    if not owns_group(getattr(task, 'owner_id', None)) or not home:
        return me
    if is_member(home):
        return home
    return _jobs_device(svc, time.time())


def is_home(task: Any) -> bool:
    from cognitrix.devices.tables import UNKNOWN_DEVICE

    home = getattr(task, 'home_device', None)
    if home == UNKNOWN_DEVICE:
        return False
    svc = _sync()
    if svc is not None:
        return is_source_device(effective_home(task))
    # Task-management tools can run in a Celery worker without the web
    # process's sync engine. A worker cannot elect a replacement for an
    # orphan; that deletion goes through the web process.
    if not home:
        return True
    from cognitrix.devices import identity

    local_service = _service()
    storage = local_service.home if local_service is not None else identity.home()
    group = storage.group()
    if not group or group.get('removed') or str(group.get('owner')) != str(getattr(task, 'owner_id', None)):
        return True
    return not group.get('leaving') and home == storage.identity().id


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


def runs_here(task: Any, due: Any = None, now: float | None = None,
              authority_kind: str | None = None, *, authority_id: str | None = None,
              requested_by: str | None = None) -> bool:
    """Run this occurrence of ``task`` (due at ``due``) on this device: it's
    the task's home, or its home has been away long enough to take it over."""
    from cognitrix.devices.tables import UNKNOWN_DEVICE, is_foreign_principal

    home = str(getattr(task, 'home_device', '') or '')
    if home == UNKNOWN_DEVICE or is_foreign_principal(authority_id) or is_foreign_principal(requested_by):
        return False
    svc = _sync()
    owner = getattr(task, 'owner_id', svc.engine.owner if svc is not None else None)
    if svc is not None and owner != svc.engine.owner:
        return True
    if not ready(owner=owner or ''):
        return False
    # A key (or another local account's grant) can only be revalidated on
    # its issuing device. Every other copy carries a foreign reference.
    if ((authority_kind == 'api_key' and authority_id)
            or (authority_kind == 'jwt' and requested_by and requested_by != owner)):
        return True
    if svc is None:
        return True
    now = time.time() if now is None else now
    me = svc.home.identity().id
    if not home or home == me:
        return True
    if authority_kind == 'api_key':
        return False
    members = {d['id'] for d in _members(svc)}
    if home not in members:
        # Its home left the group: the device that runs the jobs adopts it.
        return _jobs_device(svc, now) == me
    if _seen_recently(svc, home, now):
        return False
    # Away: one device takes the run over once it's been due as long.
    return _overdue_s(due, now) >= TAKE_OVER_S and _jobs_device_without(svc, home, now) == me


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


def _local_authority_override(
    owner: Any,
    authority_kind: str | None,
    authority_id: str | None,
    requested_by: str | None,
) -> bool:
    """True when this task's schedule/wake authority is bound to this device
    (a local API key or another local user's JWT grant per ``runs_here``)."""
    from cognitrix.devices.tables import is_foreign_principal

    if is_foreign_principal(authority_id) or is_foreign_principal(requested_by):
        return False
    return bool(
        (authority_kind == 'api_key' and authority_id)
        or (authority_kind == 'jwt' and requested_by and requested_by != owner)
    )


def home_online(task: Any, now: float | None = None) -> bool:
    """True when ``task`` is owned by another online (or recently seen) member device."""
    svc = _sync()
    if svc is None or not owns_group(getattr(task, 'owner_id', None)):
        return False
    home = str(getattr(task, 'home_device', '') or '')
    me = svc.home.identity().id
    if not home or home == me or not is_member(home):
        return False
    return _seen_recently(svc, home, time.time() if now is None else now)


def delegates_to_remote_home(task: Any, now: float | None = None) -> bool:
    """True when ``task`` delegates scheduled execution to another online home device
    (excluding unscheduled tasks and local API-key or non-owner JWT schedules)."""
    if not home_online(task, now=now):
        return False
    owner = getattr(task, 'owner_id', None)
    sched_on = bool(getattr(task, 'schedule_enabled', False))
    wake_on = bool(getattr(task, 'wake_pending', False))
    if not sched_on and not wake_on:
        return False
    if sched_on and _local_authority_override(
        owner,
        getattr(task, 'schedule_authority_kind', None),
        getattr(task, 'schedule_authority_id', None),
        getattr(task, 'schedule_requested_by', None),
    ):
        return False
    if wake_on and not sched_on and _local_authority_override(
        owner,
        getattr(task, 'wake_authority_kind', None),
        getattr(task, 'wake_authority_id', None),
        getattr(task, 'wake_requested_by', None),
    ):
        return False
    return True


def current_device_id(owner: str | None = None) -> str | None:
    """This device's id when participating in a group for ``owner``, else None."""
    svc = _sync()
    if svc is not None:
        if owner is not None and not owns_group(owner):
            return None
        return str(svc.home.identity().id)
    try:
        from cognitrix.devices import identity

        local_service = _service()
        storage = local_service.home if local_service is not None else identity.home()
        group = storage.group()
        if not group or group.get('removed') or group.get('leaving'):
            return None
        if owner is not None and str(group.get('owner')) != str(owner):
            return None
        return str(storage.identity().id)
    except Exception:
        return None
