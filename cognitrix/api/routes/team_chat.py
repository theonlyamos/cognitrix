"""Team group chats: the signed-in user talks with all of a team's agents.

A message starts a background run (like a web chat turn, see
``cognitrix.sessions.runs``), so the browser follows it with the existing
``GET /agents/runs/{session_id}/events`` stream and can leave and come back.
Approvals and questions from the agents use the usual ``/agents/approval``
and ``/agents/question`` endpoints.
"""

import asyncio
import logging
import weakref
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from cognitrix.agents import Agent
from cognitrix.agents.access import can_view
from cognitrix.common.security import get_current_user, jwt_only
from cognitrix.session_ownership import principal_key
from cognitrix.sessions import runs as chat_runs
from cognitrix.sessions.base import Session
from cognitrix.sessions.groups import (
    MAX_SNOOZE_MINUTES,
    SnoozePreset,
    apply_thread_group_changes,
    format_utc_iso,
    group_summary_fields,
    reopen_session,
    set_pinned,
    settle_session,
    snooze_session,
    timestamp_sort_key,
    unsnooze_session,
)
from cognitrix.teams import group_chat
from cognitrix.teams.base import Team

logger = logging.getLogger('cognitrix.log')

team_chat_api = APIRouter(prefix='/teams', dependencies=[Depends(jwt_only)])

MAX_MESSAGE_CHARS = 32_000

# Strong refs so running group turns are not garbage-collected.
_TASKS: set[asyncio.Task] = set()
# One send at a time per chat, so two tabs can't both start a turn.
_SEND_LOCKS: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


def _send_lock(session_id: str) -> asyncio.Lock:
    lock = _SEND_LOCKS.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _SEND_LOCKS[session_id] = lock
    return lock


def _owner(user) -> str:
    return principal_key(user)


def _run_key(user) -> str:
    # Same key the /agents run, approval and question endpoints use.
    return str(getattr(user, 'id', None) or getattr(user, 'email', 'anon'))


def _run_agent_id(team_id: str) -> str:
    return f'team:{team_id}'


async def _team_and_members(team_id: str, user) -> tuple[Team, list[Agent]]:
    owner = _owner(user)
    team = await Team.get(team_id)
    if team is None or not can_view(team, owner):
        raise HTTPException(status_code=404, detail='Team not found')
    members: list[Agent] = []
    for agent_id in team.assigned_agents or []:
        agent = await Agent.find_one({'id': agent_id})
        if agent is None:
            continue
        if not can_view(agent, owner):
            raise HTTPException(status_code=403, detail='Not allowed to use this agent')
        members.append(agent)
    return team, members


async def _owned_chat(team_id: str, session_id: str, user) -> Session:
    session = await Session.get(session_id)
    if (
        session is None
        or not session.group_chat
        or str(session.team_id or '') != str(team_id)
        or str(session.user_id or '') != _owner(user)
    ):
        raise HTTPException(status_code=404, detail='Chat not found')
    return session


def _member_json(agent: Agent, team: Team) -> dict[str, Any]:
    return {
        'id': agent.id,
        'name': agent.name,
        'handle': group_chat.handle(agent.name),
        'lead': str(agent.id) == str(team.leader_id or ''),
        'provider': getattr(agent.llm, 'provider', None),
        'model': getattr(agent.llm, 'model', None),
    }


def _chat_summary(
    session: Session,
    run_key: str,
    *,
    updated_override: str | None = None,
) -> dict[str, Any]:
    run = chat_runs.get_run(run_key, str(session.id))
    if updated_override is not None:
        updated = updated_override
    else:
        last = next(
            (e.get('timestamp') for e in reversed(session.chat or []) if isinstance(e, dict) and e.get('timestamp')),
            None,
        )
        updated = (
            format_utc_iso(getattr(session, 'updated_at', None))
            or format_utc_iso(last)
            or format_utc_iso(getattr(session, 'created_at', None))
            or format_utc_iso(getattr(session, 'datetime', None))
        )
    return {
        'id': session.id,
        'title': (getattr(session, 'title', None) or '').strip() or group_chat.chat_title(session.chat or []),
        **group_summary_fields(session),
        'updated_at': updated or None,
        'running': bool(run and run.running),
    }


