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
import re
from collections.abc import Callable
from typing import Any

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


_THINK_BLOCK = re.compile(r'<think>.*?</think>', re.DOTALL | re.IGNORECASE)
_THINK_TAIL = re.compile(r'<think>.*\Z', re.DOTALL | re.IGNORECASE)


def strip_thinking(text: str) -> str:
    """``text`` without ``<think>`` blocks, including one left unclosed."""
    return _THINK_TAIL.sub('', _THINK_BLOCK.sub('', text or '')).strip()


def last_reply_text(events: list[dict[str, Any]]) -> str:
    """The text of the turn's last answer, from a chat run's event log: the
    last saved reply's words, else the last streamed text. Never the model's
    thinking."""
    events = [e for e in events or [] if isinstance(e, dict)]
    for event in reversed(events):
        if event.get('type') == 'reply_saved' and isinstance(event.get('words'), str):
            words = strip_thinking(event['words'])
            if words:
                return words
    for event in reversed(events):
        if event.get('type') == 'generate' and isinstance(event.get('content'), str):
            text = strip_thinking(event['content'])
            if text:
                return text
    return ''


def _turn_answered(run: Any) -> bool:
    """The turn ended on its own with an answer, not an error."""
    if getattr(run, 'status', '') != 'complete' or getattr(run, 'failed', False):
        return False
    events = [e for e in (getattr(run, 'events', None) or []) if isinstance(e, dict)]
    if not events or events[-1].get('type') != 'turn_complete':
        return False
    return not any(e.get('type') == 'error' for e in events)


# ------------------------------------------------------------- chat replies

def reply_hook(agent_name: str, href: str) -> Callable[[Any], None]:
    """A ``ChatRun.on_finish`` hook that pushes "<agent> replied" once the
    turn has finished on its own with an answer. A turn the person stopped,
    one that ended in or only reported an error, and chats agents run among
    themselves push nothing."""

    def finished(run: Any) -> None:
        try:
            if not _turn_answered(run):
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
                url=href, tag=f'reply-{run.session_id}', event='chat_reply',
                extra={'renotify': True}, session_id=str(run.session_id))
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


def question_tag(request_id: str) -> str:
    """The tag the app uses for a question's notice (ids may already carry
    the ``question-`` prefix)."""
    request_id = str(request_id)
    return request_id if request_id.startswith('question-') else f'question-{request_id}'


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
        url=href, tag=question_tag(request_id), event='question',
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
