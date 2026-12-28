"""Remotely accessible Session routes with durable ownership enforcement."""

import asyncio
import json
import logging
import math
import re
import weakref
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from cognitrix.api.fast_json import json_response
from cognitrix.common.security import (
    AuthContext,
    crud_scope,
    get_auth_context,
    jwt_only,
)
from cognitrix.db import Model
from cognitrix.session_ownership import (
    LifecycleToken,
    OwnershipConflict,
    OwnershipNotFound,
    OwnershipState,
    SessionOwnership,
    begin_clear,
    begin_delete,
    claim_new,
    discard_fresh_claim,
    finish_clear,
    finish_delete,
    owned_session_ids,
    principal_key,
    require_active_owned,
    require_owned,
    resume_lifecycle,
)
from cognitrix.sessions.access import visible_sessions
from cognitrix.sessions.base import CardState, Session
from cognitrix.sessions.groups import (
    MAX_SNOOZE_MINUTES,
    SnoozePreset,
    apply_thread_group_changes,
    group_summary_fields,
    parse_chat_timestamp,
    parse_utc,
    reopen_session,
    set_pinned,
    settle_session,
    snooze_session,
    timestamp_sort_key,
    unsnooze_session,
    utc_now,
)
from cognitrix.sessions.index import session_json
from cognitrix.tasks.run import TaskRun, run_acl_allowed

logger = logging.getLogger('cognitrix.log')

sessions_api = APIRouter(
    prefix='/sessions',
    dependencies=[Depends(crud_scope)],
)


class SessionUpdate(BaseModel):
    """What a person can change about a chat from the chat list."""

    model_config = ConfigDict(extra='forbid')

    # '' or None clears a custom name; the first message is shown again.
    title: str | None = Field(default=None, max_length=120)
    pinned: bool | None = None
    archived: bool | None = None
    # Record what agents do on a computer in this chat (cognitrix/recordings).
    record: bool | None = None
    # ISO UTC timestamp to snooze until; null or '' unsnoozes.
    snoozed_until: str | None = None
    # True marks settled (records settled_at, clears snooze); False reopens.
    settled: bool | None = None


class SessionPin(BaseModel):
    model_config = ConfigDict(extra='forbid')

    pinned: bool = True


class SessionSnooze(BaseModel):
    model_config = ConfigDict(extra='forbid')

    preset: SnoozePreset | None = None
    until: str | None = None
    duration_minutes: int | None = Field(default=None, ge=1, le=MAX_SNOOZE_MINUTES)


class SessionBranch(BaseModel):
    model_config = ConfigDict(extra='forbid')

    # 0-based position among the person's own text messages: the new chat
    # keeps everything up to the end of that message's answer.
    turn: int = Field(ge=0)
    expected: str | None = Field(default=None, max_length=200_000)


class SessionRewind(BaseModel):
    model_config = ConfigDict(extra='forbid')

    # 0-based position among the person's own text messages in this chat.
    turn: int = Field(ge=0)
    # What the page shows for that message; a mismatch means the page is out
    # of step with the saved chat and nothing is removed.
    expected: str | None = Field(default=None, max_length=200_000)
    keep: bool = False
    """Keep the message and its uploads and drop only what came after it, so
    it can be answered again. ``text`` then replaces its wording."""
    text: str | None = None


class SessionCreate(BaseModel):
    """Client-selectable fields for a new ordinary conversation."""

    model_config = ConfigDict(extra='forbid')

    agent_id: str | None = None
    team_id: str | None = None
    # Wire-compatible only; ownership is always server-authored.
    user_id: str | None = None


async def _settle_mutation(operation):
    mutation = asyncio.create_task(operation)
    try:
        return await asyncio.shield(mutation)
    except asyncio.CancelledError as cancelled:
        while not mutation.done():
            try:
                await asyncio.shield(mutation)
            except asyncio.CancelledError:
                continue
        result = mutation.result()
        raise cancelled


async def cleanup_owned_session_resources(
    *,
    session_id: str,
    user_id: str,
    agent_id: str,
    generation: int,
) -> None:
    """Exact-authority cleanup seam supplied by the artifact subsystem.

    Deliberately never falls back to the legacy session-id-only cleanup API.
    The ownership generation has already rotated before this hook is called,
    preventing a stale promotion from adopting storage during destruction.
    """
    from cognitrix import artifacts

    cleanup = getattr(artifacts, 'delete_owned_session_artifacts', None)
    if cleanup is None:
        raise RuntimeError('Exact owned-session artifact cleanup is unavailable')
    await cleanup(
        session_id=session_id,
        user_id=user_id,
        agent_id=agent_id,
        generation=generation,
    )
    try:
        # Messages held until a usage limit resets go with the chat (clear or delete).
        from cognitrix.usage import harness_limits

        harness_limits.drop_waiting(session_id)
    except Exception:  # noqa: BLE001 - delivery checks the chat's generation too
        logger.debug('Could not drop held messages for %s', session_id, exc_info=True)
    try:
        # Recordings of what agents did on a computer in this chat.
        from cognitrix import recordings

        await recordings.remove_for(chat_id=session_id)
    except Exception:  # noqa: BLE001 - the retention sweep removes them later
        logger.debug('Could not delete recordings for %s', session_id, exc_info=True)
    try:
        # Copies of the chat's attachments made for coding agent CLIs.
        from cognitrix.providers import harness_attach

        await asyncio.to_thread(harness_attach.forget_chat, session_id)
    except Exception:  # noqa: BLE001 - the maintenance sweep removes them later
        logger.debug('Could not delete CLI attachment copies for %s', session_id, exc_info=True)


def _session_title(chat) -> str:
    """Derive a conversation title from the first user text message."""
    for message in chat or []:
        if (
            str(message.get('role', '')).lower() == 'user'
            and message.get('type') == 'text'
            and message.get('content')
        ):
            from cognitrix.sessions.sharing import split_author

            # A message someone the chat is shared with wrote: their own words.
            first_line = split_author(str(message['content']))[1].strip().splitlines()[0]
            return first_line[:60] + ('…' if len(first_line) > 60 else '')
    return 'New conversation'


def _session_summary(
    session: Session,
    *,
    message_count: int | None = None,
    first_user_message: dict[str, Any] | None = None,
) -> dict:
    """Slim projection for list views; transcripts have a dedicated route."""
    from cognitrix.sessions import index as chat_index

    data = session.json()
    explicit_title = (getattr(session, 'title', None) or '').strip()
    auto_title = (getattr(session, 'auto_title', None) or '').strip()
    if explicit_title or auto_title:
        title = explicit_title or auto_title
    elif session.chat:
        title = _session_title(session.chat)
    elif first_user_message is not None:
        title = _session_title([first_user_message])
    else:
        title = 'New conversation'
    count = len(session.chat) if session.chat else (message_count if message_count is not None else 0)
    return {
        'id': session.id,
        'title': title,
        'renamed': bool(explicit_title),
        **group_summary_fields(session),
        'record': bool(getattr(session, 'record', False)),
        'datetime': session.datetime,
        'updated_at': data.get('updated_at'),
        'started_at': session.started_at,
        'completed_at': session.completed_at,
        'task_id': session.task_id,
        'run_id': session.run_id,
        'step_index': session.step_index,
        'step_title': session.step_title,
        'message_count': count,
        'started_by': _started_by(session),
        'ran_on': chat_index.shown_ran_on(getattr(session, 'ran_on', None)),
    }


async def _session_summaries(sessions: list[Session]) -> list[dict]:
    """Build list summaries in O(1) queries without N+1 transcript hydration."""
    if not sessions:
        return []
    from cognitrix.sessions import messages as session_messages

    need_counts = [str(s.id) for s in sessions if getattr(s, 'id', None) and not s.chat]
    counts = await session_messages.counts_for_sessions(need_counts) if need_counts else {}
    need_titles = [
        str(s.id)
        for s in sessions
        if getattr(s, 'id', None)
        and not s.chat
        and not (getattr(s, 'title', None) or '').strip()
        and not (getattr(s, 'auto_title', None) or '').strip()
    ]
    first_msgs = (
        await session_messages.first_user_messages_for_sessions(need_titles, require_explicit_text=True)
        if need_titles
        else {}
    )
    return [
        _session_summary(
            session,
            message_count=counts.get(str(session.id)),
            first_user_message=first_msgs.get(str(session.id)),
        )
        for session in sessions
    ]