async def _chat_summary_resolved(session: Session, run_key: str) -> dict[str, Any]:
    from cognitrix.sessions import index as chat_index

    raw_updated, raw_created, has_raw = await chat_index._raw_timestamps(str(session.id))
    updated = chat_index._session_changed(
        session,
        raw_updated_at=raw_updated,
        raw_created_at=raw_created,
        has_raw=has_raw,
    )
    return _chat_summary(session, run_key, updated_override=updated)


@team_chat_api.get('/{team_id}/chats')
async def list_team_chats(team_id: str, user=Depends(get_current_user)):
    from cognitrix.sessions import index as chat_index

    team, members = await _team_and_members(team_id, user)
    rows = await Session.find({'team_id': str(team.id), 'user_id': _owner(user)})
    group_rows = [s for s in rows if s.group_chat]
    raw_stamps = await chat_index._raw_timestamps_many([str(s.id) for s in group_rows])
    run_key = _run_key(user)
    chats = []
    for s in group_rows:
        sid = str(s.id)
        raw_updated, raw_created = raw_stamps.get(sid, (None, None))
        updated = chat_index._session_changed(
            s,
            raw_updated_at=raw_updated,
            raw_created_at=raw_created,
            has_raw=sid in raw_stamps,
        )
        chats.append(_chat_summary(s, run_key, updated_override=updated))
    chats.sort(key=lambda c: timestamp_sort_key(c.get('updated_at')), reverse=True)
    return {
        'team': {'id': team.id, 'name': team.name, 'leader_id': team.leader_id},
        'members': [_member_json(m, team) for m in members],
        'chats': chats,
    }


@team_chat_api.get('/{team_id}/chats/{session_id}')
async def get_team_chat(team_id: str, session_id: str, user=Depends(get_current_user)):
    await _team_and_members(team_id, user)
    session = await _owned_chat(team_id, session_id, user)
    run = chat_runs.get_run(_run_key(user), str(session.id))
    return {
        **(await _chat_summary_resolved(session, _run_key(user))),
        'messages': session.chat or [],
        # While the team is still answering, the page shows the saved history
        # up to this run and replays the run on top of it.
        'run': run.summary() if run is not None and run.running else None,
    }


@team_chat_api.delete('/{team_id}/chats/{session_id}')
async def delete_team_chat(team_id: str, session_id: str, user=Depends(get_current_user)):
    session = await _owned_chat(team_id, session_id, user)
    run = chat_runs.get_run(_run_key(user), str(session.id))
    if run is not None and run.running:
        raise HTTPException(status_code=409, detail='Stop the chat before deleting it')
    await _delete_chat(session, _run_agent_id(team_id))
    return {'status': 'deleted'}


async def _delete_chat(session: Session, team_agent: str) -> None:
    """Delete the chat and, when it has uploads, the files stored with it."""
    from cognitrix import session_ownership as ownerships

    session_id = str(session.id)
    owner = str(session.user_id or '')
    binding = await ownerships.SessionOwnership.find_one({'session_id': session_id})
    if binding is None:
        await Session.delete_many({'id': session_id})
        return
    if binding.user_id != owner or binding.agent_id != team_agent:
        raise HTTPException(status_code=404, detail='Chat not found')
    from cognitrix.api.routes.sessions import cleanup_owned_session_resources

    try:
        if binding.state == ownerships.OwnershipState.ACTIVE:
            token = await ownerships.begin_delete(session_id, owner, team_agent)
        else:
            token = await ownerships.resume_lifecycle(
                session_id, owner, team_agent, ownerships.OwnershipState.DELETING,
            )
    except (ownerships.OwnershipNotFound, ownerships.OwnershipConflict) as exc:
        raise HTTPException(status_code=409, detail='This chat is busy. Try again.') from exc
    await cleanup_owned_session_resources(
        session_id=token.session_id,
        user_id=token.user_id,
        agent_id=token.agent_id,
        generation=token.generation,
    )
    await Session.delete_many({'id': session_id})
    await ownerships.finish_delete(token)


class TeamChatUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')

    title: str | None = Field(default=None, max_length=120)
    pinned: bool | None = None
    archived: bool | None = None
    snoozed_until: str | None = None
    settled: bool | None = None


