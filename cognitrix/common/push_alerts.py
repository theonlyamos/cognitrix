"""Push alerts for chat events that happen while the person may be away: a
reply that finished, and a question an agent is waiting on.

Approvals have their own (``safety/approval_alerts.py``), and agent alerts,
offers and task results push where they are saved. Every push carries the
same tag the open app uses for its own notice of that event, so a browser
that gets both shows one. The service worker drops a push while a Cognitrix
window is in front of the person (sw.js).
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

logger = logging.getLogger('cognitrix.log')

PREVIEW_CHARS = 160

_background: set[asyncio.Task] = set()


def chat_href(session_id: str, team_id: str = '') -> str:
    if team_id:
        return f'/home?team={team_id}&chat={session_id}'
    return f'/home?chat={session_id}'


def _preview(text: Any) -> str:
    text = ' '.join(str(text or '').split())
    return text if len(text) <= PREVIEW_CHARS else text[:PREVIEW_CHARS - 1] + '…'


def last_reply_text(events: list[dict[str, Any]]) -> str:
    """The text of the turn's last answer, from a chat run's event log."""
    for event in reversed(events or []):
        if event.get('type') == 'generate' and isinstance(event.get('content'), str) and event['content'].strip():
            return event['content']
    return ''


# ------------------------------------------------------------- chat replies

def reply_hook(agent_name: str, href: str) -> Callable[[Any], None]:
    """A ``ChatRun.on_finish`` hook that pushes "<agent> replied" once the
    turn has finished on its own. A turn the person stopped, one that ended
    in an error, and chats agents run among themselves push nothing."""

    def finished(run: Any) -> None:
        try:
            if getattr(run, 'status', '') != 'complete':
                return
            if getattr(run, 'started_by_agent', False) or getattr(run, 'swarm_id', ''):
                return
            # On the device that ran a turn for another one: that one tells the person.
            if getattr(run, 'forwarded_from', None):
                return
            from cognitrix.common import webpush

            text = _preview(last_reply_text(getattr(run, 'events', [])))
            webpush.send_soon(
                str(run.user_key), f'{agent_name or "Your agent"} replied',
                text or 'Open the chat to read the reply.',
                url=href, tag=f'reply-{run.session_id}', event='chat_reply')
        except Exception:
            logger.exception('Could not push a finished chat reply')

    return finished


# ---------------------------------------------------------------- questions

def question_text(spec_event: dict[str, Any]) -> str:
    if str(spec_event.get('prompt') or '').strip():
        return str(spec_event['prompt'])
    for item in spec_event.get('questions') or []:
        if isinstance(item, dict) and str(item.get('prompt') or '').strip():
            return str(item['prompt'])
    return ''


async def _question_later(request_id: str, user_key: str, agent_name: str, href: str) -> None:
    from cognitrix.questions import broker
    from cognitrix.safety.approval_alerts import alert_delay

    await asyncio.sleep(alert_delay())
    pending = broker._PENDING.get(request_id)
    if pending is None or pending.future.done():
        return  # answered while it was on screen
    from cognitrix.common import webpush

    await webpush.send_to_user(
        user_key, f'{agent_name or "An agent"} asked you a question',
        _preview(question_text(pending.event())) or 'Open the chat to answer.',
        url=href, tag=f'question-{request_id}', event='question',
        extra={'require_interaction': True})


def schedule_question(request_id: str, context: Any) -> None:
    """Called when a chat question starts waiting. Pushes it if it is still
    unanswered after the same short wait as an approval."""
    if not getattr(context, 'push', False) or not getattr(context, 'user_key', ''):
        return
    from cognitrix.common import webpush

    if not webpush.enabled():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    href = getattr(context, 'href', '') or chat_href(str(context.session_id))
    task = loop.create_task(_question_later(
        request_id, str(context.user_key), getattr(context, 'agent_name', ''), href))
    _background.add(task)
    task.add_done_callback(_background.discard)