def is_arena_chat(session: Any) -> bool:
    started_by = getattr(session, 'started_by', None)
    return isinstance(started_by, dict) and bool(started_by.get('arena_id'))


def _started_by(session: Session) -> dict | None:
    """Which agent started this chat, if one did (see sessions/agent_chats.py)."""
    started_by = getattr(session, 'started_by', None)
    if isinstance(started_by, dict) and started_by.get('arena_id'):
        # An Arena contender's chat: kept out of chat lists and search (it opens from its match).
        return {'agent_id': '', 'agent_name': 'Arena', 'session_id': None, 'arena_id': str(started_by['arena_id'])}
    if not isinstance(started_by, dict) or not started_by.get('agent_id'):
        return None
    return {
        'agent_id': str(started_by.get('agent_id')),
        'agent_name': str(started_by.get('agent_name') or ''),
        'session_id': started_by.get('session_id'),
        # A swarm worker's chat: opened from the Swarm card, not listed with the chats.
        **({'swarm_id': str(started_by['swarm_id'])} if started_by.get('swarm_id') else {}),
    }


async def _authorized_run(run_id: str, ctx: AuthContext) -> TaskRun:
    """Resolve a durable TaskRun through its immutable enqueue-time ACL."""
    run = await TaskRun.get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail='Task run not found')
    if not run_acl_allowed(run, ctx):
        raise HTTPException(status_code=403, detail='Not allowed to access this task run')
    return run


async def _visible_remote_sessions(
    sessions: list[Session],
    ctx: AuthContext,
    *,
    hydrate_chat: bool = True,
) -> list[Session]:
    """Combine exact ordinary ownership with immutable TaskRun visibility."""
    requested_ids = {str(session.id) for session in sessions}
    # Only the asked-for chats are loaded: every chat row carries its whole
    # history, and a person can own hundreds of them.
    owned = await _owned_sessions(ctx, only=requested_ids, hydrate_chat=hydrate_chat)
    visible = [session for session in owned if str(session.id) in requested_ids]
    visible_ids = {str(session.id) for session in visible}
    user_id = principal_key(ctx.user)
    run_candidates: list[Session] = []
    for session in sessions:
        if str(session.id) in visible_ids:
            continue
        # A row with any ordinary-session binding can never fall through to
        # TaskRun ACL authorization for a different principal.
        binding = await SessionOwnership.find_one(
            {'session_id': str(session.id)},
        )
        if binding is not None or not session.run_id:
            continue
        run_candidates.append(session)
    if run_candidates:
        visible.extend(await visible_sessions(run_candidates, ctx))
    return visible


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail='Session not found')


def _raise_ownership_error(error: Exception) -> None:
    if isinstance(error, OwnershipNotFound):
        raise _not_found() from None
    if isinstance(error, OwnershipConflict):
        raise HTTPException(status_code=409, detail=str(error)) from None
    raise error


async def _binding_for_context(
    session_id: str,
    ctx: AuthContext,
    *,
    expected_agent_id: str | None = None,
    active: bool = True,
):
    user_id = principal_key(ctx.user)
    try:
        require_binding = require_active_owned if active else require_owned
        binding = await require_binding(
            session_id,
            user_id,
            expected_agent_id,
        )
    except (OwnershipNotFound, OwnershipConflict) as error:
        _raise_ownership_error(error)
    if not ctx.agent_allowed(binding.agent_id):
        raise HTTPException(
            status_code=403,
            detail='API key not allowed for this session agent',
        )
    return binding


async def _load_authorized_session(
    session_id: str,
    ctx: AuthContext,
    *,
    expected_agent_id: str | None = None,
    hydrate_chat: bool = True,
) -> tuple[Any, Session]:
    try:
        binding = await require_active_owned(
            session_id,
            principal_key(ctx.user),
            expected_agent_id,
        )
    except OwnershipConflict as error:
        _raise_ownership_error(error)
    except OwnershipNotFound:
        # Only an entirely unbound row may use TaskRun authority. A foreign
        # durable binding must never fall through to the immutable run ACL.
        existing_binding = await SessionOwnership.find_one(
            {'session_id': session_id},
        )
        if existing_binding is not None:
            raise _not_found()
        session = (
            await Session.find_one({'id': session_id})
            if hydrate_chat
            else await Session.find_one_metadata({'id': session_id})
        )
        if session is None or not session.run_id:
            raise _not_found()
        await _authorized_run(str(session.run_id), ctx)
        agent_id = str(session.agent_id or '')
        if expected_agent_id is not None and agent_id != str(expected_agent_id):
            raise _not_found()
        return SimpleNamespace(
            session_id=str(session.id),
            user_id=principal_key(ctx.user),
            agent_id=agent_id,
        ), session
    if not ctx.agent_allowed(binding.agent_id):
        raise HTTPException(
            status_code=403,
            detail='API key not allowed for this session agent',
        )
    session = await Session.get(session_id) if hydrate_chat else await Session.get_metadata(session_id)
    if session is None or str(session.agent_id or '') != binding.agent_id:
        raise _not_found()
    return binding, session


async def _owned_sessions(
    ctx: AuthContext,
    *,
    agent_id: str | None = None,
    only: set[str] | None = None,
    hydrate_chat: bool = True,
) -> list[Session]:
    """The caller's own chats, or just those of them named in ``only``."""
    if agent_id is not None and not ctx.agent_allowed(agent_id):
        raise HTTPException(
            status_code=403,
            detail='API key not allowed for this agent',
        )
    user_id = principal_key(ctx.user)
    session_ids = await owned_session_ids(user_id, agent_id=agent_id)
    if only is not None:
        session_ids = [session_id for session_id in session_ids if session_id in only]
    sessions: list[Session] = []
    for session_id in session_ids:
        # Re-check the live binding before each Session row load.  This avoids
        # a list/delete race and filters API-key allowlists before data access.
        try:
            binding = await require_active_owned(session_id, user_id, agent_id)
        except (OwnershipNotFound, OwnershipConflict):
            continue
        if not ctx.agent_allowed(binding.agent_id):
            continue
        session = await Session.get(session_id) if hydrate_chat else await Session.get_metadata(session_id)
        if session is not None and str(session.agent_id or '') == binding.agent_id:
            sessions.append(session)
    return sessions


@sessions_api.get('')
async def get_all_sessions(ctx: AuthContext = Depends(get_auth_context)):
    sessions = await _visible_remote_sessions(
        list(await Session.all(hydrate_messages=False)),
        ctx,
        hydrate_chat=False,
    )
    items = [
        session_json(session)
        for session in sessions
        if not getattr(session, 'incognito', False) and not is_arena_chat(session)
    ]
    items.sort(key=lambda c: timestamp_sort_key(c.get('updated_at')), reverse=True)
    return JSONResponse(items)


@sessions_api.post('')
async def new_session(
    request: Request,
    body: SessionCreate,
    ctx: AuthContext = Depends(get_auth_context),
):
    agent_id = str(
        body.agent_id
        or getattr(getattr(request.state, 'agent', None), 'id', '')
        or ''
    ).strip()
    if not agent_id:
        raise HTTPException(status_code=400, detail='Session agent is required')
    if not ctx.agent_allowed(agent_id):
        raise HTTPException(
            status_code=403,
            detail='API key not allowed for this agent',
        )
    if body.team_id and not ctx.team_allowed(str(body.team_id)):
        raise HTTPException(
            status_code=403,
            detail='API key not allowed for this team',
        )

    # Construct persistence server-side so clients cannot inject ids, chat,
    # or TaskRun execution metadata into an ordinary remote session.
    user_id = principal_key(ctx.user)
    session = Session(agent_id=agent_id, team_id=body.team_id, user_id=user_id)
    session_id: str | None = None
    try:
        await _settle_mutation(session.save())
        session_id = str(session.id)
        await claim_new(session_id, user_id, agent_id)
    except BaseException as error:
        session_id = session_id or (
            str(session.id) if session.id is not None else None
        )
        if session_id is not None:
            async def compensate() -> None:
                # Delete the Session first; an exact fresh binding, if
                # claim_new committed before cancellation, is removed last.
                await Session.delete_many({'id': session_id})
                await discard_fresh_claim(session_id, user_id, agent_id)

            cleanup = asyncio.create_task(compensate())
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    continue
            cleanup.result()
        if isinstance(error, OwnershipConflict):
            _raise_ownership_error(error)
        raise
    return session_json(session)


