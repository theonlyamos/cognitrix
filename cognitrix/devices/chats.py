"""Chats that arrive from another device become this person's chats here.

A chat is listed and opened through its ownership record (``SessionOwnership``,
one per chat, made when a chat is created on a device). That record is about
who may open the chat on this install, so it never syncs: when another
device's chat lands here, this device makes its own record for the group
owner, keeps it pointing at the chat's agent (two devices' starter agents can
become one after the chat arrived), and when the chat is deleted elsewhere,
runs this install's own clean-up for it. Open chat lists re-read after.

Only the owner's personal chats are claimed: incognito chats and a public
link's visitor chats never sync, and are skipped here too should one arrive.

The work is repeatable: it runs after each batch of changes (before the
sender is told they arrived) and once at every start, so a record a crash
left unmade is made then.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable

logger = logging.getLogger('cognitrix.devices')


def _personal(session, owner: str) -> bool:
    return (str(getattr(session, 'user_id', '') or '') == str(owner)
            and not getattr(session, 'incognito', False)
            and not getattr(session, 'public_link_id', None)
            and not getattr(session, 'visitor_key', None)
            and bool(str(getattr(session, 'agent_id', '') or '')))


async def reconcile_chats(owner: str, session_ids: Iterable[str] | None = None, engine=None) -> int:
    """Bring this install's ownership records in line with the synced chats:
    ``session_ids`` (or, with None, every chat of the owner's and every record
    of theirs). Returns how many records changed."""
    from cognitrix.session_ownership import SessionOwnership
    from cognitrix.sessions import index
    from cognitrix.sessions.base import Session

    if session_ids is None:
        ids = {str(s['id']) for s in await Session.find_columns({'user_id': str(owner)})}
        ids |= {b.session_id for b in await SessionOwnership.find({'user_id': str(owner)})}
    else:
        ids = {str(i) for i in session_ids}
    changed = 0
    for session_id in sorted(ids):
        try:
            changed += await _reconcile_one(owner, session_id, engine)
        except Exception:  # noqa: BLE001 - one chat never blocks the rest
            logger.exception('Could not settle the synced chat %s here', session_id)
        await index.refresh(session_id, monotonic_changed=True)
    index._bump(str(owner))  # noqa: SLF001 - the chat list re-reads
    return changed


async def _reconcile_one(owner: str, session_id: str, engine) -> int:
    from cognitrix.session_ownership import (
        OwnershipConflict,
        OwnershipState,
        SessionOwnership,
        _cas,
        claim_new,
    )
    from cognitrix.sessions.base import Session

    session = await Session.get(session_id)
    binding = await SessionOwnership.find_one({'session_id': session_id})
    if binding is not None and binding.user_id != str(owner):
        return 0  # another person's chat on this install: not the group's
    if session is None:
        if binding is None or binding.state != OwnershipState.ACTIVE:
            return 0
        if await _synced_delete(engine, session_id):
            await _clean_up_deleted(binding)
            return 1
        return 0
    if not _personal(session, owner):
        return 0
    agent_id = str(session.agent_id)
    if binding is None:
        try:
            await claim_new(session_id, str(owner), agent_id)
            return 1
        except OwnershipConflict:
            return 0
    if binding.agent_id != agent_id and binding.state == OwnershipState.ACTIVE:
        # The chat's agent became another device's copy of the same starter.
        try:
            await _cas(binding, {'agent_id': agent_id})
            return 1
        except OwnershipConflict:
            return 0
    return 0


async def _synced_delete(engine, session_id: str) -> bool:
    """The chat is gone because a device of the group deleted it (this one
    or another), as sync recorded it."""
    import asyncio

    if engine is None:
        return False
    return await asyncio.to_thread(engine.was_deleted, 'sessions', session_id)


async def _clean_up_deleted(binding) -> None:
    """What deleting a chat here does after the row itself: its files,
    side questions and shares, then the record."""
    from cognitrix.api.routes.sessions import cleanup_owned_session_resources
    from cognitrix.session_ownership import begin_delete, finish_delete

    token = await begin_delete(binding.session_id, binding.user_id, binding.agent_id)
    await cleanup_owned_session_resources(session_id=token.session_id, user_id=token.user_id,
                                          agent_id=token.agent_id, generation=token.generation)
    try:
        from cognitrix.sessions import messages as session_messages

        await session_messages.delete_for_session(binding.session_id)
    except Exception:  # noqa: BLE001
        logger.debug('Could not delete session messages for %s', binding.session_id, exc_info=True)
    try:
        from cognitrix.sessions.side_questions import SideQuestion

        await SideQuestion.delete_many({'session_id': binding.session_id})
    except Exception:  # noqa: BLE001
        logger.debug('Could not delete side questions for %s', binding.session_id, exc_info=True)
    try:
        from cognitrix.api.routes.sessions import _clear_card_states_for_session

        await _clear_card_states_for_session(binding.session_id)
    except Exception:  # noqa: BLE001
        logger.debug('Could not delete card states for %s', binding.session_id, exc_info=True)
    await finish_delete(token)
    try:
        from cognitrix.sessions import index as chat_index

        await chat_index.forget(binding.session_id)
    except Exception:  # noqa: BLE001
        logger.debug('Could not drop chat index for %s', binding.session_id, exc_info=True)
    try:
        from cognitrix.sessions.sharing import drop_shares

        await drop_shares(binding.session_id)
    except Exception:  # noqa: BLE001
        logger.debug('Could not drop shares of chat %s', binding.session_id, exc_info=True)


# Kept for callers of the first version.
async def claim_synced_chats(owner: str, session_ids: Iterable[str]) -> int:
    return await reconcile_chats(owner, session_ids)
