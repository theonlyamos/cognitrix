"""Provider keys shared between a person's devices.

The keys of Settings › Models and keys live in ``provider_keys.json``
(providers/saved_keys.py), not in the database, so they travel through one
row per provider (``SharedProviderKey``), sealed for the group like a saved
sign-in (devices/sealed.py). ``reconcile`` keeps the file and the rows in
step, both ways:

- a key this device changed since it last agreed with the others (added,
  replaced, removed, here or with ``cognitrix keys`` while the app was
  closed) goes to the rows;
- otherwise the rows win: a key another device saved or replaced is used
  here, and one removed there is removed here.

A provider marked "This device only" does neither: its key here stays here,
and the others' doesn't replace it.

Only where the keys are the person's own: an install with one person, or
one where the group's person is an admin. On a team server the keys belong
to whoever runs it, so nothing is shared either way.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

logger = logging.getLogger('cognitrix.devices')

TABLE = 'shared_provider_keys'
_NAME = re.compile(r'^[a-z0-9][a-z0-9_.-]{0,63}$')
_lock = asyncio.Lock()


def _sync():
    from cognitrix.devices import service as service_module

    svc = service_module._service  # noqa: SLF001 - never start one from here
    if svc is None or svc.engine is None:
        return None
    return svc


async def may_share(owner: str) -> bool:
    from cognitrix.agents.access import is_admin
    from cognitrix.models.user import User

    try:
        users = await User.all() or []
    except Exception:  # noqa: BLE001
        return False
    if len(users) <= 1:
        return True
    user = next((u for u in users if str(u.id) == str(owner)), None)
    return user is not None and await is_admin(user)


async def sharing() -> bool:
    """Keys here go to the person's other devices."""
    svc = _sync()
    return svc is not None and await may_share(str(svc.engine.owner))


def _mark(key: str) -> str:
    from cognitrix.devices import sealed

    return sealed.digest(key)


async def reconcile() -> bool:
    """Bring the key file and the shared rows in step. True when a key here
    changed."""
    svc = _sync()
    if svc is None:
        return False
    owner = str(svc.engine.owner)
    async with _lock:
        if not await may_share(owner):
            return False
        return await _reconcile(owner, await _rows(owner))


async def _rows(owner: str) -> dict[str, Any]:
    from cognitrix.models.shared_provider_key import SharedProviderKey

    rows: dict[str, Any] = {}
    for row in await SharedProviderKey.find({'owner_id': owner}) or []:
        name = str(row.provider or '').strip().lower()
        if _NAME.match(name):
            rows.setdefault(name, row)
    return rows


async def _reconcile(owner: str, rows: dict[str, Any]) -> bool:
    from cognitrix.common.secret_box import seal, unseal_or_empty
    from cognitrix.models.shared_provider_key import SharedProviderKey
    from cognitrix.providers import saved_keys

    local_keys = saved_keys.saved_providers()
    marks = saved_keys.shared_marks()
    mine_only = saved_keys.device_only_providers()
    changed_here = False
    names = {n for n in {*local_keys, *rows, *marks} if _NAME.match(n)}
    for name in sorted(names):
        if name in mine_only:
            continue
        local = local_keys.get(name, '')
        row = rows.get(name)
        remote = unseal_or_empty(row.secret or '') if row is not None else ''
        mark = marks.get(name)
        if (_mark(local) if local else None) != mark:
            # Changed here since this device last agreed with the others.
            if local:
                if remote != local:
                    if row is None:
                        await SharedProviderKey(owner_id=owner, provider=name, secret=seal(local)).save()
                    else:
                        await SharedProviderKey.update_one({'id': row.id}, {'secret': seal(local)})
                saved_keys.set_shared_mark(name, _mark(local))
            else:
                if row is not None:
                    await SharedProviderKey.delete_many({'id': row.id})
                saved_keys.set_shared_mark(name, None)
            continue
        # Unchanged here: follow the others.
        if row is None or not remote:
            if local:
                saved_keys.set_saved_key(name, '')
                changed_here = True
            saved_keys.set_shared_mark(name, None)
        elif remote != local:
            try:
                saved_keys.set_saved_key(name, remote)
            except ValueError:
                logger.warning('A shared %s key looks wrong; keeping this device\'s', name)
                continue
            saved_keys.set_shared_mark(name, _mark(remote))
            changed_here = True
    return changed_here


async def _after_sync(tables: set[str], entries: list) -> None:
    if 'credentials' in tables:
        from cognitrix.credentials import forget_cached

        svc = _sync()
        forget_cached(str(svc.engine.owner) if svc is not None else '')
    if TABLE not in tables:
        return
    try:
        if await reconcile():
            from cognitrix.api.routes.providers import _forget_cached_llms

            _forget_cached_llms()
    except Exception:  # noqa: BLE001
        logger.exception('Could not use provider keys from another device')


_installed = False


def install() -> None:
    """Follow changes to the shared rows that arrive from other devices."""
    global _installed
    if _installed:
        return
    from cognitrix.devices import hooks

    hooks.listen(_after_sync)
    _installed = True


async def changed_here() -> None:
    """A key was saved, replaced or removed here (Settings, the CLI)."""
    try:
        await reconcile()
    except Exception:  # noqa: BLE001
        logger.exception('Could not share a provider key with your other devices')