class TeamChatPin(BaseModel):
    model_config = ConfigDict(extra='forbid')

    pinned: bool = True


class TeamChatSnooze(BaseModel):
    model_config = ConfigDict(extra='forbid')

    preset: SnoozePreset | None = None
    until: str | None = None
    duration_minutes: int | None = Field(default=None, ge=1, le=MAX_SNOOZE_MINUTES)


async def _load_mutable_team_chat(team_id: str, session_id: str, user) -> Session:
    session = await _owned_chat(team_id, session_id, user)
    run = chat_runs.get_run(_run_key(user), str(session.id))
    # A running turn saves its own copy of the chat when it ends and would
    # undo this change.
    if run is not None and run.running:
        raise HTTPException(status_code=409, detail='This chat is still working. Try again when it finishes.')
    return session


@team_chat_api.patch('/{team_id}/chats/{session_id}')
async def update_team_chat(
    team_id: str, session_id: str, body: TeamChatUpdate, user=Depends(get_current_user),
):
    """Rename, pin, snooze, settle or archive one of the caller's group chats."""
    session = await _load_mutable_team_chat(team_id, session_id, user)
    changes = body.model_dump(exclude_unset=True)
    if 'title' in changes:
        session.title = (changes['title'] or '').strip() or None
    try:
        apply_thread_group_changes(session, changes)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await session.save(bump_updated_at=False)
    return await _chat_summary_resolved(session, _run_key(user))


@team_chat_api.post('/{team_id}/chats/{session_id}/pin')
async def pin_team_chat(
    team_id: str, session_id: str, body: TeamChatPin, user=Depends(get_current_user),
):
    """Pin or unpin one of the caller's group chats."""
    session = await _load_mutable_team_chat(team_id, session_id, user)
    set_pinned(session, body.pinned)
    await session.save(bump_updated_at=False)
    return await _chat_summary_resolved(session, _run_key(user))


@team_chat_api.post('/{team_id}/chats/{session_id}/snooze')
async def snooze_team_chat(
    team_id: str, session_id: str, body: TeamChatSnooze, user=Depends(get_current_user),
):
    """Snooze one of the caller's group chats using a preset, duration, or explicit UTC timestamp."""
    session = await _load_mutable_team_chat(team_id, session_id, user)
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
    return await _chat_summary_resolved(session, _run_key(user))


@team_chat_api.delete('/{team_id}/chats/{session_id}/snooze')
async def unsnooze_team_chat(
    team_id: str, session_id: str, user=Depends(get_current_user),
):
    """Clear an active snooze on one of the caller's group chats."""
    session = await _load_mutable_team_chat(team_id, session_id, user)
    unsnooze_session(session)
    await session.save(bump_updated_at=False)
    return await _chat_summary_resolved(session, _run_key(user))


@team_chat_api.post('/{team_id}/chats/{session_id}/settle')
async def settle_team_chat(
    team_id: str, session_id: str, user=Depends(get_current_user),
):
    """Mark one of the caller's group chats settled."""
    session = await _load_mutable_team_chat(team_id, session_id, user)
    settle_session(session)
    await session.save(bump_updated_at=False)
    return await _chat_summary_resolved(session, _run_key(user))


@team_chat_api.post('/{team_id}/chats/{session_id}/reopen')
async def reopen_team_chat(
    team_id: str, session_id: str, user=Depends(get_current_user),
):
    """Reopen a settled group chat."""
    session = await _load_mutable_team_chat(team_id, session_id, user)
    reopen_session(session)
    await session.save(bump_updated_at=False)
    return await _chat_summary_resolved(session, _run_key(user))


@team_chat_api.post('/{team_id}/chats/{session_id}/stop')
async def stop_team_chat(team_id: str, session_id: str, user=Depends(get_current_user)):
    await _owned_chat(team_id, session_id, user)
    if not chat_runs.stop_run(_run_key(user), session_id):
        raise HTTPException(status_code=409, detail='Nothing is running in this chat')
    return {'status': 'stopping'}


class TeamChatMessage(BaseModel):
    message: str = ''
    session_id: str | None = None
    reasoning_effort: str | None = None
    fast_mode: bool | None = None
    service_tier: str | None = None
    action_pacing: str | None = None
    upload_ids: list[str] | None = None


