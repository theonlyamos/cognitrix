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

Only the model providers of that screen (``SHAREABLE``): the same file holds
Connected Apps' OAuth clients and other services' keys, which never go.

A key this install can't open (restored without its secrets key) is never
taken for a removal: it takes the group's key when there is one, and
otherwise neither side changes. After a fresh join (Start fresh) the keys
already here wait for the group's (``hold_for_fresh_join``): they don't go
out unless the person saves them again.

The running app notices ``cognitrix keys`` writing the file (``check_file``,
from the sync loop), so a key changed there goes out too.

Only where the keys are the person's own: the group's person still has an
enabled account here, and is the only person or an admin. On a team server the keys belong
to whoever runs it, so nothing is shared either way.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger('cognitrix.devices')

TABLE = 'shared_provider_keys'
# The providers of Settings › Models and keys that take a key (the same list
# as api/routes/providers.py KEY_PROVIDERS, less keyless Ollama). Not 'vertex':
# its credential is a service-account key file, a long-lived private key that
# stays on the device it was added on.
SHAREABLE = frozenset({'openrouter', 'openai', 'anthropic', 'google', 'bedrock', 'groq', 'cerebras'})
_lock = asyncio.Lock()
_file_seen: int | None = None


def _sync():
    from cognitrix.devices import service as service_module

    svc = service_module._service  # noqa: SLF001 - never start one from here
    if svc is None or svc.engine is None:
        return None
    return svc


def _keyring():
    from cognitrix.devices import sealed

    svc = _sync()
    return svc.keyring if svc is not None else sealed.default()


async def may_share(owner: str) -> bool:
    from cognitrix.agents.access import is_admin
    from cognitrix.models.user import User

    try:
        users = await User.all() or []
    except Exception:  # noqa: BLE001
        return False
    # The group's person, still here and enabled (a removed account's group
    # must not get the next person's keys).
    user = next((u for u in users if str(u.id) == str(owner)), None)
    if user is None or getattr(user, 'disabled', False):
        return False
    if len(users) <= 1:
        return True
    return await is_admin(user)


async def sharing() -> bool:
    """Keys here go to the person's other devices."""
    svc = _sync()
    return svc is not None and await may_share(str(svc.engine.owner))


def _mark(key: str) -> str:
    return _keyring().digest(key)


def _file_stamp() -> int:
    from cognitrix.providers import saved_keys

    try:
        return saved_keys.keys_file().stat().st_mtime_ns
    except OSError:
        return -1


async def reconcile() -> bool:
    """Bring the key file and the shared rows in step. True when a key here
    changed."""
    global _file_seen
    svc = _sync()
    if svc is None:
        return False
    owner = str(svc.engine.owner)
    async with _lock:
        if not await may_share(owner):
            return False
        try:
            return await _reconcile(owner, await _rows(owner))
        finally:
            _file_seen = _file_stamp()


async def check_file() -> None:
    """Reconcile when the key file changed since it was last read here (the
    CLI saved or removed a key while the app was running)."""
    stamp = _file_stamp()
    if stamp == _file_seen:
        return
    if await reconcile():
        from cognitrix.api.routes.providers import _forget_cached_llms

        _forget_cached_llms()


async def _rows(owner: str) -> dict[str, Any]:
    from cognitrix.models.shared_provider_key import SharedProviderKey

    rows: dict[str, Any] = {}
    for row in await SharedProviderKey.find({'owner_id': owner}) or []:
        name = str(row.provider or '').strip().lower()
        if name in SHAREABLE:
            rows.setdefault(name, row)
    return rows


class _Unreadable(Exception):
    pass


def _open_row(row: Any) -> str:
    """The key a shared row holds ('' for none). Raises _Unreadable when this
    install can't open it: that is not a removal."""
    from cognitrix.common.secret_box import SecretBoxError, unseal

    if row is None or not row.secret:
        return ''
    try:
        return unseal(row.secret)
    except SecretBoxError as exc:
        raise _Unreadable() from exc


async def _reconcile(owner: str, rows: dict[str, Any]) -> bool:
    from cognitrix.common.secret_box import seal
    from cognitrix.models.shared_provider_key import SharedProviderKey
    from cognitrix.providers import saved_keys

    local_keys = saved_keys.saved_providers()
    unreadable = saved_keys.unreadable_providers()
    marks = saved_keys.shared_marks()
    held = saved_keys.held_marks()
    mine_only = saved_keys.device_only_providers()
    changed_here = False
    names = {n for n in {*local_keys, *rows, *marks, *held, *unreadable} if n in SHAREABLE}
    for name in sorted(names):
        if name in mine_only:
            continue
        local = local_keys.get(name, '')
        row = rows.get(name)
        try:
            remote = _open_row(row)
        except _Unreadable:
            logger.warning("This device can't open the shared %s key; leaving it be", name)
            continue
        if name in unreadable:
            # This device can't open its own key: the group's replaces it
            # when there is one; nothing is removed anywhere for it.
            if remote:
                saved_keys.set_saved_key(name, remote)
                saved_keys.set_shared_mark(name, _mark(remote))
                changed_here = True
            continue
        if name in held:
            if local and _mark(local) != held[name]:
                # Saved again since the fresh join: the person's own edit.
                saved_keys.set_held(name, None)
            else:
                # Waiting for the group's: it replaces this one when it comes,
                # and this one never goes out.
                if remote:
                    if remote != local:
                        saved_keys.set_saved_key(name, remote)
                        changed_here = True
                    saved_keys.set_shared_mark(name, _mark(remote))
                    saved_keys.set_held(name, None)
                elif not local:
                    saved_keys.set_held(name, None)
                continue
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


def hold_for_fresh_join() -> None:
    """Start fresh: the keys here (all but the ones kept on this device) wait
    for the group's rather than going out. One the person saves again goes."""
    from cognitrix.providers import saved_keys

    mine_only = saved_keys.device_only_providers()
    holds = {name: _mark(key) for name, key in saved_keys.saved_providers().items()
             if name in SHAREABLE and name not in mine_only}
    saved_keys.reset_group_marks(held=holds)


def forget_group() -> None:
    """The device left its group: nothing here agrees with any group now."""
    from cognitrix.providers import saved_keys

    saved_keys.reset_group_marks()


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
