"""A small row per chat for the chat list.

A session keeps its whole history in one value, so listing chats by loading
sessions means loading every message of every chat. The list reads these rows
instead: title, flags, counts and times, written whenever a session is saved.

Rows are a cache of the session, never the source of truth. Access is still
decided by the ownership bindings; a row only says what to show.
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

from pydantic import field_validator

from cognitrix.db import Model

logger = logging.getLogger('cognitrix.log')

KIND_AGENT, KIND_TEAM, KIND_SKIP, KIND_MARKER = 'agent', 'team', 'skip', 'marker'


class ChatIndex(Model):
    session_id: str
    user_id: str = ''
    kind: str = KIND_AGENT
    """agent, team, skip (a session that is not a chat, e.g. a task step) or
    marker (bookkeeping: this person's older chats have been indexed)."""
    agent_id: str = ''
    team_id: str = ''
    project_id: str = ''
    title: str = ''
    """The title the model wrote, or the first message until there is one."""
    custom_title: str = ''
    pinned: bool = False
    archived: bool = False
    snoozed_until: str = ''
    """ISO UTC timestamp until which the thread is snoozed (empty when not snoozed)."""
    settled: bool = False
    """Marked done and moved into the collapsible Settled group."""
    settled_at: str = ''
    """ISO UTC timestamp when the thread was settled (empty when active)."""
    incognito: bool = False
    record: bool = False
    """Recording of computer work is on for this chat (cognitrix/recordings)."""
    message_count: int = 0
    started: str = ''
    changed: str = ''
    """The session's updated_at, ISO."""
    started_by: dict[str, Any] | None = None
    ran_on: dict[str, Any] | None = None
    """Where the chat's last turn ran (Session.ran_on), for the device chip."""

    @field_validator(
        'user_id', 'agent_id', 'team_id', 'project_id', 'title', 'custom_title',
        'snoozed_until', 'settled_at', 'started', 'changed', mode='before',
    )
    @classmethod
    def _text(cls, value):
        return '' if value is None else str(value)

    @field_validator('pinned', 'archived', 'settled', 'incognito', 'record', mode='before')
    @classmethod
    def _flag(cls, value):
        return bool(value)

    @field_validator('message_count', mode='before')
    @classmethod
    def _count(cls, value):
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    @field_validator('started_by', 'ran_on', mode='before')
    @classmethod
    def _started_by(cls, value):
        if isinstance(value, str):
            import json

            try:
                value = json.loads(value)
            except ValueError:
                return None
        return value if isinstance(value, dict) else None


# Per-person change counters, so a chat list can ask "anything new?" cheaply
# instead of re-reading every row. In memory: a restart starts a new epoch,
# which reads as a change and makes lists re-read once.
_EPOCH = uuid.uuid4().hex[:8]
_VERSIONS: dict[str, int] = {}


def _bump(user_id: str) -> None:
    if user_id:
        _VERSIONS[user_id] = _VERSIONS.get(user_id, 0) + 1


def version(user_id: str) -> str:
    """Changes whenever a chat of this person is added, changed or removed."""
    return f'{_EPOCH}-{_VERSIONS.get(str(user_id), 0)}'


def _marker_id(user_id: str) -> str:
    return f'indexed:{user_id}'


async def _owner_of(session) -> str:
    owner = str(getattr(session, 'user_id', None) or '')
    if owner:
        return owner
    from cognitrix.session_ownership import SessionOwnership

    binding = await SessionOwnership.find_one({'session_id': str(session.id)})
    return str(getattr(binding, 'user_id', '') or '') if binding is not None else ''


def _fields(
    session,
    owner: str,
    *,
    message_count: int | None = None,
    first_user_message: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from cognitrix.api.routes.sessions import _session_title, _started_by
    from cognitrix.teams import group_chat

    chat = session.chat or []
    team = bool(getattr(session, 'group_chat', None)) and bool(session.team_id)
    changed = getattr(session, 'updated_at', None)
    if team:
        title = group_chat.chat_title(chat)
    else:
        auto_title = (getattr(session, 'auto_title', None) or '').strip()
        if auto_title:
            title = auto_title
        elif chat:
            title = _session_title(chat)
        elif first_user_message is not None:
            title = _session_title([first_user_message])
        else:
            title = 'New conversation'
    count = len(chat) if chat else (message_count if message_count is not None else 0)
    return {
        'session_id': str(session.id),
        'user_id': owner,
        'kind': KIND_TEAM if team else KIND_AGENT,
        'agent_id': str(session.agent_id or ''),
        'team_id': str(session.team_id or ''),
        'project_id': str(getattr(session, 'project_id', None) or ''),
        'title': title,
        'custom_title': (getattr(session, 'title', None) or '').strip(),
        'pinned': bool(getattr(session, 'pinned', False)),
        'archived': bool(getattr(session, 'archived', False)),
        'snoozed_until': str(getattr(session, 'snoozed_until', None) or ''),
        'settled': bool(getattr(session, 'settled', False)),
        'settled_at': str(getattr(session, 'settled_at', None) or ''),
        'incognito': bool(getattr(session, 'incognito', False)),
        'record': bool(getattr(session, 'record', False)),
        'message_count': count,
        'started': str(session.datetime or ''),
        'changed': changed.isoformat() if hasattr(changed, 'isoformat') else str(changed or ''),
        'started_by': _started_by(session),
        'ran_on': ran_on(session),
    }


def ran_on(source) -> dict[str, Any] | None:
    """A chat's recorded device (Session.ran_on), or None when not recorded."""
    return normalise_ran_on(getattr(source, 'ran_on', None))


def normalise_ran_on(value: Any) -> dict[str, Any] | None:
    """A stored ran_on value (a dict or its JSON) as a dict, or None when not recorded."""
    if isinstance(value, str):
        import json

        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict) or value.get('kind') not in ('server', 'sandbox', 'paired', 'device'):
        return None
    place = {'kind': value['kind'], 'id': str(value.get('id') or ''),
             'name': str(value.get('name') or ''), 'at': str(value.get('at') or '')}
    # A group device's platform, role and form (rows from before have none).
    for key, allowed in _RAN_ON_TRAITS.items():
        trait = str(value.get(key) or '')[:40]
        if trait and (allowed is None or trait in allowed):
            place[key] = trait
    return place


_RAN_ON_TRAITS: dict[str, tuple[str, ...] | None] = {
    'platform': None, 'role': ('server', 'desktop'), 'form': ('laptop', 'desktop', 'unknown')}


def shown_ran_on(value: Any) -> dict[str, Any] | None:
    """ran_on as this install's chat list shows it. The chats' usual device
    (no chip) is the server: a group device whose recorded role is 'server'
    shows as the server from every device. A row from before roles were
    recorded falls back to the device answering the list counting as the
    server. Decided here, never in the synced row."""
    place = normalise_ran_on(value)
    if place is not None and place['kind'] == 'device':
        role = place.get('role')
        if role == 'server':
            return {'kind': 'server', 'id': '', 'name': '', 'at': place['at']}
        if not role:
            from cognitrix.devices import turns as device_turns

            me = device_turns.this_device()
            if me and place['id'] == me:
                return {'kind': 'server', 'id': '', 'name': '', 'at': place['at']}
    return place


def session_json(session: Any) -> dict[str, Any]:
    """session.json() with ran_on as the chat list shows it (shown_ran_on),
    not the raw stored place: for every route and push channel that sends a
    whole session."""
    data = session.json()
    if 'ran_on' in data:
        data['ran_on'] = shown_ran_on(data['ran_on'])
    return data


async def set_ran_on(session_id: str, place: dict[str, Any] | None) -> None:
    """Update only ran_on on a chat's row, without reloading the chat. Never raises."""
    try:
        for row in await ChatIndex.find({'session_id': str(session_id)}):
            await ChatIndex.update_one({'id': row.id}, {'ran_on': place})
            _bump(row.user_id)
    except Exception:
        logger.debug('Could not index where chat %s ran', session_id, exc_info=True)


async def _upsert(fields: dict[str, Any]) -> None:
    row = await ChatIndex.find_one({'session_id': fields['session_id']})
    if row is None:
        await ChatIndex(**fields).save()
    else:
        await ChatIndex.update_one({'id': row.id}, fields)
        if row.user_id and row.user_id != fields.get('user_id'):
            _bump(row.user_id)
    _bump(str(fields.get('user_id') or ''))


async def record(session) -> None:
    """Write or refresh the row for a saved session. Never raises."""
    if getattr(session, 'id', None):
        try:
            from cognitrix.sessions import compaction

            if not (getattr(session, 'chat', None) or []):
                await compaction.invalidate_compaction(str(session.id))
            else:
                await compaction.reconcile_saved_compaction(session)
        except Exception:
            logger.debug('Could not reconcile compaction for saved chat %s', getattr(session, 'id', None), exc_info=True)
    try:
        if not getattr(session, 'id', None):
            return
        if session.task_id or session.run_id:
            return
        if getattr(session, 'public_link_id', None):
            return  # a visitor's chat on a public link is not in the owner's list
        owner = await _owner_of(session)
        if not owner:
            return
        await _upsert(_fields(session, owner))
    except Exception:
        logger.debug('Could not index chat %s', getattr(session, 'id', None), exc_info=True)


async def refresh(session_id: str) -> None:
    try:
        from cognitrix.sessions.base import Session

        session = await Session.get(str(session_id))
        if session is not None:
            await record(session)
    except Exception:
        logger.debug('Could not refresh chat index for %s', session_id, exc_info=True)


async def forget(session_id: Any) -> None:
    try:
        from cognitrix.sessions import compaction

        await compaction.invalidate_compaction(str(session_id))
    except Exception:
        logger.debug('Could not drop compaction for chat %s', session_id, exc_info=True)
    try:
        for row in await ChatIndex.find({'session_id': str(session_id)}):
            _bump(row.user_id)
        await ChatIndex.delete_many({'session_id': str(session_id)})
    except Exception:
        logger.debug('Could not drop chat index row for %s', session_id, exc_info=True)


async def rows_for(user_id: str, owned_ids: list[str]) -> list[ChatIndex]:
    """This person's rows, after indexing any of their chats that have none
    (chats from before the index existed)."""
    from cognitrix.sessions.base import Session

    rows = list(await ChatIndex.find({'user_id': str(user_id)}))
    known = {row.session_id for row in rows}
    added = False

    # Chats bound to this person without a row yet: avoid N+1 full-transcript
    # hydration by batching message counts and first user turns for ordinary chats.
    from cognitrix.sessions import messages as session_messages

    missing_ordinary: list[Any] = []
    for session_id in owned_ids:
        if session_id in known:
            continue
        session = await Session.get_metadata(session_id)
        if session is None:
            continue
        if session.task_id or session.run_id:
            await _upsert({'session_id': session_id, 'user_id': str(user_id), 'kind': KIND_SKIP})
            added = True
        elif bool(getattr(session, 'group_chat', None)) and bool(session.team_id):
            await Session._hydrate(session)
            await _upsert(_fields(session, str(user_id)))
            added = True
        else:
            missing_ordinary.append(session)

    if missing_ordinary:
        need_counts = [str(s.id) for s in missing_ordinary if not (s.chat or [])]
        counts = await session_messages.counts_for_sessions(need_counts) if need_counts else {}
        need_titles = [
            str(s.id)
            for s in missing_ordinary
            if not (s.chat or []) and not (getattr(s, 'auto_title', None) or '').strip()
        ]
        first_msgs = (
            await session_messages.first_user_messages_for_sessions(need_titles, require_explicit_text=True)
            if need_titles
            else {}
        )
        for session in missing_ordinary:
            sid = str(session.id)
            await _upsert(
                _fields(
                    session,
                    str(user_id),
                    message_count=counts.get(sid),
                    first_user_message=first_msgs.get(sid),
                ),
            )
        added = True

    # Group chats have no binding; look through this person's sessions once
    # without N+1 message hydration, hydrating only unindexed group chats.
    if _marker_id(str(user_id)) not in known:
        for session in await Session.find({'user_id': str(user_id)}, hydrate_messages=False):
            if session.group_chat and session.team_id and str(session.id) not in known:
                await Session._hydrate(session)
                await _upsert(_fields(session, str(user_id)))
        await _upsert({'session_id': _marker_id(str(user_id)), 'user_id': str(user_id), 'kind': KIND_MARKER})
        added = True

    if added:
        rows = list(await ChatIndex.find({'user_id': str(user_id)}))
    return [row for row in rows if row.kind in (KIND_AGENT, KIND_TEAM)]