@team_chat_api.post('/{team_id}/chats', status_code=202)
async def send_team_chat(team_id: str, request: Request, user=Depends(get_current_user)):
    """Send a message to the team. JSON, or multipart with a ``payload`` JSON
    part and ``files`` parts (the same shape as a chat with one agent)."""
    from pydantic import ValidationError

    from cognitrix.api.routes.agents import _chat_request_parts
    from cognitrix.media.staging import cleanup_staged_attachments, stage_chunked_uploads, stage_upload_files

    async with _chat_request_parts(request) as (data, upload_files):
        try:
            body = TeamChatMessage(**{k: data.get(k) for k in TeamChatMessage.model_fields if k in data})
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail='Invalid message') from exc
        if upload_files and body.upload_ids:
            raise HTTPException(status_code=400, detail='Do not mix multipart files with streamed upload_ids')
        message = (body.message or '').strip()
        if not message and not upload_files and not body.upload_ids:
            raise HTTPException(status_code=400, detail='message is required')
        if len(message) > MAX_MESSAGE_CHARS:
            raise HTTPException(status_code=400, detail='message is too long')
        team, members = await _team_and_members(team_id, user)
        if not members:
            raise HTTPException(status_code=400, detail='This team has no agents yet')

        run_key = _run_key(user)
        owner_key = _owner(user)
        staged = None
        try:
            if body.session_id:
                lock = _send_lock(str(body.session_id))
                async with lock:
                    session = await _owned_chat(team_id, body.session_id, user)
                    running = chat_runs.get_run(run_key, str(session.id))
                    if running is not None and running.running:
                        raise HTTPException(
                            status_code=409,
                            detail='The team is still answering the last message',
                        )
                    if upload_files:
                        staged = await stage_upload_files(
                            upload_files, user_key=run_key, stream_id=_run_agent_id(team_id),
                        )
                    elif body.upload_ids:
                        staged = await stage_chunked_uploads(
                            body.upload_ids,
                            user_key=run_key,
                            owner_key=owner_key,
                            stream_id=_run_agent_id(team_id),
                        )
                    return await _start_turn(session, team, members, message, run_key, body, staged)
            session = Session(team_id=str(team.id), user_id=owner_key, group_chat=True)
            if upload_files:
                staged = await stage_upload_files(
                    upload_files, user_key=run_key, stream_id=_run_agent_id(team_id),
                )
            elif body.upload_ids:
                staged = await stage_chunked_uploads(
                    body.upload_ids,
                    user_key=run_key,
                    owner_key=owner_key,
                    stream_id=_run_agent_id(team_id),
                )
            return await _start_turn(session, team, members, message, run_key, body, staged)
        except BaseException:
            # The turn never started, so nothing else will remove the upload.
            if staged is not None:
                await cleanup_staged_attachments(staged)
            raise


async def _start_turn(
    session: Session,
    team: Team,
    members: list[Agent],
    message: str,
    run_key: str,
    body: TeamChatMessage,
    staged: Any = None,
) -> dict[str, Any]:
    """Save the user's message and register the run before anything can yield
    to a second send for the same chat (the caller holds its lock)."""
    from cognitrix.api.routes.agents import normalize_action_pacing, normalize_service_tier
    from cognitrix.providers.base import normalize_reasoning_effort

    history_len = len(session.chat or [])
    session.update_history(group_chat.transcript_entry(message))
    # A new message to a group chat marked done reopens it (saved with it).
    reopen_session(session)
    await session.save()

    task: asyncio.Task | None = None

    def stop() -> bool:
        if task is None or task.done():
            return False
        task.cancel()
        return True

    run = chat_runs.start_run(
        run_key,
        _run_agent_id(str(team.id)),
        str(session.id),
        prompt=message,
        history_len=history_len,
        stop=stop,
    )
    from cognitrix.common import push_alerts

    run.on_finish.append(push_alerts.reply_hook(
        getattr(team, 'name', '') or '', push_alerts.chat_href(str(session.id), str(team.id))))
    task = asyncio.create_task(_run_turn(
        session, team, members, message,
        run=run,
        run_key=run_key,
        effort=normalize_reasoning_effort(body.reasoning_effort) or None,
        fast_mode=body.fast_mode if isinstance(body.fast_mode, bool) else None,
        service_tier=normalize_service_tier(body.service_tier) or None,
        action_pacing=normalize_action_pacing(body.action_pacing) or None,
        staged=staged,
    ))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return {'session_id': session.id, 'run_id': run.run_id, 'status': 'running'}