async def all_chats(ctx: AuthContext):
    """Every chat the caller owns, newest first: one-to-one chats with any
    agent plus team group chats. Task-run sessions are left out."""
    from cognitrix.agents.access import can_view
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.teams import group_chat
    from cognitrix.teams.base import Team

    user_id = principal_key(ctx.user)
    run_key = str(getattr(ctx.user, 'id', None) or getattr(ctx.user, 'email', 'anon'))

    def running(session_id: str) -> bool:
        run = chat_runs.get_run(run_key, session_id)
        return bool(run and run.running)

    # Read from the chat index (one small row per chat), never from the
    # sessions themselves: a session row carries its whole message history.
    from cognitrix.session_ownership import OwnershipState
    from cognitrix.sessions import index as chat_index

    bindings = {
        binding.session_id: binding
        for binding in await SessionOwnership.find({'user_id': user_id})
        if binding.state == OwnershipState.ACTIVE
    }
    rows = await chat_index.rows_for(user_id, sorted(bindings))
    await _sweep_incognito(ctx, rows)
    chats: list[dict[str, Any]] = []
    teams: dict[str, Any] = {}
    for row in rows:
        if row.incognito:
            continue
        if row.kind == chat_index.KIND_TEAM:
            # Group chats are browser-only (their routes are JWT-only).
            if ctx.api_key is not None or not row.team_id:
                continue
            if row.team_id not in teams:
                team = await Team.get(row.team_id)
                teams[row.team_id] = team if team is not None and can_view(team, user_id) else None
            if teams[row.team_id] is None:
                continue
            chats.append({
                'id': row.session_id,
                'title': row.custom_title or row.title,
                'renamed': bool(row.custom_title),
                **group_summary_fields(row),
                'updated_at': row.changed,
                'message_count': row.message_count,
                'ran_on': chat_index.shown_ran_on(row.ran_on),
                'kind': 'team',
                'agent_id': None,
                'team_id': row.team_id,
                'project_id': row.project_id or None,
                'running': running(row.session_id),
            })
            continue
        # Access comes from the live binding, not from the index row.
        binding = bindings.get(row.session_id)
        if binding is None or not ctx.agent_allowed(binding.agent_id):
            continue
        if (row.started_by or {}).get('swarm_id') or (row.started_by or {}).get('arena_id'):
            # A swarm can have dozens of workers; their chats open from its card.
            # Arena contenders' chats open from the match (names stay hidden until a vote).
            continue
        chats.append({
            'id': row.session_id,
            'title': row.custom_title or row.title,
            'renamed': bool(row.custom_title),
            **group_summary_fields(row),
            'record': row.record,
            'datetime': row.started,
            'updated_at': row.changed,
            'started_at': None,
            'completed_at': None,
            'task_id': None,
            'run_id': None,
            'step_index': None,
            'step_title': None,
            'message_count': row.message_count,
            'started_by': row.started_by,
            'ran_on': chat_index.shown_ran_on(row.ran_on),
            'kind': 'agent',
            'agent_id': row.agent_id or str(binding.agent_id or ''),
            'team_id': None,
            'project_id': row.project_id or None,
            'running': running(row.session_id),
        })

    chats.sort(key=lambda c: timestamp_sort_key(c.get('updated_at')), reverse=True)
    return chats


# Declared before '/{session_id}' so 'chats' is not read as a session id.
@sessions_api.get('/chats', name='all_chats')
async def all_chats_route(ctx: AuthContext = Depends(get_auth_context)):
    return json_response(await all_chats(ctx))


@sessions_api.get('/chats/version')
async def chats_version(ctx: AuthContext = Depends(get_auth_context)):
    """A token that changes whenever one of the caller's chats is added,
    changed or removed, so the chat list can re-read only when it must (e.g.
    when an agent starts a chat with another agent in the background)."""
    from cognitrix.sessions import index as chat_index

    return {'version': chat_index.version(principal_key(ctx.user))}


SEARCH_MAX_RESULTS = 20


@sessions_api.get('/search')
async def search_chats(q: str = '', ctx: AuthContext = Depends(get_auth_context)):
    """Find the caller's own chats by words in the title or the messages."""
    from cognitrix.tools.chat_history import _snippet, _text_messages, _words

    words = _words(q)
    if not words:
        return []
    hits: list[tuple[int, datetime, dict[str, Any]]] = []
    for session in await _owned_sessions(ctx):
        if session.task_id or session.run_id or session.group_chat or getattr(session, 'incognito', False):
            continue
        if is_arena_chat(session):
            continue
        summary = _session_summary(session)
        title_hits = len(words & _words(summary['title']))
        best: tuple[int, str] = (0, '')
        for message in _text_messages(session):
            found = len(words & _words(message['content']))
            if found > best[0]:
                best = (found, _snippet(message['content'], words))
        if not title_hits and not best[0]:
            continue
        hits.append((title_hits * 2 + best[0], timestamp_sort_key(summary.get('updated_at')), {
            'id': summary['id'],
            'title': summary['title'],
            'agent_id': str(session.agent_id or ''),
            'updated_at': summary.get('updated_at'),
            'archived': summary['archived'],
            'snippet': best[1],
        }))
    hits.sort(key=lambda h: (h[0], h[1]), reverse=True)
    return [h[2] for h in hits[:SEARCH_MAX_RESULTS]]


def _chat_is_running(ctx: AuthContext, session_id: str) -> bool:
    from cognitrix.sessions import runs as chat_runs

    run_key = str(getattr(ctx.user, 'id', None) or getattr(ctx.user, 'email', 'anon'))
    run = chat_runs.get_run(run_key, session_id)
    return bool(run and run.running)


async def _load_mutable_chat(session_id: str, ctx: AuthContext, *, check_running: bool = True) -> Session:
    _, session = await _load_authorized_session(session_id, ctx)
    if session.task_id or session.run_id:
        raise _not_found()
    # A running turn saves its own copy of the chat when it ends and would
    # undo this change.
    if check_running:
        _refuse_if_running(ctx, session_id)
    return session


def _refuse_if_running(ctx: AuthContext, session_id: str) -> None:
    if _chat_is_running(ctx, session_id):
        raise HTTPException(status_code=409, detail='This chat is still working. Try again when it finishes.')


@sessions_api.patch('/{session_id}')
async def update_session(
    session_id: str,
    body: SessionUpdate,
    ctx: AuthContext = Depends(get_auth_context),
):
    """Rename, pin, snooze, settle, archive or turn recording on/off for one of the caller's chats."""
    session = await _load_mutable_chat(session_id, ctx, check_running=False)
    changes = body.model_dump(exclude_unset=True)
    if set(changes) == {'record'} and changes['record'] is not None:
        # Saved on its own: a running turn leaves it as stored when it saves
        # (CHAT_CHOICES), so it can change mid-turn.
        session.record = bool(changes['record'])
        data = {'record': session.record}
        if not session.record:  # a paired computer's whole screen needs asking again
            data['record_whole_screen'] = False
        await type(session).update_one({'id': str(session.id)}, data)
        if not session.record:
            from cognitrix import recordings
            await recordings.turned_off(str(session.id))
        return _session_summary(session)
    _refuse_if_running(ctx, session_id)
    if 'title' in changes:
        session.title = (changes['title'] or '').strip() or None
    try:
        apply_thread_group_changes(session, changes)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    stop_recording = changes.get('record') is False and bool(session.record)
    if changes.get('record') is not None:
        session.record = bool(changes['record'])
        if not session.record:
            session.record_whole_screen = False
    await session.save(bump_updated_at=False)
    if stop_recording:
        from cognitrix import recordings
        await recordings.turned_off(str(session.id))
    return _session_summary(session)


@sessions_api.post('/{session_id}/pin')
async def pin_session(
    session_id: str,
    body: SessionPin,
    ctx: AuthContext = Depends(get_auth_context),
):
    """Pin or unpin one of the caller's chats."""
    session = await _load_mutable_chat(session_id, ctx)
    set_pinned(session, body.pinned)
    await session.save(bump_updated_at=False)
    return _session_summary(session)


