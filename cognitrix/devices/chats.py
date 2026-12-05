"""Chats that arrive from another device become this person's chats here.

A chat is listed and opened through its ownership record (``SessionOwnership``,
one per chat, made when a chat is created on a device). That record is about
who may open the chat on this install, so it never syncs: when another
device's chat lands here, this device makes its own record for the group
owner, and tells open chat lists to re-read.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable

logger = logging.getLogger('cognitrix.devices')


async def claim_synced_chats(owner: str, session_ids: Iterable[str]) -> int:
    """Give the group owner the ownership record of each synced chat that has
    none yet. Returns how many were made."""
    from cognitrix.session_ownership import OwnershipConflict, SessionOwnership, claim_new
    from cognitrix.sessions import index
    from cognitrix.sessions.base import Session

    made = 0
    for session_id in sorted(set(session_ids)):
        session = await Session.get(str(session_id))
        if session is None:
            continue  # deleted on the other device
        if str(getattr(session, 'user_id', '') or '') != str(owner) or getattr(session, 'incognito', False):
            continue
        agent_id = str(getattr(session, 'agent_id', '') or '')
        if not agent_id:
            continue  # its agent arrives with a later change; claimed then
        if await SessionOwnership.find_one({'session_id': str(session_id)}) is not None:
            continue
        try:
            await claim_new(str(session_id), str(owner), agent_id)
            made += 1
        except OwnershipConflict:
            pass
        await index.refresh(str(session_id))
    index._bump(str(owner))  # noqa: SLF001 - the chat list re-reads
    return made