async def _run_turn(
    session: Session,
    team: Team,
    members: list[Agent],
    message: str,
    *,
    run: chat_runs.ChatRun,
    run_key: str,
    effort: str | None,
    fast_mode: bool | None = None,
    service_tier: str | None = None,
    action_pacing: str | None = None,
    staged: Any = None,
) -> None:
    from cognitrix.api.routes.agents import (
        _extract_service_tier,
        _session_service_tier,
        _turn_speed_context,
    )
    from cognitrix.media import MediaOwnership
    from cognitrix.media.context import (
        MediaTurnContext,
        reset_media_turn_context,
        set_media_turn_context,
    )
    from cognitrix.media.staging import cleanup_staged_attachments, rollback_promoted_attachments
    from cognitrix.providers.base import turn_reasoning_effort
    from cognitrix.questions.broker import QuestionTurnContext, question_turn_ctx
    from cognitrix.safety.approval_gate import web_turn_ctx
    from cognitrix.tools.utils import ToolExecutionContext, signed_in_host_process_mode

    session_id = str(session.id)
    last_service_tier: str | None = None

    async def emit(payload: dict[str, Any]) -> None:
        nonlocal last_service_tier
        if isinstance(payload, dict):
            tier = _extract_service_tier(payload)
            if tier:
                last_service_tier = tier
            enriched = {**payload, 'session_id': session_id}
            if tier and not enriched.get('service_tier'):
                enriched['service_tier'] = tier
            run.record(enriched)

    async def run_agent(agent: Agent, scratch: Session, trigger: str, out) -> None:
        nonlocal last_service_tier
        scratch_start = len(getattr(scratch, 'chat', None) or [])
        try:
            await scratch(
                trigger,
                agent,
                interface='web',
                # TeamChat handles ui_block_patch, ui_hydrate, ui_block_fallback,
                # and persisted ui_blocks on reply_saved and reload.
                ui_stream=True,
                stream=True,
                output=out,
                wsquery={'type': 'generate', 'action': 'chat_message'},
                record_history=True,
                persist_history=False,
                compact_history=False,
                emit_gists=not getattr(out, '_buffered', False),
                tool_context=ToolExecutionContext(
                    session_id=session_id,
                    user_id=run_key,
                    agent_id=str(agent.id),
                    document_capabilities=uploads.capabilities,
                    host_process_mode=signed_in_host_process_mode(),
                ),
            )
        finally:
            scratch_tier = _session_service_tier(scratch, scratch_start)
            if scratch_tier:
                last_service_tier = scratch_tier

    terminal: dict[str, Any] = {'type': 'turn_complete', 'content': '', 'session_id': session_id}
    # What the person attached belongs to the chat, not to one agent: every
    # agent that answers this message sees the pictures and may read the files.
    ownership = MediaOwnership(
        session_id=session_id,
        user_id=str(session.user_id or run_key),
        agent_id=_run_agent_id(str(team.id)),
    )
    uploads = _TurnUploads()
    approval_token = web_turn_ctx.set({
        'emit': emit,
        'session_id': session_id,
        'bypass': False,
        'user_key': run_key,
        'agent_name': getattr(team, 'name', '') or '',
        'href': f'/home?team={team.id}&chat={session_id}',
    })
    question_token = question_turn_ctx.set(QuestionTurnContext(
        emit=emit,
        session_id=session_id,
        stream_id='group',
        user_key=run_key,
        push=True,
        agent_name=getattr(team, 'name', '') or '',
        href=f'/home?team={team.id}&chat={session_id}',
        allow_auto_submit=True,
    ))
    effort_token = turn_reasoning_effort.set(effort)
    media_token = None
    try:
        with _turn_speed_context(
            service_tier=service_tier,
            action_pacing=action_pacing,
            fast_mode=fast_mode,
        ):
            if staged is not None:
                await _take_in_uploads(session, staged, ownership, uploads, emit)
            media_token = set_media_turn_context(MediaTurnContext(
                ownership=ownership,
                current_images=list(uploads.images),
                selected_image=None,
                vision_data_uri_cache={},
            ))
            before = len(session.chat or [])
            await group_chat.run_group_turn(
                session, team, members, message, emit=emit, run_agent=run_agent,
            )
            if not last_service_tier:
                last_service_tier = _session_service_tier(session, before)
            if last_service_tier:
                terminal['service_tier'] = last_service_tier
            if not _anyone_replied((session.chat or [])[before:]):
                # Every member failed (or nobody spoke): no "replied" push.
                run.failed = True
    except asyncio.CancelledError:
        terminal = {'type': 'turn_stopped', 'content': '', 'session_id': session_id}
    except Exception as exc:
        logger.exception('Group chat turn failed')
        terminal = {
            'type': 'error',
            'content': _UPLOAD_FAILED if isinstance(exc, _UploadFailed) else str(exc),
            'session_id': session_id,
        }
    finally:
        if media_token is not None:
            reset_media_turn_context(media_token)
        turn_reasoning_effort.reset(effort_token)
        question_turn_ctx.reset(question_token)
        web_turn_ctx.reset(approval_token)
        try:
            if uploads.promoted is not None and not uploads.adopted:
                await rollback_promoted_attachments(uploads.promoted, ownership)
        except BaseException:
            logger.exception('Failed to roll back team chat attachments')
        try:
            if staged is not None:
                await cleanup_staged_attachments(staged)
        except BaseException:
            logger.exception('Failed to clean staged team chat attachments')
        run.finish(terminal)