@sessions_api.post('/{session_id}/snooze')
async def snooze_session_route(
    session_id: str,
    body: SessionSnooze,
    ctx: AuthContext = Depends(get_auth_context),
):
    """Snooze one of the caller's chats using a preset, duration, or explicit UTC timestamp."""
    session = await _load_mutable_chat(session_id, ctx)
    try:
        snooze_session(
            session,
            preset=body.preset,
            until=body.until,
            duration_minutes=body.duration_minutes,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await session.save(bump_updated_at=False)
    return _session_summary(session)


@sessions_api.delete('/{session_id}/snooze')
async def unsnooze_session_route(
    session_id: str,
    ctx: AuthContext = Depends(get_auth_context),
):
    """Clear an active snooze so the chat immediately returns to active threads."""
    session = await _load_mutable_chat(session_id, ctx)
    unsnooze_session(session)
    await session.save(bump_updated_at=False)
    return _session_summary(session)


@sessions_api.post('/{session_id}/settle')
async def settle_session_route(
    session_id: str,
    ctx: AuthContext = Depends(get_auth_context),
):
    """Mark one of the caller's chats settled (reversible via /reopen)."""
    session = await _load_mutable_chat(session_id, ctx)
    settle_session(session)
    await session.save(bump_updated_at=False)
    return _session_summary(session)


@sessions_api.post('/{session_id}/reopen')
async def reopen_session_route(
    session_id: str,
    ctx: AuthContext = Depends(get_auth_context),
):
    """Reopen a settled chat so it moves back to active (or pinned) threads."""
    session = await _load_mutable_chat(session_id, ctx)
    reopen_session(session)
    await session.save(bump_updated_at=False)
    return _session_summary(session)


def _turn_starts(chat: list[dict[str, Any]]) -> list[int]:
    """Where each of the person's own text messages sits in the saved chat."""
    from cognitrix.media.documents import DOCUMENT_HISTORY_MARKER

    starts: list[int] = []
    for index, message in enumerate(chat):
        if (
            str(message.get('role', '')).lower() == 'user'
            and message.get('type') == 'text'
            and str(message.get('content') or '').strip()
            and not str(message.get('content') or '').startswith(DOCUMENT_HISTORY_MARKER)
        ):
            starts.append(index)
    return starts


@sessions_api.post('/{session_id}/branch', dependencies=[Depends(jwt_only)])
async def branch_session(
    session_id: str,
    body: SessionBranch,
    ctx: AuthContext = Depends(get_auth_context),
):
    """A new chat that starts as a copy of this one up to the end of one
    answer, so another direction can be tried without losing this chat."""
    _, session = await _load_authorized_session(session_id, ctx)
    if (session.task_id or session.run_id or session.team_id or getattr(session, 'group_chat', False)
            or getattr(session, 'incognito', False) or not session.agent_id):
        raise HTTPException(status_code=422, detail="This kind of chat can't be branched.")
    chat = list(session.chat or [])
    starts = _turn_starts(chat)
    if body.turn >= len(starts):
        raise HTTPException(status_code=404, detail='That message is no longer in this chat.')
    first = chat[starts[body.turn]]
    if body.expected is not None and not body.expected.strip().startswith(str(first.get('content') or '').strip()):
        raise HTTPException(status_code=404, detail='That message is no longer in this chat.')
    end = starts[body.turn + 1] if body.turn + 1 < len(starts) else len(chat)
    if end == len(chat) and _chat_is_running(ctx, session_id):
        raise HTTPException(status_code=409, detail='This chat is still working. Branch once it finishes.')
    import copy

    name = ((getattr(session, 'title', None) or '').strip() or (getattr(session, 'auto_title', None) or '').strip()
            or _session_title(chat))
    user_id = principal_key(ctx.user)
    agent_id = str(session.agent_id)
    branch = Session(
        agent_id=agent_id,
        user_id=user_id,
        chat=copy.deepcopy(chat[:end]),
        folders=copy.deepcopy(session.folders),
        loaded_tools=list(session.loaded_tools or []) or None,
        run_in_sandbox=session.run_in_sandbox,
        computer=session.computer,
        project_id=session.project_id,
        project_team=getattr(session, 'project_team', None),
        title=f'{name[:150]} (branch)' if name else None,
    )
    await _settle_mutation(branch.save())
    try:
        await claim_new(str(branch.id), user_id, agent_id)
    except OwnershipConflict as error:
        await Session.delete_many({'id': str(branch.id)})
        _raise_ownership_error(error)
    try:
        if await _copy_branch_images(branch, session_id, user_id, agent_id):
            await _settle_mutation(branch.save())
    except Exception:
        logger.warning('Could not copy the images into the branched chat', exc_info=True)
    return {**_session_summary(branch), 'agent_id': agent_id, 'branched_from': session_id}


def _image_refs(node: Any, found: list[dict[str, Any]]) -> None:
    if isinstance(node, dict):
        if isinstance(node.get('id'), str) and str(node.get('mime_type') or '').startswith('image/'):
            found.append(node)
        for value in node.values():
            _image_refs(value, found)
    elif isinstance(node, list):
        for value in node:
            _image_refs(value, found)


def _swap_ids(node: Any, ids: dict[str, str]) -> Any:
    if isinstance(node, str):
        for old, new in ids.items():
            if old in node:
                node = node.replace(old, new)
        return node
    if isinstance(node, dict):
        return {key: _swap_ids(value, ids) for key, value in node.items()}
    if isinstance(node, list):
        return [_swap_ids(value, ids) for value in node]
    return node


async def _copy_branch_images(branch: Session, source_id: str, user_id: str, agent_id: str) -> bool:
    """Give a branched chat its own copies of the images in its history.

    Images belong to one chat: the branch could not edit the first chat's
    images, and deleting the first chat would take them away. An image that
    can't be copied keeps its old reference. True when the history changed."""
    from cognitrix.media.service import media_assets
    from cognitrix.media.types import MediaOwnership

    refs: list[dict[str, Any]] = []
    _image_refs(branch.chat, refs)
    if not refs:
        return False
    theirs = MediaOwnership(session_id=str(source_id), user_id=user_id, agent_id=agent_id)
    mine = MediaOwnership(session_id=str(branch.id), user_id=user_id, agent_id=agent_id)
    ids: dict[str, str] = {}
    for item in refs:
        old = item['id']
        if old in ids:
            continue
        try:
            image = await media_assets.resolve_image(old, theirs)
            copy = await media_assets._store_image(
                image.data, origin=str(item.get('origin') or 'generated'), ownership=mine,
                filename=item.get('filename'), metadata={'filename': item.get('filename')},
            )
        except Exception:
            logger.warning('Image %s was not copied into the branch', old, exc_info=True)
            continue
        ids[old] = str(copy.id)
    if not ids:
        return False
    branch.chat = _swap_ids(branch.chat, ids)
    return True


class SessionPlaybook(BaseModel):
    model_config = ConfigDict(extra='forbid')

    name: str = Field(default='', max_length=64)


@sessions_api.post('/{session_id}/playbook', dependencies=[Depends(jwt_only)])
async def save_playbook(
    session_id: str,
    body: SessionPlaybook,
    ctx: AuthContext = Depends(get_auth_context),
):
    """Save how this chat got its job done as a playbook: one of the person's
    own skills, run again with /its-name (skills/playbooks.py)."""
    from cognitrix import usage
    from cognitrix.agents import Agent
    from cognitrix.skills import personal, playbooks

    _, session = await _load_authorized_session(session_id, ctx)
    if getattr(session, 'incognito', False):
        raise HTTPException(status_code=422, detail="A private chat can't be saved as a playbook.")
    if _chat_is_running(ctx, session_id):
        raise HTTPException(status_code=409, detail='This chat is still working. Save it once it finishes.')
    user_id = principal_key(ctx.user)
    agent = await Agent.get(session.agent_id) if session.agent_id else None
    llm = None
    if agent is not None:
        from cognitrix.sessions.side_questions import _load_llm

        llm = _load_llm(agent)
    token = usage.set_owner(user_id, str(getattr(agent, 'id', '') or ''))
    try:
        row = await playbooks.from_chat(user_id, session, llm, name=body.name,
                                        author=str(getattr(agent, 'name', '') or ''))
    except playbooks.PlaybookError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        usage.reset_owner(token)
    return personal.public(row)


@sessions_api.post('/{session_id}/rewind', dependencies=[Depends(jwt_only)])
async def rewind_session(
    session_id: str,
    body: SessionRewind,
    ctx: AuthContext = Depends(get_auth_context),
):
    """Drop one of the person's messages and everything after it, so it can
    be sent again (regenerate) or reworded (edit). Returns the dropped text."""
    _, session = await _load_authorized_session(session_id, ctx)
    if session.task_id or session.run_id:
        raise _not_found()
    if _chat_is_running(ctx, session_id):
        raise HTTPException(status_code=409, detail='This chat is still working. Stop it first.')
    from cognitrix.media.documents import DOCUMENT_HISTORY_MARKER

    chat = list(session.chat or [])

    def is_user(message) -> bool:
        return str(message.get('role', '')).lower() == 'user'

    def is_upload_note(message) -> bool:
        # Bookkeeping the app adds after a turn with uploads; not a message
        # the person typed, so it is not a turn of its own.
        return (
            is_user(message)
            and (message.get('type') != 'text'
                 or str(message.get('content') or '').startswith(DOCUMENT_HISTORY_MARKER))
        )

    seen = -1
    for index, message in enumerate(chat):
        if (
            is_user(message)
            and message.get('type') == 'text'
            and str(message.get('content') or '').strip()
            and not is_upload_note(message)
        ):
            seen += 1
            if seen == body.turn:
                text = str(message['content'])
                if body.expected is not None and not body.expected.strip().startswith(text.strip()):
                    break
                if body.keep:
                    end = index + 1
                    while end < len(chat) and is_upload_note(chat[end]):
                        end += 1
                    kept = {**message, 'resume': True}
                    if body.text is not None and body.text.strip():
                        kept['content'] = body.text.strip()
                    session.chat = [*chat[:index], kept, *chat[index + 1:end]]
                    await session.save()
                    return {'message': str(kept['content']), 'message_count': len(session.chat)}
                # Dropping the turn would drop its uploads, and the resend
                # would not carry them.
                if index + 1 < len(chat) and is_upload_note(chat[index + 1]):
                    raise HTTPException(
                        status_code=409,
                        detail='This message has attachments. Ask again with keep to hold on to them.',
                    )
                session.chat = chat[:index]
                await session.save()
                return {'message': text, 'message_count': len(session.chat)}
    raise HTTPException(status_code=404, detail='That message is no longer in this chat.')


@sessions_api.get('/{session_id}')
async def get_session(
    session_id: str,
    ctx: AuthContext = Depends(get_auth_context),
):
    _, session = await _load_authorized_session(session_id, ctx)
    return session_json(session)


async def _begin_owned_lifecycle(
    session_id: str,
    ctx: AuthContext,
    operation: str,
) -> tuple[LifecycleToken, Session | None, bool]:
    binding = await _binding_for_context(session_id, ctx, active=False)
    desired_state = (
        OwnershipState.CLEARING if operation == 'clear'
        else OwnershipState.DELETING
    )
    try:
        if binding.state == OwnershipState.ACTIVE:
            session = await Session.get(session_id)
            if session is None or str(session.agent_id or '') != binding.agent_id:
                raise _not_found()
            if operation == 'clear':
                token = await begin_clear(
                    session_id,
                    binding.user_id,
                    binding.agent_id,
                )
            else:
                token = await begin_delete(
                    session_id,
                    binding.user_id,
                    binding.agent_id,
                )
            resumed = False
        elif binding.state == desired_state:
            token = await resume_lifecycle(
                session_id,
                binding.user_id,
                binding.agent_id,
                desired_state,
            )
            session = await Session.get(session_id)
            if operation == 'clear' and (
                session is None or str(session.agent_id or '') != binding.agent_id
            ):
                raise OwnershipConflict('Clearing session row is unavailable')
            resumed = True
        else:
            raise OwnershipConflict('Session is in a different lifecycle state')
    except (OwnershipNotFound, OwnershipConflict) as error:
        _raise_ownership_error(error)
    return token, session, resumed


async def _cleanup_for_token(token: LifecycleToken) -> None:
    await cleanup_owned_session_resources(
        session_id=token.session_id,
        user_id=token.user_id,
        agent_id=token.agent_id,
        generation=token.generation,
    )


@sessions_api.delete('/{session_id}')
async def delete_session(
    session_id: str,
    ctx: AuthContext = Depends(get_auth_context),
):
    await _delete_owned(session_id, ctx)
    return JSONResponse({'message': 'Session deleted successfully'})


INCOGNITO_MAX_AGE = timedelta(hours=24)


async def _sweep_incognito(ctx: AuthContext, rows) -> None:
    """Delete this person's incognito chats left for more than a day (the
    browser normally deletes one as soon as the person leaves it). ``rows``
    are their chat-index rows."""
    cutoff = utc_now() - INCOGNITO_MAX_AGE
    for row in rows:
        if not row.incognito:
            continue
        updated = parse_utc(row.changed) if row.changed else None
        if updated is not None and updated > cutoff:
            continue
        try:
            await _delete_owned(row.session_id, ctx)
        except Exception:
            logger.debug('Could not delete old incognito chat %s', row.session_id, exc_info=True)


async def _delete_owned(session_id: str, ctx: AuthContext) -> None:
    token, _, resumed = await _begin_owned_lifecycle(session_id, ctx, 'delete')
    try:
        await _cleanup_for_token(token)
        deleted = await Session.delete_many({'id': session_id})
        if deleted != 1 and not (resumed and deleted == 0):
            raise OwnershipConflict('Session changed concurrently')
        try:
            from cognitrix.sessions.side_questions import SideQuestion

            await SideQuestion.delete_many({'session_id': session_id})
        except Exception:
            logger.debug('Could not delete side questions for %s', session_id, exc_info=True)
        try:
            await _clear_card_states_for_session(session_id)
        except Exception:
            logger.debug('Could not delete card states for %s', session_id, exc_info=True)
        # The binding is the last row deleted, after exact resource cleanup and
        # Session deletion both succeeded.
        await finish_delete(token)
        try:
            from cognitrix.sessions.sharing import drop_shares

            await drop_shares(session_id)
        except Exception:
            logger.debug('Could not drop shares of chat %s', session_id, exc_info=True)
    except Exception as error:
        if isinstance(error, (OwnershipNotFound, OwnershipConflict)):
            _raise_ownership_error(error)
        # Once the durable lifecycle state is visible, cleanup may have made
        # partial progress. Keep DELETING for exact idempotent recovery.
        raise


async def _session_stream(request: Request, ctx: AuthContext, binding, *, create: bool):
    """The event stream a session's chat actions go through.

    `cognitrix --ui web` with an agent adds its own manager to every request
    (cli/ui.py). Servers started without one (the desktop engine, a first
    run before the assistant is set up) use a stream per user, agent and
    session, as the agent chat routes do (utils/sse.get_sse_manager).
    """
    manager = getattr(request.state, 'sse_manager', None)
    if manager is not None:
        return manager
    from cognitrix.agents import Agent
    from cognitrix.utils.sse import SSEManagerCapacityError, get_sse_manager

    agent = await Agent.find_one({'id': binding.agent_id})
    if agent is None:
        raise _not_found()
    try:
        manager = get_sse_manager(
            principal_key(ctx.user), binding.agent_id, agent,
            stream_id=f'session:{binding.session_id}', create=create,
        )
    except SSEManagerCapacityError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if manager is None:
        raise HTTPException(status_code=409, detail='Connect to the event stream before sending a message')
    return manager


async def _authorize_chat_read(session_id: str, ctx: AuthContext) -> str:
    """Authorize a paginated transcript read using only metadata columns so
    inline ``sessions.chat`` is never loaded on the hot path."""
    try:
        binding = await require_active_owned(session_id, principal_key(ctx.user), None)
    except OwnershipConflict as error:
        _raise_ownership_error(error)
    except OwnershipNotFound:
        existing_binding = await SessionOwnership.find_one({'session_id': session_id})
        if existing_binding is not None:
            raise _not_found()
        rows = await Session.find_columns({'id': session_id}, columns=('id', 'agent_id', 'run_id'), sort=())
        if not rows or not rows[0].get('run_id'):
            raise _not_found()
        await _authorized_run(str(rows[0]['run_id']), ctx)
        return str(rows[0]['id'])
    if not ctx.agent_allowed(binding.agent_id):
        raise HTTPException(
            status_code=403,
            detail='API key not allowed for this session agent',
        )
    rows = await Session.find_columns({'id': session_id}, columns=('id', 'agent_id'), sort=())
    if not rows or str(rows[0].get('agent_id') or '') != binding.agent_id:
        raise _not_found()
    return str(rows[0]['id'])


# Browser-session plumbing rejects API keys, but still consumes the same cached
# AuthContext so authorization is resolved once per request.
@sessions_api.get('/{session_id}/events', dependencies=[Depends(jwt_only)])
async def sse_endpoint(
    request: Request,
    session_id: str,
    ctx: AuthContext = Depends(get_auth_context),
):
    binding, _ = await _load_authorized_session(session_id, ctx, hydrate_chat=False)
    manager = await _session_stream(request, ctx, binding, create=True)
    return await manager.sse_endpoint(request)


@sessions_api.post('/{session_id}/chat', dependencies=[Depends(jwt_only)])
async def chat_endpoint(
    request: Request,
    session_id: str,
    ctx: AuthContext = Depends(get_auth_context),
):
    binding, _ = await _load_authorized_session(session_id, ctx, hydrate_chat=False)
    data = await request.json()
    try:
        message = json.loads(data['message'])
    except (KeyError, TypeError, json.JSONDecodeError):
        raise HTTPException(status_code=400, detail='Invalid chat action') from None
    if not isinstance(message, dict):
        raise HTTPException(status_code=400, detail='Invalid chat action')
    supplied_session = message.get('session_id')
    supplied_agent = message.get('agent_id')
    if (
        supplied_session is not None
        and str(supplied_session) != binding.session_id
    ) or (
        supplied_agent is not None
        and str(supplied_agent) != binding.agent_id
    ):
        # Do not reveal whether the spoofed target exists.
        raise _not_found()
    message['session_id'] = binding.session_id
    message['agent_id'] = binding.agent_id
    from cognitrix.app_control.active_view import sanitize_active_view

    raw_active_view = data.get('active_view') if 'active_view' in data else message.get('active_view')
    clean_active_view = sanitize_active_view(raw_active_view)
    if clean_active_view is not None:
        message['active_view'] = clean_active_view
    else:
        message.pop('active_view', None)
    manager = await _session_stream(request, ctx, binding, create=False)
    await manager.action_queue.put(message)
    return {'status': 'Message sent'}


@sessions_api.get('/{session_id}/chat')
async def get_chat(
    session_id: str,
    ctx: AuthContext = Depends(get_auth_context),
    limit: Annotated[int | None, Query(ge=1, le=500)] = None,
    before: Annotated[int | None, Query(ge=0)] = None,
):
    if limit is None:
        _, session = await _load_authorized_session(session_id, ctx)
        return JSONResponse(session.chat)
    if isinstance(limit, bool) or limit < 1 or limit > 500:
        raise HTTPException(status_code=422, detail='limit must be between 1 and 500')
    if before is not None and (isinstance(before, bool) or before < 0):
        raise HTTPException(status_code=422, detail='before must be >= 0')
    from cognitrix.sessions import messages as session_messages

    sid = await _authorize_chat_read(session_id, ctx)

    async def _load_legacy_inline_chat() -> list[dict[str, Any]] | None:
        rows = await Session.find_columns({'id': sid}, columns=('chat',), sort=())
        if not rows:
            return None
        raw = rows[0].get('chat')
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                return None
        return raw if isinstance(raw, list) and raw else None

    page = await session_messages.paginate_messages(
        sid,
        limit=limit,
        before=before,
        fallback_loader=_load_legacy_inline_chat,
    )
    return JSONResponse(page)


@sessions_api.get('/{session_id}/model')
async def get_chat_model(
    session_id: str,
    ctx: AuthContext = Depends(get_auth_context),
):
    """The chat's model for the chat box picker: {provider, model} when it
    isn't the agent's own, {} when it is, null when the chat never set one
    (the browser's remembered pick stands)."""
    _, session = await _load_authorized_session(session_id, ctx, hydrate_chat=False)
    value = getattr(session, 'chat_model', None)
    if not isinstance(value, dict):
        return JSONResponse({'chat_model': None})
    if not value.get('provider') or not value.get('model'):
        return JSONResponse({'chat_model': {}})
    return JSONResponse({'chat_model': {'provider': str(value['provider']), 'model': str(value['model'])}})


@sessions_api.get('/{session_id}/usage')
async def get_chat_usage(
    session_id: str,
    ctx: AuthContext = Depends(get_auth_context),
):
    """Tokens this chat used, its last reply, and how full the context is."""
    from cognitrix.agents import Agent
    from cognitrix.usage import chat as chat_usage

    _, session = await _load_authorized_session(session_id, ctx)
    llm = None
    if session.agent_id:
        try:
            agent = await Agent.find_one({'id': str(session.agent_id)})
            llm = getattr(agent, 'llm', None) if agent else None
        except Exception:
            logger.debug('Agent for chat usage not found', exc_info=True)
    return JSONResponse(await chat_usage.report(session, llm))


@sessions_api.get('/{session_id}/helpers')
async def get_chat_helpers(
    session_id: str,
    ctx: AuthContext = Depends(get_auth_context),
):
    """Helpers this chat handed work to (Delegate, Call Agent handoff, Start
    Chat): their chats, newest first, and which are still working. Swarm
    workers are left out: the Swarm card shows them."""
    from cognitrix.session_ownership import OwnershipState
    from cognitrix.sessions import index as chat_index
    from cognitrix.sessions import runs as chat_runs

    await _load_authorized_session(session_id, ctx, hydrate_chat=False)
    user_id = principal_key(ctx.user)
    run_key = str(getattr(ctx.user, 'id', None) or getattr(ctx.user, 'email', 'anon'))
    # The chat index (one small row per chat), not the sessions: see all_chats.
    bindings = {
        binding.session_id: binding
        for binding in await SessionOwnership.find({'user_id': user_id})
        if binding.state == OwnershipState.ACTIVE
    }
    helpers = []
    for row in await chat_index.rows_for(user_id, sorted(bindings)):
        started = row.started_by or {}
        if str(started.get('session_id') or '') != str(session_id) or started.get('swarm_id'):
            continue
        binding = bindings.get(row.session_id)
        if binding is None or not ctx.agent_allowed(binding.agent_id):
            continue
        run = chat_runs.get_run(run_key, row.session_id)
        helpers.append({
            'id': row.session_id,
            'title': row.custom_title or row.title,
            'agent_id': row.agent_id or str(binding.agent_id or ''),
            'started_at': row.started,
            'updated_at': row.changed,
            'running': bool(run is not None and run.running),
        })
    helpers.sort(
        key=lambda h: parse_chat_timestamp(h.get('started_at')) or timestamp_sort_key(h.get('updated_at')),
        reverse=True,
    )
    helpers = helpers[:50]
    from cognitrix.agents import Agent

    names: dict[str, str] = {}
    for helper in helpers:
        agent_id = helper['agent_id']
        if agent_id and agent_id not in names:
            try:
                agent = await Agent.get(agent_id)
            except Exception:
                agent = None
            names[agent_id] = str(getattr(agent, 'name', '') or '') if agent is not None else ''
        helper['agent_name'] = names.get(agent_id, '')
    return {'helpers': helpers}


@sessions_api.get('/{session_id}/changes')
async def get_chat_changes(
    session_id: str,
    ctx: AuthContext = Depends(get_auth_context),
):
    """Files this chat's agent changed, as diffs, grouped by where they live
    (this computer, a paired PC, or the sandbox copy of a chat folder)."""
    from cognitrix.file_changes import service as changes

    _, session = await _load_authorized_session(session_id, ctx)
    return JSONResponse(await changes.chat_changes(session))


class ChangeActionBody(BaseModel):
    model_config = ConfigDict(extra='forbid')

    action: str = Field(pattern='^(accept|unaccept|reject)$')
    source: str = Field(min_length=1, max_length=300)
    path: str | None = Field(default=None, max_length=4000)
    """A file; empty with reject means every file of the source."""
    hunk: str | None = Field(default=None, max_length=64)
    """One part of the file; empty means the whole file."""


@sessions_api.post('/{session_id}/changes')
async def act_on_chat_changes(
    session_id: str,
    body: ChangeActionBody,
    ctx: AuthContext = Depends(get_auth_context),
):
    """Accept a change (a hunk, a file, or with no file every file of the
    source), take that back, or put a
    change back as it was ("reject"). Answers with the changes as they are now."""
    from cognitrix.file_changes import service as changes

    _, session = await _load_authorized_session(session_id, ctx)
    if body.action == 'reject' and ctx.api_key is not None:
        raise HTTPException(status_code=403, detail='Only you can put changes back, not an API key.')
    if body.action == 'unaccept' and not body.path:
        raise HTTPException(status_code=400, detail='Pick a file.')
    try:
        if body.action == 'reject':
            await changes.reject(session, body.source, body.path, body.hunk)
        else:
            await changes.accept(session, body.source, body.path, body.hunk, on=body.action == 'accept')
    except changes.ChangeError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from None
    return JSONResponse(await changes.chat_changes(session))


@sessions_api.get('/{session_id}/pending')
async def get_pending_messages(
    session_id: str,
    ctx: AuthContext = Depends(get_auth_context),
):
    """Messages sent while the last turn ran that it never read."""
    _, session = await _load_authorized_session(session_id, ctx, hydrate_chat=False)
    return JSONResponse({'messages': session.pending_messages or []})


class SideQuestionBody(BaseModel):
    question: str = Field(min_length=1, max_length=2000)


_side_recent: dict[str, list[float]] = {}
SIDE_QUESTIONS_PER_MINUTE = 20


def _side_rate(user_key: str) -> None:
    import time

    now = time.monotonic()
    recent = [t for t in _side_recent.get(user_key, []) if now - t < 60]
    if len(recent) >= SIDE_QUESTIONS_PER_MINUTE:
        raise HTTPException(status_code=429, detail='Too many side questions. Wait a minute and try again.')
    recent.append(now)
    _side_recent[user_key] = recent


@sessions_api.get('/{session_id}/side-questions')
async def list_side_questions(session_id: str, ctx: AuthContext = Depends(get_auth_context)):
    """Questions asked beside this chat, oldest first. They are not part of the chat."""
    from cognitrix.sessions import side_questions

    _, session = await _load_authorized_session(session_id, ctx, hydrate_chat=False)
    rows = await side_questions.list_for(str(session.id), principal_key(ctx.user))
    return {'questions': [side_questions.as_dict(r) for r in rows]}


@sessions_api.post('/{session_id}/side-questions', dependencies=[Depends(jwt_only)])
async def ask_side_question(
    session_id: str,
    body: SideQuestionBody,
    ctx: AuthContext = Depends(get_auth_context),
):
    """Answer a quick question about this chat without steering, stopping or
    adding to it. While a turn runs, its progress so far is part of the context."""
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.sessions import side_questions

    _, session = await _load_authorized_session(session_id, ctx)
    user_key = principal_key(ctx.user)
    _side_rate(user_key)
    agent = await session.agent
    if agent is None:
        raise HTTPException(status_code=409, detail='This chat has no agent to answer.')
    run_key = str(getattr(ctx.user, 'id', None) or getattr(ctx.user, 'email', 'anon'))
    run = chat_runs.get_run(run_key, session_id)
    events = list(run.events) if run is not None and run.running else None
    row = await side_questions.ask(
        session=session, agent=agent, user_id=user_key, question=body.question,
        run_events=events, save=not bool(getattr(session, 'incognito', False)),
    )
    return side_questions.as_dict(row)


@sessions_api.delete('/{session_id}/side-questions')
async def clear_side_questions(session_id: str, ctx: AuthContext = Depends(get_auth_context)):
    from cognitrix.sessions import side_questions

    _, session = await _load_authorized_session(session_id, ctx, hydrate_chat=False)
    removed = await side_questions.clear_for(str(session.id), principal_key(ctx.user))
    return {'removed': removed}


_CARD_ID_RE = re.compile(r'^[A-Za-z0-9_.:-]{1,128}$')
_CARD_STATE_MAX_KEYS = 64
_CARD_STATE_MAX_DEPTH = 3
_CARD_STATE_MAX_BYTES = 32_768
_CARD_STATE_MAX_NODES = 2_000
_CARD_STATE_MAX_PER_SESSION = 256
_CARD_STATE_BLOCKED_KEYS = frozenset({'__proto__', 'constructor', 'prototype'})
_CARD_STATE_INDEX = 'ux_card_states_session_card'
_CARD_STATE_ENSURED_DBS: weakref.WeakSet[Any] = weakref.WeakSet()
_CARD_STATE_ENSURE_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _in_transaction(db: Any) -> bool:
    current_tx = getattr(db, '_current_tx', None)
    return bool(callable(current_tx) and current_tx() is not None)


class CardStatePatch(BaseModel):
    model_config = ConfigDict(extra='forbid')

    state: dict[str, Any]


async def _ensure_card_state_table() -> bool:
    """Ensure ``card_states`` table and ``(session_id, card_id)`` unique index exist."""
    try:
        database = CardState._db()
    except Exception:
        return False
    if database is None:
        return False
    try:
        if database in _CARD_STATE_ENSURED_DBS:
            return True
    except TypeError:
        pass
    loop = asyncio.get_running_loop()
    lock = _CARD_STATE_ENSURE_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _CARD_STATE_ENSURE_LOCKS[loop] = lock
    async with lock:
        try:
            database = CardState._db()
        except Exception:
            return False
        if database is None:
            return False
        try:
            if database in _CARD_STATE_ENSURED_DBS:
                return True
        except TypeError:
            pass
        try:
            await CardState.create_table_async()
            dbms = getattr(database, 'dbms', '')
            if dbms in ('sqlite', 'postgresql', 'mongodb'):
                await database.create_index(
                    CardState.table_name(),
                    ['session_id', 'card_id'],
                    unique=True,
                    name=_CARD_STATE_INDEX,
                )
            elif dbms == 'mysql':
                from cognitrix.config import _create_mysql_index

                await _create_mysql_index(database, CardState, _CARD_STATE_INDEX, ('session_id', 'card_id'), True)
        except Exception:
            logger.debug('Could not ensure card_states table/index', exc_info=True)
            return False
        if not _in_transaction(database):
            try:
                _CARD_STATE_ENSURED_DBS.add(database)
            except TypeError:
                pass
        return True


async def _clear_card_states_for_session(session_id: str) -> None:
    if not await _ensure_card_state_table():
        return
    await CardState.delete_many({'session_id': str(session_id)})


def _validate_card_id(card_id: str) -> str:
    if (
        not isinstance(card_id, str)
        or not _CARD_ID_RE.fullmatch(card_id)
        or card_id in _CARD_STATE_BLOCKED_KEYS
        or card_id.startswith('__')
    ):
        raise HTTPException(
            status_code=422,
            detail='card_id must match ^[A-Za-z0-9_.:-]{1,128}$ and must not be a reserved key',
        )
    return card_id


def _validate_card_state_node(value: Any, depth: int, visited: list[int] | None = None) -> None:
    if visited is None:
        visited = [0]
    visited[0] += 1
    if visited[0] > _CARD_STATE_MAX_NODES:
        raise HTTPException(
            status_code=422,
            detail=f'Card state exceeds maximum of {_CARD_STATE_MAX_NODES} values',
        )
    if value is None or isinstance(value, (bool, int, str)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise HTTPException(status_code=422, detail='Card state numbers must be finite')
        return
    if isinstance(value, dict):
        if depth > _CARD_STATE_MAX_DEPTH:
            raise HTTPException(
                status_code=422,
                detail=f'Card state exceeds maximum nesting depth of {_CARD_STATE_MAX_DEPTH}',
            )
        if len(value) > _CARD_STATE_MAX_KEYS:
            raise HTTPException(
                status_code=422,
                detail=f'Card state may contain at most {_CARD_STATE_MAX_KEYS} keys',
            )
        for key, item in value.items():
            if not isinstance(key, str) or not key:
                raise HTTPException(status_code=422, detail='Card state keys must be non-empty strings')
            if key in _CARD_STATE_BLOCKED_KEYS or key.startswith('__'):
                raise HTTPException(status_code=422, detail=f'Forbidden card state key: {key}')
            _validate_card_state_node(item, depth + 1, visited)
        return
    if isinstance(value, list):
        if depth > _CARD_STATE_MAX_DEPTH:
            raise HTTPException(
                status_code=422,
                detail=f'Card state exceeds maximum nesting depth of {_CARD_STATE_MAX_DEPTH}',
            )
        for item in value:
            _validate_card_state_node(item, depth + 1, visited)
        return
    raise HTTPException(status_code=422, detail='Card state must contain only JSON-compatible values')


def _validate_card_state(state: Any) -> dict[str, Any]:
    if not isinstance(state, dict):
        raise HTTPException(status_code=422, detail='state must be a JSON object')
    _validate_card_state_node(state, 1, [0])
    try:
        serialized = json.dumps(state, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode('utf-8')
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f'Card state is not valid JSON: {exc}') from None
    if len(serialized) > _CARD_STATE_MAX_BYTES:
        raise HTTPException(
            status_code=422,
            detail=f'Card state exceeds maximum size of {_CARD_STATE_MAX_BYTES} bytes',
        )
    return json.loads(serialized.decode('utf-8'))


@sessions_api.get('/{session_id}/cards/state', dependencies=[Depends(jwt_only)])
async def get_card_states(
    session_id: str,
    ctx: AuthContext = Depends(get_auth_context),
):
    """Return persisted interactive card state snapshots for an owned session."""
    _, session = await _load_authorized_session(session_id, ctx, hydrate_chat=False)
    if not await _ensure_card_state_table():
        raise HTTPException(status_code=503, detail='Card state storage unavailable')
    rows = await CardState.find({'session_id': str(session.id)}) or []
    states: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.card_id:
            states[str(row.card_id)] = dict(row.state) if isinstance(row.state, dict) else {}
    return {'states': states}


@sessions_api.patch('/{session_id}/cards/{card_id}/state', dependencies=[Depends(jwt_only)])
async def patch_card_state(
    session_id: str,
    card_id: str,
    body: CardStatePatch,
    ctx: AuthContext = Depends(get_auth_context),
):
    """Persist an interactive card state snapshot for an owned session."""
    clean_card_id = _validate_card_id(card_id)
    clean_state = _validate_card_state(body.state)
    _, session = await _load_authorized_session(session_id, ctx, hydrate_chat=False)
    if not await _ensure_card_state_table():
        raise HTTPException(status_code=503, detail='Card state storage unavailable')

    sid = str(session.id)
    if not clean_state:
        await CardState.delete_many({'session_id': sid, 'card_id': clean_card_id})
        return {'ok': True, 'card_id': clean_card_id, 'state': {}}

    user_id = principal_key(ctx.user)
    now_iso = datetime.now(UTC).isoformat().replace('+00:00', 'Z')

    existing = await CardState.find_one({'session_id': sid, 'card_id': clean_card_id})
    if existing is not None:
        existing.state = clean_state
        existing.user_id = user_id
        existing.updated_at = now_iso
        await existing.save()
        saved = dict(existing.state)
    else:
        existing_rows = await CardState.find({'session_id': sid}) or []
        if len(existing_rows) >= _CARD_STATE_MAX_PER_SESSION:
            raise HTTPException(
                status_code=422,
                detail=f'Session reached maximum of {_CARD_STATE_MAX_PER_SESSION} persisted card states',
            )
        row = CardState(
            session_id=sid,
            card_id=clean_card_id,
            user_id=user_id,
            state=clean_state,
            updated_at=now_iso,
        )
        try:
            await row.save()
            saved = dict(row.state)
        except Exception:
            # Handle concurrent first-insert race on (session_id, card_id).
            raced = await CardState.find_one({'session_id': sid, 'card_id': clean_card_id})
            if raced is None:
                raise
            raced.state = clean_state
            raced.user_id = user_id
            raced.updated_at = now_iso
            await raced.save()
            saved = dict(raced.state)

    return {'ok': True, 'card_id': clean_card_id, 'state': saved}


@sessions_api.delete('/{session_id}/chat')
async def delete_chat(
    session_id: str,
    ctx: AuthContext = Depends(get_auth_context),
):
    token, session, _ = await _begin_owned_lifecycle(session_id, ctx, 'clear')
    assert session is not None
    try:
        session.chat = []
        await session.save()
        try:
            await _clear_card_states_for_session(session_id)
        except Exception:
            logger.debug('Could not clear card states for %s', session_id, exc_info=True)
        await _cleanup_for_token(token)
        await finish_clear(token)
    except Exception as error:
        if isinstance(error, (OwnershipNotFound, OwnershipConflict)):
            _raise_ownership_error(error)
        # Do not reactivate after cleanup might have partially succeeded.
        # A retry resumes this exact CLEARING token.
        raise
    return JSONResponse({'message': 'Chat deleted successfully'})


# List endpoints are summaries.  Each begins from owned binding ids and only
# then loads the matching Session rows; no global Session.find/all is allowed.
async def _agent_chat_rows(agent_id: str, ctx: AuthContext) -> list[dict[str, Any]]:
    """The caller's own chats with one agent (task runs left out), in the
    shape of _session_summary, from the chat index. Access comes from the
    live ownership bindings, as in all_chats."""
    from cognitrix.session_ownership import OwnershipState
    from cognitrix.sessions import index as chat_index

    user_id = principal_key(ctx.user)
    bindings = {
        binding.session_id: binding
        for binding in await SessionOwnership.find({'user_id': user_id, 'agent_id': str(agent_id)})
        if binding.state == OwnershipState.ACTIVE
    }
    if not bindings:
        return []
    rows = await chat_index.rows_for(user_id, sorted(bindings))
    chats: list[dict[str, Any]] = []
    for row in rows:
        if row.kind != chat_index.KIND_AGENT or row.incognito:
            continue
        binding = bindings.get(row.session_id)
        if binding is None or str(binding.agent_id or '') != str(agent_id):
            continue
        if row.agent_id and row.agent_id != str(agent_id):
            # The session names another agent than its binding: not this list's.
            continue
        if (row.started_by or {}).get('arena_id'):
            continue  # an Arena contender's chat opens from its match
        chats.append({
            'id': row.session_id,
            'title': row.custom_title or row.title,
            'renamed': bool(row.custom_title),
            **group_summary_fields(row),
            'record': row.record,
            'datetime': row.started,
            'updated_at': row.changed,
            'started_at': None,
            'completed_at': None,
            'task_id': None,
            'run_id': None,
            'step_index': None,
            'step_title': None,
            'message_count': row.message_count,
            'started_by': row.started_by,
            'ran_on': chat_index.shown_ran_on(row.ran_on),
        })
    chats.sort(key=lambda c: timestamp_sort_key(c.get('updated_at')), reverse=True)
    return chats


@sessions_api.get('/agents/{agent_id}', name='sessions_by_agent')
async def sessions_by_agent_route(
    agent_id: str,
    exclude_tasks: bool = False,
    ctx: AuthContext = Depends(get_auth_context),
):
    return json_response(await sessions_by_agent(agent_id, exclude_tasks, ctx))


async def sessions_by_agent(agent_id: str, exclude_tasks: bool = False, ctx: AuthContext | None = None):
    if ctx is None:
        raise TypeError('sessions_by_agent needs the caller (ctx)')
    if not ctx.agent_allowed(agent_id):
        raise HTTPException(
            status_code=403,
            detail='API key not allowed for this agent',
        )
    if exclude_tasks:
        # The chat page's list for one agent, read on every switch to that
        # agent and after every turn: read it from the chat index (one small
        # row per chat) instead of loading every session's whole history.
        return await _agent_chat_rows(agent_id, ctx)
    sessions = await _visible_remote_sessions(
        list(await Session.find({'agent_id': agent_id}, hydrate_messages=False)),
        ctx,
        hydrate_chat=False,
    )
    if exclude_tasks:
        sessions = [session for session in sessions if not session.task_id]
    visible = [session for session in sessions if not getattr(session, 'incognito', False)]
    summaries = await _session_summaries(visible)
    summaries.sort(key=lambda c: timestamp_sort_key(c.get('updated_at')), reverse=True)
    return summaries


@sessions_api.get('/teams/{team_id}')
async def sessions_by_team(
    team_id: str,
    ctx: AuthContext = Depends(get_auth_context),
):
    if not ctx.team_allowed(team_id):
        raise HTTPException(
            status_code=403,
            detail='API key not allowed for this team',
        )
    sessions = await _visible_remote_sessions(
        list(await Session.find({'team_id': team_id}, hydrate_messages=False)),
        ctx,
        hydrate_chat=False,
    )
    summaries = await _session_summaries(sessions)
    summaries.sort(key=lambda c: timestamp_sort_key(c.get('updated_at')), reverse=True)
    return summaries


@sessions_api.get('/tasks/{task_id}')
async def sessions_by_task(
    task_id: str,
    ctx: AuthContext = Depends(get_auth_context),
):
    sessions = await _visible_remote_sessions(
        list(await Session.find({'task_id': task_id}, hydrate_messages=False)),
        ctx,
        hydrate_chat=False,
    )
    return await _session_summaries(sessions)


@sessions_api.get('/runs/{run_id}')
async def sessions_by_run(
    run_id: str,
    ctx: AuthContext = Depends(get_auth_context),
):
    # Authorize the immutable run before touching its session mapping.
    await _authorized_run(run_id, ctx)
    rows = list(await Session.find({'run_id': run_id}, hydrate_messages=False))
    if not rows:
        return []
    sessions = await _visible_remote_sessions(rows, ctx, hydrate_chat=False)
    return await _session_summaries(sessions)
