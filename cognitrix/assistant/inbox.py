"""The person's Inbox: everything waiting on them, and what can be done with it.

Used by the Inbox page (``GET /inbox``, api/routes/system.py), the offer and
alert routes, and the agent tools Check Inbox and Manage Inbox
(tools/inbox.py), so the page and the agents always see and change the same
things.

What waits in the Inbox, by ``kind``:

- ``approval``: a tool call a chat or task run is waiting on (only the person answers these);
- ``question``: an Ask User question an open chat is waiting on (only the person answers these);
- ``notification``: an alert from an agent (Notify Me), dismissed by marking it read;
- ``offer``: an offer of help from a standing assistant, accepted (starts a chat in which
  that agent does it) or dismissed (the assistant learns from it);
- ``skill_draft``: a skill learned from work, approved (saved as the person's skill) or rejected.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger('cognitrix.log')

KINDS = ('approval', 'question', 'notification', 'offer', 'skill_draft')
SEEN_LABEL_MAX = 120

# The last Inbox built for each person: item id -> (kind, title). The safety
# check reads it (it can't query the database) to tell alerts from offers and
# to name the items on an approval card. Replaced on every build, so it holds
# one Inbox per person.
_SEEN: dict[str, dict[str, tuple[str, str]]] = {}


def _label(item: dict[str, Any]) -> str:
    kind = item.get('kind')
    if kind == 'skill_draft':
        text = item.get('name') or ''
    elif kind == 'offer':
        text = f"{item.get('title') or ''} (from {item.get('agent_name') or 'an agent'})"
    else:
        text = item.get('title') or item.get('tool_name') or ''
    text = ' '.join(str(text).split())
    return text if len(text) <= SEEN_LABEL_MAX else text[:SEEN_LABEL_MAX - 1].rstrip() + '…'


def seen(user_key: str, item_id: str) -> tuple[str, str] | None:
    """(kind, title) of an item in this person's last-built Inbox, or None."""
    return _SEEN.get(str(user_key), {}).get(str(item_id))


class InboxError(Exception):
    """Why an Inbox item couldn't be changed. ``status`` is the HTTP status the routes answer with."""

    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _pending_questions(user_key: str) -> list[dict[str, Any]]:
    from cognitrix.common.push_alerts import chat_href
    from cognitrix.questions import broker

    items = []
    for pending in list(broker._PENDING.values()):
        if str(pending.context.user_key) != user_key or pending.future.done():
            continue
        event = pending.event()
        items.append({
            'kind': 'question',
            'id': pending.request_id,
            'session_id': pending.context.session_id,
            'stream_id': pending.context.stream_id,
            'question': event,
            'created_at': None,
            # The chat the question waits in, and who asked.
            'href': getattr(pending.context, 'href', '') or chat_href(str(pending.context.session_id)),
            'agent_name': getattr(pending.context, 'agent_name', '') or '',
        })
    return items


async def items_for(user_key: str, *, admin: bool = False) -> list[dict[str, Any]]:
    """Everything waiting on this person, in the order the Inbox shows it:
    approvals from chats first (a turn is waiting on them right now), then
    task approvals, alerts, offers and skill drafts newest first, then open
    questions. ``admin`` only says whether a skill draft may be shared."""
    from cognitrix.skills import drafts
    from cognitrix.tasks import approvals, standing
    from cognitrix.tasks.automation import public_notification, unread_notifications
    from cognitrix.tasks.base import Task

    user_key = str(user_key)
    rows = await approvals.TaskApproval.find({'user_id': user_key, 'status': approvals.PENDING}) or []
    titles: dict[str, str] = {}

    async def title_of(task_id: str) -> str:
        if task_id and task_id not in titles:
            task = await Task.get(task_id)
            titles[task_id] = getattr(task, 'title', '') or ''
        return titles.get(task_id, '')

    items: list[dict[str, Any]] = []
    for row in rows:
        items.append({
            'kind': 'approval',
            **approvals.approval_payload(row),
            'task_title': await title_of(row.task_id or ''),
        })
    try:
        notes = await unread_notifications(user_key)
    except Exception as exc:
        if 'no such table' not in str(exc).lower():
            raise
        notes = []
    for row in notes:
        items.append({
            'kind': 'notification',
            **public_notification(row),
            'task_title': await title_of(row.task_id or ''),
        })
    # Offers from standing assistants, and skills learned from work that
    # wait for review (an admin reviews everyone's).
    for offer in await standing.offers_for(user_key):
        if offer.status == standing.OFFER_PENDING:
            items.append({'kind': 'offer', **standing.public_offer(offer)})
    for draft in await drafts.drafts_of(user_key):
        items.append({
            'kind': 'skill_draft', **drafts.public_draft(draft),
            'mine': True, 'can_approve': True, 'can_share': admin,
        })
    items.sort(key=lambda item: item.get('created_at') or '', reverse=True)
    from cognitrix.safety.approval_alerts import pending_chat_approvals

    items[:0] = pending_chat_approvals(user_key)
    items.extend(_pending_questions(user_key))
    _SEEN[user_key] = {str(i.get('id')): (str(i.get('kind') or ''), _label(i)) for i in items if i.get('id')}
    return items