def _anyone_replied(entries: list[dict[str, Any]]) -> bool:
    """Whether a member answered with text in these new transcript entries."""
    return any(
        str(e.get('role', '')).lower() == 'assistant' and group_chat.visible_text(e)
        for e in entries if isinstance(e, dict)
    )


_UPLOAD_FAILED = 'The attached files could not be read. Send them again.'


class _UploadFailed(Exception):
    pass


class _TurnUploads:
    """What one message carried, once it is stored with the chat."""

    def __init__(self) -> None:
        self.promoted: Any = None
        self.adopted = False
        self.images: list[Any] = []
        self.capabilities: tuple[Any, ...] = ()


async def _bind_chat(ownership) -> None:
    """Uploads are counted against the chat's owner record. A team chat gets
    its record the first time someone attaches something."""
    from cognitrix import session_ownership as ownerships

    try:
        await ownerships.require_active_owned(
            ownership.session_id, ownership.user_id, ownership.agent_id,
        )
    except ownerships.OwnershipNotFound:
        await ownerships.claim_new(ownership.session_id, ownership.user_id, ownership.agent_id)


async def _take_in_uploads(session: Session, staged, ownership, uploads: _TurnUploads, emit) -> None:
    """Store the staged files with the chat, write them into the transcript
    after the person's message, and only then count them as kept."""
    from cognitrix.media.document_capabilities import load_turn_document_capabilities
    from cognitrix.media.documents import document_assets
    from cognitrix.media.staging import (
        promote_staged_attachments,
        release_promoted_attachment_reservation,
    )

    try:
        await _bind_chat(ownership)
        uploads.promoted = promoted = await promote_staged_attachments(staged, ownership)
        uploads.images = list(promoted.image_refs)
        documents = list(promoted.document_paths)
        document_ids = [str(item['id']) for item in documents if item.get('id')]
        uploads.capabilities = await load_turn_document_capabilities(
            ownership, fresh_document_ids=tuple(document_ids),
        )
        entries = group_chat.attachment_entries(
            [ref.model_dump() for ref in uploads.images], documents,
        )
        if entries:
            start = len(session.chat)
            session.update_history(entries)
            try:
                await asyncio.shield(session.save())
            except BaseException:
                del session.chat[start:]
                raise
        uploads.adopted = True
        release_promoted_attachment_reservation(promoted)
        if document_ids:
            await document_assets.mark_documents_adopted(document_ids, ownership)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception('Could not store team chat attachments')
        raise _UploadFailed() from exc
    await emit({
        'type': 'attachments_ingested',
        'artifacts': [ref.model_dump() for ref in uploads.images],
        'document_count': len(uploads.promoted.document_paths),
    })
