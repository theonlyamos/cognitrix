"""People the person has written to, so a check-in that acts on its own never
messages someone new.

The person's standing rule for their main assistant's check-ins is that
messages to people they haven't written to before wait for them. A call that
sends a message (email, chat, SMS, a comment, an invite) during such a
check-in goes to the person, and the reviewer can't stand in, unless every
recipient is someone they wrote to: someone a message went to while they were
there (their chat, or an approval card they answered), or someone named in
their saved memories. A send whose recipients can't be read from the call (a
reply by message id) counts as new.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from cognitrix.db import Model
from cognitrix.safety.destructive_ops import RiskAssessment, RiskLevel

logger = logging.getLogger('cognitrix.log')

CATEGORY = 'new_recipient'
KEEP_PER_USER = 2000

# Words in a tool name that mean it messages someone.
_MESSAGE_WORDS = frozenset({
    'send', 'reply', 'forward', 'message', 'email', 'mail', 'sms', 'text', 'post', 'comment', 'invite',
    'tweet', 'broadcast', 'dm', 'chat', 'call',
})
# Tools that publish or pay rather than message a person: other rules cover them.
_NOT_MESSAGES = frozenset({'publish', 'deploy', 'pay', 'purchase', 'buy', 'transfer'})

# Parameter names that hold who a message goes to.
_RECIPIENT_KEYS = frozenset({
    'to', 'cc', 'bcc', 'recipient', 'recipients', 'email', 'emails', 'address', 'addresses',
    'phone', 'phone_number', 'number', 'to_number', 'attendees', 'invitees', 'participants',
    'user', 'users', 'user_id', 'chat_id', 'channel', 'channel_id', 'username', 'handle',
})
_EMAIL = re.compile(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+')
_SPLIT = re.compile(r'[,;\s]+')


class KnownRecipient(Model):
    """Someone a message went to while the person was there."""

    user_id: str
    address: str
    """Lower-cased email, number, handle or channel id."""


MODELS = (KnownRecipient,)


def _words(name: str) -> set[str]:
    spaced = re.sub(r'([a-z0-9])([A-Z])', r'\1 \2', str(name or ''))
    return {w for w in re.split(r'[^A-Za-z0-9]+', spaced.lower()) if w}


def is_message(names: tuple[str, ...] | list[str], risk: RiskAssessment | None = None) -> bool:
    """Whether a call with these tool names (the tool, and the tool it runs
    for Run Mcp Tool) sends a message to people."""
    words: set[str] = set()
    for name in names:
        words |= _words(name)
    if words & _NOT_MESSAGES:
        return False
    if 'external_send' in set(getattr(risk, 'categories', None) or []) and words & _MESSAGE_WORDS:
        return True
    return bool(words & {'send', 'reply', 'forward', 'sms', 'tweet', 'dm'})


def _clean(value: str) -> str:
    text = str(value or '').strip().strip('<>"\'').lower()
    found = _EMAIL.search(text)
    return found.group(0) if found else text


def recipients(params: Any) -> list[str] | None:
    """Who a message goes to, read from the call's parameters (and the
    arguments it passes on, for Run Mcp Tool). None when the call names
    nobody."""
    found: list[str] = []
    seen_key = False

    def take(value: Any) -> None:
        if isinstance(value, dict):
            for key in ('email', 'address', 'emailAddress', 'id', 'phone', 'number'):
                if value.get(key):
                    take(value[key])
                    return
            return
        if isinstance(value, (list, tuple)):
            for item in value:
                take(item)
            return
        text = str(value or '').strip()
        if not text:
            return
        emails = _EMAIL.findall(text)
        parts = emails or [p for p in _SPLIT.split(text) if p]
        for part in parts:
            cleaned = _clean(part)
            if cleaned and cleaned not in found:
                found.append(cleaned)

    def walk(params: Any, depth: int = 0) -> None:
        nonlocal seen_key
        if not isinstance(params, dict) or depth > 3:
            return
        for key, value in params.items():
            low = str(key).lower()
            if low in _RECIPIENT_KEYS:
                seen_key = True
                take(value)
            elif isinstance(value, dict):
                walk(value, depth + 1)
            elif isinstance(value, str) and low in ('arguments', 'args', 'params', 'input'):
                import json

                try:
                    walk(json.loads(value), depth + 1)
                except ValueError:
                    pass

    walk(params)
    if not found:
        return None if not seen_key else []
    return found


async def _memory_text(user_id: str) -> str:
    from cognitrix.models.memory import Memory

    try:
        rows = await Memory.find({'user_id': str(user_id)}) or []
    except Exception:
        return ''
    return '\n'.join(str(r.content or '').lower() for r in rows if not getattr(r, 'pending', False))


async def unknown(user_id: str, addresses: list[str]) -> list[str]:
    """The ones in ``addresses`` the person never wrote to."""
    if not addresses:
        return []
    try:
        rows = await KnownRecipient.find({'user_id': str(user_id)}) or []
    except Exception:
        rows = []
    known = {str(r.address) for r in rows}
    left = [a for a in addresses if a not in known]
    if not left:
        return []
    memories = await _memory_text(user_id)
    return [a for a in left if not (len(a) > 3 and a in memories)]


async def remember(user_id: str, addresses: list[str] | None) -> None:
    """Record that a message went to these people while the person was there."""
    if not user_id or not addresses:
        return
    try:
        rows = await KnownRecipient.find({'user_id': str(user_id)}) or []
        known = {str(r.address) for r in rows}
        for address in addresses[:50]:
            if address and address not in known:
                await KnownRecipient(user_id=str(user_id), address=address[:320]).save()
                known.add(address)
        if len(rows) > KEEP_PER_USER:
            rows.sort(key=lambda r: str(getattr(r, 'created_at', '') or ''))
            for old in rows[:len(rows) - KEEP_PER_USER]:
                await KnownRecipient.delete_many({'id': old.id})
    except Exception:
        logger.debug('Could not remember who a message went to', exc_info=True)


async def new_people(user_id: str, names: tuple[str, ...], params: Any,
                     risk: RiskAssessment | None) -> list[str] | None:
    """In an acting check-in: the people a message would go to that the person
    never wrote to (['someone new'] when the call doesn't say who), or None
    when the call is fine as it is."""
    from cognitrix.safety.permissions import acting_checkin

    if not acting_checkin.get() or not is_message(names, risk):
        return None
    to = recipients(params)
    if not to:
        return ['someone the call does not name']
    new = await unknown(user_id, to)
    return new or None


def asking(risk: RiskAssessment, people: list[str]) -> RiskAssessment:
    """The risk shown on the card for a message to someone new."""
    level = risk.risk_level if risk.risk_level != RiskLevel.LOW else RiskLevel.MEDIUM
    categories = [*(risk.categories or [])]
    if CATEGORY not in categories:
        categories.append(CATEGORY)
    who = ', '.join(people[:5]) + (' and others' if len(people) > 5 else '')
    return RiskAssessment(level, categories,
                          f"A check-in wants to message someone you haven't written to before ({who})",
                          risk.confidence)