# --- alerts ------------------------------------------------------------------------

async def dismiss_alert(user_key: str, alert_id: str) -> Any:
    """Mark one of the person's alerts read, which takes it out of the Inbox."""
    from cognitrix.tasks.automation import AgentNotification, utcnow_str

    row = await AgentNotification.get(str(alert_id or ''))
    if row is None or str(row.user_id) != str(user_key):
        raise InboxError('not_found', 'Notification not found', 404)
    if not row.read_at:
        await AgentNotification.update_one({'id': row.id}, {'read_at': utcnow_str()})
    return row


# --- offers ------------------------------------------------------------------------

async def offer_of(user_key: str, offer_id: str) -> Any:
    from cognitrix.tasks import standing

    row = await standing.AgentOffer.get(str(offer_id or ''))
    if row is None or str(row.user_id) != str(user_key):
        raise InboxError('not_found', 'Offer not found', 404)
    return row


async def _feedback(user_key: str, verdict: str, title: str) -> None:
    try:
        from cognitrix.assistant.proactivity import record_feedback

        await record_feedback(user_key, verdict, title)
    except Exception:
        logger.debug('Could not record the %s offer', verdict, exc_info=True)


async def dismiss_offer(user_key: str, offer_id: str) -> Any:
    """Turn down an offer; the assistant that made it learns from that."""
    from cognitrix.tasks import standing

    row = await offer_of(user_key, offer_id)
    if not await standing.decide_offer(row, standing.OFFER_DISMISSED):
        raise InboxError('already_answered', 'This offer was already answered')
    await _feedback(user_key, 'dismissed', row.title)
    return row


async def accept_offer(user_key: str, offer_id: str) -> dict[str, Any]:
    """Accept an offer: start a chat in which the agent that made it does what it offered."""
    from cognitrix.agents import access as agent_access
    from cognitrix.sessions import agent_chats
    from cognitrix.tasks import standing

    row = await offer_of(user_key, offer_id)
    agent = await agent_access.find_visible_agent(user_key, agent_id=row.agent_id)
    if agent is None:
        raise InboxError('agent_gone', 'The agent that made this offer no longer exists')
    if not await standing.decide_offer(row, standing.OFFER_ACCEPTED):
        raise InboxError('already_answered', 'This offer was already answered')
    await _feedback(user_key, 'useful', row.title)
    try:
        session = await agent_chats.create_chat(user_key, agent, {
            'agent_id': str(agent.id), 'agent_name': str(agent.name or ''), 'session_id': None,
            'depth': 0, 'report_back': False, 'exchanges': 1, 'offer_id': str(row.id),
        })
        agent_chats.send_turn(user_key, agent, session, standing.accept_prompt(row, agent))
    except Exception:
        await standing.AgentOffer.update_one(
            {'id': row.id}, {'status': standing.OFFER_PENDING, 'decided_at': None})
        logger.exception('Could not start the chat for offer %s', row.id)
        raise InboxError('chat_failed', "Couldn't start the chat. Try again.", 500) from None
    await standing.AgentOffer.update_one({'id': row.id}, {'session_id': str(session.id)})
    return {'status': standing.OFFER_ACCEPTED, 'session_id': str(session.id), 'agent_id': str(agent.id),
            'agent_name': str(agent.name or ''), 'title': row.title}


# --- skill drafts ------------------------------------------------------------------

async def draft_of(user_key: str, draft_id: str) -> Any:
    from cognitrix.skills import drafts

    row = await drafts.SkillDraft.get(str(draft_id or ''))
    if row is None or str(row.user_id) != str(user_key):
        raise InboxError('not_found', 'Draft not found', 404)
    if row.status != drafts.PENDING:
        raise InboxError('already_reviewed', 'This draft was already reviewed')
    return row
