import asyncio
import contextlib
import json
import logging
import os
import time
from typing import Any

from fastapi import Request
from sse_starlette.sse import EventSourceResponse

from cognitrix.agents import Agent, PromptGenerator
from cognitrix.agents.generators import TaskInstructor
from cognitrix.sessions.access import (
    browser_authorization,
    visible_sessions,
)
from cognitrix.artifacts import delete_owned_session_artifacts
from cognitrix.devices.calls import CallError
from cognitrix.media import MediaOwnership, MediaValidationError, media_assets
from cognitrix.media.document_capabilities import (
    load_turn_document_capabilities,
)
from cognitrix.media.documents import document_assets
from cognitrix.media.staging import (
    AttachmentCleanupError,
    PromotedAttachments,
    cleanup_staged_attachments,
    promote_staged_attachments,
    release_promoted_attachment_reservation,
    rollback_promoted_attachments,
)
from cognitrix.questions.broker import (
    QuestionTurnContext,
    cancel_questions_for_stream,
    pending_question,
    question_turn_ctx,
)
from cognitrix.sessions import runs as chat_runs
from cognitrix.sessions.base import Session
from cognitrix.sessions.index import session_json
from cognitrix.session_ownership import (
    OwnershipConflict,
    OwnershipNotFound,
    OwnershipState,
    session_ownerships,
)
from cognitrix.tasks.handler import handle_multi_step_task
from cognitrix.tools import utils as tool_utils
from cognitrix.tools.utils import ToolExecutionContext

logger = logging.getLogger('cognitrix.log')

# Bound the SSE queues so a slow/stalled EventSource client backpressures the
# producer (via `await queue.put(...)`) instead of buffering chunks unboundedly
# in memory. Both the inbound action queue (POST /agents/chat uses `await put`)
# and the per-turn output queue (_emit uses `await put`) block when full.
_SSE_QUEUE_MAXSIZE = 512
_SSE_RECONNECT_GRACE_SECONDS = 30.0
# Allow the executor to stop, save its history and return the unread inbox.
_REMOTE_STOP_TIMEOUT_S = 35.0
_QUEUE_TIMEOUT = object()
_CONSUMER_GONE = object()


def _extract_service_tier(payload: Any) -> str | None:
    """Extract a provider-returned service_tier string from event, timing, or usage metadata."""
    if not isinstance(payload, dict):
        return None
    timing = payload.get('timing')
    usage = payload.get('usage')
    for candidate in (
        payload.get('service_tier'),
        timing.get('service_tier') if isinstance(timing, dict) else None,
        usage.get('service_tier') if isinstance(usage, dict) else None,
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _session_service_tier(session: Any, start_index: int = 0) -> str | None:
    """Return the latest provider-reported service_tier on a session or its recent history."""
    direct = getattr(session, 'last_service_tier', None)
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    timing = getattr(session, 'last_timing', None)
    tier = _extract_service_tier(timing) if isinstance(timing, dict) else None
    if tier:
        return tier
    chat = getattr(session, 'chat', None)
    if isinstance(chat, list):
        for entry in reversed(chat[start_index:]):
            tier = _extract_service_tier(entry)
            if tier:
                return tier
    return None
_TURN_TERMINAL = object()
_NO_REPLAY = object()
_ATTACHMENT_UNAVAILABLE = (
    'Attachments or the selected image are unavailable. Please try again.'
)


def _kept_turn_records(session) -> list[dict]:
    """What the person attached to the turn that edit or regenerate kept (see
    the rewind route): the user entries after that turn's message, up to the
    next request. The kept message is the chat's last request, marked
    ``resume``; with no such mark there is nothing to bring back."""
    from cognitrix.media.documents import DOCUMENT_HISTORY_MARKER

    chat = [m for m in (getattr(session, 'chat', None) or []) if isinstance(m, dict)]

    def is_request(item: dict) -> bool:
        return (str(item.get('role', '')).lower() == 'user'
                and item.get('type', 'text') in ('text', 'summary')
                and not str(item.get('content') or '').startswith(DOCUMENT_HISTORY_MARKER))

    start = next((i for i in range(len(chat) - 1, -1, -1) if is_request(chat[i])), None)
    if start is None or not chat[start].get('resume'):
        return []
    records: list[dict] = []
    for item in chat[start + 1:]:
        if str(item.get('role', '')).lower() != 'user' or is_request(item):
            break
        records.append(item)
    return records


async def _kept_turn_document_ids(session) -> tuple[str, ...]:
    """Files of the turn that edit or regenerate kept (see the rewind route).

    A file is only readable in the turn it was attached to. When that turn is
    answered again, its files have to be granted again, from the server's own
    record of what the turn carried, never from anything the client sends.
    """
    from cognitrix.artifacts import DocumentArtifact
    from cognitrix.media.document_capabilities import MAX_TURN_DOCUMENT_CAPABILITIES
    from cognitrix.media.documents import DOCUMENT_HISTORY_MARKER

    keys: list[str] = []
    for item in _kept_turn_records(session):
        lines = str(item.get('content') or '').splitlines() if item.get('type') == 'text' else []
        if lines and lines[0] == DOCUMENT_HISTORY_MARKER:
            keys.extend(line.strip() for line in lines[1:] if line.strip())
    if not keys:
        return ()
    rows = await DocumentArtifact.find({'session_id': str(session.id)}) or []
    adopted = {row.storage_key: str(row.id) for row in rows if row.status == 'adopted'}
    ids = [adopted[key] for key in keys if key in adopted]
    return tuple(dict.fromkeys(ids))[:MAX_TURN_DOCUMENT_CAPABILITIES]


def _kept_turn_image_ids(session) -> tuple[tuple[str, ...], str | None]:
    """(pictures, the picture picked as the edit source) of the turn that edit
    or regenerate kept, from the chat's own record, like its files in
    _kept_turn_document_ids. Each one is checked against the chat's owner
    before it is shown to the model again."""
    from cognitrix.media.staging import MAX_UPLOAD_COUNT

    ids: list[str] = []
    selected: str | None = None
    for item in _kept_turn_records(session):
        artifact = item.get('artifact')
        if not (isinstance(artifact, dict) and artifact.get('id')):
            continue
        if item.get('type') == 'image':
            ids.append(str(artifact['id']))
        elif item.get('type') == 'image_selection':
            selected = str(artifact['id'])
    return tuple(dict.fromkeys(ids))[:MAX_UPLOAD_COUNT], selected


async def _settle_mutation(operation):
    """Join one started database mutation before cancellation escapes."""
    mutation = asyncio.create_task(operation)
    try:
        return await asyncio.shield(mutation)
    except asyncio.CancelledError as cancelled:
        while not mutation.done():
            try:
                await asyncio.shield(mutation)
            except asyncio.CancelledError:
                continue
        mutation.result()
        raise cancelled


async def _settle_background_task(task: asyncio.Task) -> BaseException | None:
    """Join a transferred durability task and return its terminal error."""
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except BaseException:
            break
    if task.cancelled():
        return asyncio.CancelledError()
    try:
        task.result()
    except BaseException as error:
        return error
    return None



def apply_team_choice(session: Any, choice: Any) -> bool:
    """Project team switched on or off for a project chat's message
    (cognitrix/projects/team.py). Compared with the saved value as it is:
    None (the default) is not "off", so an explicit off on a new chat is
    kept too. True when the chat changed and should be saved."""
    if session is None or not isinstance(choice, bool) or not getattr(session, 'project_id', None):
        return False
    if getattr(session, 'project_team', None) is choice:
        return False
    session.project_team = choice
    return True

class SSEManagerCapacityError(RuntimeError):
    """Raised when no idle SSE manager can be reclaimed safely."""


class SSEManager:
    def __init__(self, agent):
        self.agent = agent
        self.user_key: str | None = None
        self.stream_id: str | None = None
        self.action_queue = asyncio.Queue(maxsize=_SSE_QUEUE_MAXSIZE)
        # Turn output belongs to the browser stream, not to one transient HTTP
        # response. A reconnect can therefore resume draining the same turn.
        self.turn_output_queue: asyncio.Queue | None = None
        # The single terminal event is control state, not data. Keeping it out
        # of the bounded data queue prevents completion from blocking behind a
        # slow/disconnected consumer while preserving bounded streamed output.
        self.turn_terminal_event: asyncio.Event | None = None
        self.turn_terminal: dict | None = None
        self.completed_output_at: float | None = None
        self.active_task: asyncio.Task | None = None
        self._active_task_started = True
        self._fallback_tasks: set[asyncio.Task] = set()
        self.last_action_error: BaseException | None = None
        self.turn_pending = False
        self.stop_requested = False
        # A superseded consumer may already have dequeued one item. Preserve it
        # outside the bounded queue so the new owner receives it first without
        # risking QueueFull or reordering.
        self._replay_queue: asyncio.Queue | None = None
        self._replay_item = _NO_REPLAY
        # Exactly one response generator may consume this manager at a time.
        # Claiming a newer connection wakes and supersedes the older consumer.
        self._consumer_generation = 0
        self._consumer_superseded = asyncio.Event()
        self._consumer_lock = asyncio.Lock()
        self._consumer_claims: set[int] = set()
        # Set when turn output overflowed with nobody reading it. The turn
        # keeps running (its events are kept in the chat run log); a consumer
        # that comes back is told to reattach to the run instead.
        self._lossy_queue: asyncio.Queue | None = None
        self._lossy_session_id: str | None = None
        self._resync_sent = False

    def begin_turn(self) -> bool:
        """Reserve this browser stream for one chat turn."""
        if self.turn_pending:
            return False
        self.turn_pending = True
        self.stop_requested = False
        return True

    def stop_current_turn(self) -> bool:
        """Request cancellation for the pending or active chat turn."""
        if not self.turn_pending:
            logger.info("Stop ignored: no pending turn for user=%s", self.user_key)
            return False
        if self.stop_requested:
            return True
        self.stop_requested = True
        cancel_questions_for_stream(
            str(self.user_key or ''), str(self.stream_id or 'default'),
        )
        logger.info(
            "Stop requested: user=%s active=%s done=%s",
            self.user_key,
            self.active_task is not None,
            self.active_task.done() if self.active_task is not None else None,
        )
        if (
            self.active_task is not None
            and not self.active_task.done()
            and self._active_task_started
        ):
            self.active_task.cancel()
        return True

    async def _wait_for_remote_turn(self, run: chat_runs.ChatRun, forward) -> dict:
        from cognitrix.devices import inbox

        # An explicit Stop cancels this SSE action. Keep its RPC alive until
        # the executor tells us which messages were still unread.
        task = asyncio.create_task(forward)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if not self.stop_requested or not run.remote_device:
                raise
            try:
                async with asyncio.timeout(_REMOTE_STOP_TIMEOUT_S):
                    if task.done() or await inbox.stop(run):
                        return await asyncio.shield(task)
            except (CallError, TimeoutError):
                pass
            if task.done() and not task.cancelled():
                return task.result()
            return {'type': 'error', 'session_id': run.session_id, 'content':
                    'Could not confirm the stop on the other device. Check the chat there before resending.'}
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    def finish_turn(self, task: asyncio.Task | None = None) -> None:
        """Release the browser stream after its terminal event is emitted."""
        if task is not None and self.active_task is not task:
            return
        self.active_task = None
        self._active_task_started = True
        self.turn_pending = False
        self.stop_requested = False

    @property
    def is_idle(self) -> bool:
        """Whether registry pressure may immediately discard this manager."""
        return (
            not self._consumer_claimed
            and not self.turn_pending
            and (self.active_task is None or self.active_task.done())
            and self.turn_output_queue is None
        )

    @property
    def has_expired_output(self) -> bool:
        """Whether undrained completed output has exceeded reconnect grace."""
        return (
            not self._consumer_claimed
            and not self.turn_pending
            and (self.active_task is None or self.active_task.done())
            and self.turn_output_queue is not None
            and self.completed_output_at is not None
            and time.monotonic() - self.completed_output_at
            >= _SSE_RECONNECT_GRACE_SECONDS
        )

    @property
    def _consumer_claimed(self) -> bool:
        return bool(self._consumer_claims)

    def _claim_consumer(self) -> tuple[int, asyncio.Event]:
        self._consumer_superseded.set()
        self._consumer_generation += 1
        self._consumer_superseded = asyncio.Event()
        self._consumer_claims.add(self._consumer_generation)
        return self._consumer_generation, self._consumer_superseded

    def _release_consumer(self, generation: int) -> None:
        self._consumer_claims.discard(generation)

    def _open_turn_output(self) -> tuple[asyncio.Queue, asyncio.Event]:
        queue: asyncio.Queue = asyncio.Queue(maxsize=_SSE_QUEUE_MAXSIZE)
        terminal_event = asyncio.Event()
        self.turn_output_queue = queue
        self.turn_terminal_event = terminal_event
        self.turn_terminal = None
        self.completed_output_at = None
        self._lossy_queue = None
        self._lossy_session_id = None
        self._resync_sent = False
        return queue, terminal_event

    async def _deliver(self, queue: asyncio.Queue, item, session_id=None) -> None:
        """Hand one turn event to the browser stream without ever stalling.

        While a browser is reading, a full queue backpressures as before. With
        no reader (the user navigated away) the turn must keep going, so once
        the queue fills further output is dropped here; the chat run log still
        has all of it for when the user comes back.
        """
        if self._lossy_queue is queue:
            return
        while True:
            try:
                queue.put_nowait(item)
                return
            except asyncio.QueueFull:
                pass
            if not self._consumer_claimed:
                self._lossy_queue = queue
                self._lossy_session_id = (
                    str(session_id) if session_id is not None else None
                )
                return
            try:
                await asyncio.wait_for(queue.put(item), timeout=1.0)
                return
            except TimeoutError:
                continue

    def _complete_turn_output(
        self,
        task: asyncio.Task,
        queue: asyncio.Queue,
        terminal_event: asyncio.Event,
        terminal: dict,
    ) -> None:
        """Publish one terminal event and release the turn without awaiting."""
        if (
            self.active_task is task
            and self.turn_output_queue is queue
            and self.turn_terminal_event is terminal_event
        ):
            self.turn_terminal = terminal
            self.completed_output_at = time.monotonic()
            terminal_event.set()
        self.finish_turn(task)

    def _take_replay(self, queue: asyncio.Queue):
        if self._replay_queue is not queue:
            return _NO_REPLAY
        item = self._replay_item
        self._replay_queue = None
        self._replay_item = _NO_REPLAY
        return item

    async def _next_queue_item(
        self,
        queue: asyncio.Queue,
        request: Request,
        superseded: asyncio.Event,
        terminal_event: asyncio.Event | None = None,
    ):
        """Wait for one queue item while remaining reconnect/disconnect aware."""
        if superseded.is_set() or await request.is_disconnected():
            return _CONSUMER_GONE

        replay = self._take_replay(queue)
        if replay is not _NO_REPLAY:
            return replay

        try:
            return queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
        if terminal_event is not None and terminal_event.is_set():
            return _TURN_TERMINAL

        get_task = asyncio.create_task(queue.get())
        superseded_task = asyncio.create_task(superseded.wait())
        terminal_task = (
            asyncio.create_task(terminal_event.wait())
            if terminal_event is not None else None
        )
        wait_tasks = {get_task, superseded_task}
        if terminal_task is not None:
            wait_tasks.add(terminal_task)
        try:
            done, _ = await asyncio.wait(
                wait_tasks,
                timeout=1.0,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if superseded_task in done:
                # If an item arrived in the same scheduler tick, preserve it
                # outside the bounded queue for the newer consumer.
                if get_task in done and not get_task.cancelled():
                    self._replay_queue = queue
                    self._replay_item = get_task.result()
                return _CONSUMER_GONE
            if get_task in done:
                return get_task.result()
            if terminal_task is not None and terminal_task in done:
                return _TURN_TERMINAL
            return _QUEUE_TIMEOUT
        finally:
            for task in wait_tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*wait_tasks, return_exceptions=True)

    async def _resolve_session(self, session_id: str | None, *, incognito: bool = False) -> Session | None:
        """Resolve the conversation for a chat action.

        - id given and found: that conversation (agent_id backfilled if empty).
        - id given but gone (deleted/stale): None — the caller must emit an
          error tagged with the requested id and skip the action. Falling back
          to another session would silently persist the turn into the wrong
          conversation.
        - no id: a fresh conversation owned by this person (``incognito``
          marks it before its first turn); the client adopts its id from the
          tagged reply events.
        """
        user_id = str(self.user_key or '').strip()
        agent_id = str(getattr(self.agent, 'id', '') or '').strip()
        if not user_id or not agent_id:
            raise OwnershipNotFound()
        if session_id:
            binding = await session_ownerships.require_active_owned(
                str(session_id), user_id, agent_id
            )
            session = await Session.get(session_id)
            if (
                session is None
                or str(getattr(session, 'agent_id', '') or '')
                != binding.agent_id
            ):
                raise OwnershipNotFound()
            return session

        session = Session(agent_id=agent_id, user_id=user_id, incognito=True if incognito else None)
        created_id: str | None = None
        try:
            await _settle_mutation(session.save())
            created_id = str(session.id)
            await session_ownerships.claim_new(created_id, user_id, agent_id)
            return session
        except BaseException:
            if created_id is not None:
                async def compensate() -> None:
                    await Session.delete_many({'id': created_id})
                    await session_ownerships.discard_fresh_claim(
                        created_id, user_id, agent_id
                    )

                await _settle_mutation(compensate())
            raise

    async def _load_owned_session(self, session_id: str):
        user_id = str(self.user_key or '').strip()
        if not user_id:
            raise OwnershipNotFound()
        binding = await session_ownerships.require_active_owned(
            str(session_id), user_id
        )
        session = await Session.get(str(session_id))
        if (
            session is None
            or str(getattr(session, 'agent_id', '') or '') != binding.agent_id
        ):
            raise OwnershipNotFound()
        return binding, session

    async def _clear_owned_history(self, session_id: str):
        user_id = str(self.user_key or '').strip()
        if not user_id:
            raise OwnershipNotFound()
        binding = await session_ownerships.require_owned(str(session_id), user_id)
        if binding.state == OwnershipState.ACTIVE:
            token = await session_ownerships.begin_clear(
                binding.session_id,
                binding.user_id,
                binding.agent_id,
            )
        elif binding.state == OwnershipState.CLEARING:
            token = await session_ownerships.resume_lifecycle(
                binding.session_id,
                binding.user_id,
                binding.agent_id,
                OwnershipState.CLEARING,
            )
        else:
            raise OwnershipConflict('Session is in a different lifecycle state')
        session = await Session.get(binding.session_id)
        if (
            session is None
            or str(getattr(session, 'agent_id', '') or '') != binding.agent_id
        ):
            raise OwnershipNotFound()
        session.chat = []
        await _settle_mutation(session.save())
        await delete_owned_session_artifacts(
            session_id=token.session_id,
            user_id=token.user_id,
            agent_id=token.agent_id,
            generation=token.generation,
        )
        try:
            from cognitrix.providers import harness_attach

            await asyncio.to_thread(harness_attach.forget_chat, token.session_id)
        except Exception:  # noqa: BLE001 - the maintenance sweep removes them later
            logger.debug('Could not delete CLI attachment copies', exc_info=True)
        await session_ownerships.finish_clear(token)
        return session

    def _start_chat_action(
        self,
        action: dict,
        output_queue: asyncio.Queue,
        terminal_event: asyncio.Event,
    ) -> asyncio.Task:
        """Claim staging and launch a supervised manager-owned action task."""
        claimed_action = action
        staged = action.get('staged_attachments')
        claim_now = getattr(staged, 'claim_now', None)
        if callable(claim_now):
            try:
                claim_now()
                claimed_action = {
                    **action,
                    '_staging_cleanup_owned': True,
                }
            except BaseException:
                logger.exception('Failed to claim staged chat attachments')
                # A failed claim may mean another consumer already owns this
                # batch. Never let the losing action delete another owner's
                # staging directory.
                claimed_action = {
                    **action,
                    '_staging_claim_failed': True,
                    '_staging_cleanup_owned': False,
                }

        started = {'value': False}
        self._active_task_started = False
        task = asyncio.create_task(
            self._process_chat_action(
                claimed_action,
                output_queue,
                terminal_event,
                _started=started,
            )
        )
        self.active_task = task

        def done(completed: asyncio.Task) -> None:
            if not started['value']:
                fallback = asyncio.create_task(
                    self._finalize_unstarted_chat_action(
                        completed,
                        claimed_action,
                        output_queue,
                        terminal_event,
                    )
                )
                self._fallback_tasks.add(fallback)

                def fallback_done(finished: asyncio.Task) -> None:
                    self._fallback_tasks.discard(finished)
                    try:
                        error = finished.exception()
                    except asyncio.CancelledError as exc:
                        error = exc
                    if error is not None:
                        self.last_action_error = error
                        logger.error('Pre-start attachment cleanup task failed')

                fallback.add_done_callback(fallback_done)
                return
            try:
                error = completed.exception()
            except asyncio.CancelledError as exc:
                error = exc
            if error is not None:
                self.last_action_error = error
                logger.error('Manager-owned chat action failed internally')

        task.add_done_callback(done)
        return task

    async def _finalize_unstarted_chat_action(
        self,
        task: asyncio.Task,
        action: dict,
        output_queue: asyncio.Queue,
        terminal_event: asyncio.Event,
    ) -> None:
        cleanup_error: BaseException | None = None
        staged = action.get('staged_attachments')
        cleanup_owned = action.get('_staging_cleanup_owned', staged is not None)
        if staged is not None and cleanup_owned:
            try:
                await cleanup_staged_attachments(staged)
            except BaseException as exc:
                cleanup_error = exc
                logger.exception('Pre-start staged attachment cleanup failed')
        terminal = {
            'type': 'turn_stopped' if cleanup_error is None else 'error',
            'content': '' if cleanup_error is None else _ATTACHMENT_UNAVAILABLE,
            'session_id': action.get('session_id'),
        }
        self._complete_turn_output(task, output_queue, terminal_event, terminal)
        if cleanup_error is not None:
            raise AttachmentCleanupError([cleanup_error]) from cleanup_error

    async def _process_chat_action(
        self,
        action: dict,
        output_queue: asyncio.Queue,
        terminal_event: asyncio.Event,
        *,
        _started: dict[str, bool] | None = None,
    ) -> None:
        """Own a dequeued chat action independently of one HTTP consumer."""
        # This assignment happens before the coroutine's first await. Stops
        # recorded before it starts therefore do not cancel away its cleanup.
        if _started is not None:
            _started['value'] = True
        self._active_task_started = True
        requested_sid = action.get('session_id')
        staged = action.get('staged_attachments')
        cleanup_owned = action.get('_staging_cleanup_owned', staged is not None)
        selected_id = action.get('edit_source_artifact_id')
        selected_image_index = action.get('edit_source_image_index')
        adopted_document_ids = action.get('document_ids') or ()
        has_media = (
            staged is not None
            or bool(selected_id)
            or selected_image_index is not None
            or bool(adopted_document_ids)
        )
        session = None
        ownership: MediaOwnership | None = None
        promoted: PromotedAttachments | None = None
        adopted = False
        adoption_task: asyncio.Task | None = None
        ingestion_emitted = False
        terminal = {
            'type': 'turn_complete',
            'content': '',
            'session_id': requested_sid,
        }
        run: chat_runs.ChatRun | None = None
        got_remote_terminal = False
        model_token = None
        swarm_token = None
        last_service_tier: str | None = None
        from cognitrix.app_control.active_view import sanitize_active_view, turn_active_view

        active_view = sanitize_active_view(action.get('active_view'))

        async def emit(payload):
            nonlocal last_service_tier
            current_sid = session.id if session is not None else requested_sid
            if isinstance(payload, dict):
                tier = _extract_service_tier(payload)
                if tier:
                    last_service_tier = tier
                payload = {
                    **payload,
                    'session_id': current_sid,
                }
                if tier and not payload.get('service_tier'):
                    payload['service_tier'] = tier
                if run is not None:
                    run.record(payload)
            await self._deliver(output_queue, payload, current_sid)

        def mark_adopted() -> None:
            nonlocal adopted, adoption_task, ingestion_emitted
            if adopted:
                return
            adopted = True
            if promoted is not None:
                # Session invokes this only after its history save succeeds;
                # durable adoption ends the rollback obligation exactly once.
                release_promoted_attachment_reservation(promoted)
                document_ids = [
                    str(item['id'])
                    for item in promoted.document_paths
                    if item.get('id')
                ]
                if document_ids:
                    if ownership is None:
                        raise RuntimeError('Document adoption authority is missing')
                    adoption_task = asyncio.create_task(
                        document_assets.mark_documents_adopted(
                            document_ids,
                            ownership,
                        )
                    )
            if promoted is not None and not ingestion_emitted:
                ingested = {
                    'type': 'attachments_ingested',
                    'artifacts': [
                        item.model_dump() for item in promoted.image_refs
                    ],
                    'document_count': len(promoted.document_paths),
                    'session_id': session.id,
                }
                if run is not None:
                    run.record(ingested)
                if self._lossy_queue is not output_queue:
                    try:
                        output_queue.put_nowait(ingested)
                    except asyncio.QueueFull:
                        self._lossy_queue = output_queue
                        self._lossy_session_id = str(session.id)
                ingestion_emitted = True

        try:
            if self.stop_requested:
                raise asyncio.CancelledError
            if action.get('_staging_claim_failed'):
                raise MediaValidationError('Staged attachments are unavailable')

            try:
                session = await (
                    self._resolve_session(requested_sid, incognito=True)
                    if action.get('incognito') and not requested_sid
                    else self._resolve_session(requested_sid)
                )
                # A new chat started in a project (cognitrix/projects) starts
                # with the project's folders and computer; picks below win.
                if session is not None and not requested_sid and action.get('project_id') \
                        and not action.get('incognito'):
                    from cognitrix.projects.store import new_chat_settings, project_of
                    project = await project_of(self.user_key, action['project_id'])
                    if project is not None:
                        session.project_id = str(project.id)
                        for key, value in new_chat_settings(project).items():
                            setattr(session, key, value)
                # Folders picked before the first message of a new chat (already
                # checked by the chat endpoint) replace the agent's defaults.
                if session is not None and not requested_sid and action.get('folders') is not None:
                    session.folders = list(action['folders'])
                # Run in sandbox picked before the first message of a new chat.
                if session is not None and not requested_sid and action.get('run_in_sandbox') is not None:
                    session.run_in_sandbox = bool(action['run_in_sandbox'])
                # A paired PC picked before the first message (checked against
                # the owner on every turn, cognitrix/computer/paired/turn.py).
                # null: the usual computer was picked, over the project's.
                if session is not None and not requested_sid and 'computer' in action:
                    session.computer = str(action['computer']) if action['computer'] else None
                # Project team on or off (cognitrix/projects/team.py): only in a project.
                if apply_team_choice(session, action.get('project_team')) and requested_sid:
                    await Session.update_one({'id': str(session.id)}, {'project_team': session.project_team})
                # A new chat's setup is saved now, in one write, not with the turn: it
                # reopens (or is sent again) with its computer, sandbox and folders and
                # the project they came with, even if this turn never saves (a refused
                # device, stopped, failed, the app closed).
                if session is not None and not requested_sid:
                    await session.save_choices('project_id', 'project_team')
                # The device of the person's group this chat runs on (picked in the computer chip).
                if session is not None and 'runs_on' in action:
                    from cognitrix.devices import turns as device_turns

                    try:
                        picked = device_turns.validate_pick(session, action['runs_on'])
                    except ValueError as exc:
                        terminal = {'type': 'error', 'content': str(exc), 'session_id': session.id}
                        return
                    if picked != (session.runs_on or None):
                        await session.set_runs_on(picked)
            except Exception:
                logger.exception('Failed to resolve chat session')
                await emit({
                    'type': 'error',
                    'content': (
                        _ATTACHMENT_UNAVAILABLE if has_media else
                        'Could not load the conversation. Please try again.'
                    ),
                })
                return
            if self.stop_requested:
                raise asyncio.CancelledError
            if session is None:
                await emit({
                    'type': 'error',
                    'content': (
                        _ATTACHMENT_UNAVAILABLE if has_media else
                        'This conversation no longer exists â€” start a new one.'
                    ),
                })
                return
            terminal['session_id'] = session.id
            # Another of the person's devices runs this chat's turns, or is
            # running one right now (cognitrix/devices/turns.py).
            from cognitrix.devices import turns as device_turns

            run_on = device_turns.runs_elsewhere(session)
            held_by = device_turns.held_elsewhere(session)
            if held_by and held_by != run_on:
                terminal = {'type': 'error', 'content': device_turns.busy_text(held_by), 'session_id': session.id}
                return
            if run_on and staged is None and not adopted_document_ids:
                # Editing or regenerating a message: its files come back from
                # this device's own record, and stay on this device.
                adopted_document_ids = await _kept_turn_document_ids(session)
            if run_on and adopted_document_ids:
                # Files kept from an earlier message are on this device only.
                terminal = {'type': 'error', 'session_id': session.id, 'content': (
                    f'Files from an earlier message can\'t be sent to {device_turns.name_of(run_on)}. '
                    f'Attach them again, or {device_turns.PICK_HERE}.')}
                return
            if run_on and action.get('execution_mode') == 'task':
                terminal = {'type': 'error', 'session_id': session.id, 'content': (
                    f'Tasks are created on this device. To start a task, {device_turns.PICK_HERE}.')}
                return
            if run_on and getattr(session, 'computer', None):
                terminal = {'type': 'error', 'session_id': session.id, 'content': (
                    f'A computer of this device is picked for this chat too. {device_turns.PICK_HERE_SENTENCE}')}
                return
            # This turn takes over anything an earlier one left unread.
            session.pending_messages = None
            # A new message to a chat marked done reopens it, here on the
            # server, so the person's other tabs and devices agree.
            from cognitrix.sessions.groups import reopen_for_new_message
            await reopen_for_new_message(session)
            run = chat_runs.start_run(
                str(self.user_key or ''),
                str(self.agent.id),
                str(session.id),
                prompt=action.get('content') or '',
                history_len=len(getattr(session, 'chat', None) or []),
                stop=self.stop_current_turn,
            )
            run.live_emit = emit
            # Tells the person's browsers when the reply is ready. Not for an
            # incognito chat, nor for a task-mode turn (the task's own
            # completion push covers it).
            incognito = bool(getattr(session, 'incognito', False))
            if not incognito and action.get('execution_mode', 'chat') != 'task':
                from cognitrix.common import push_alerts
                run.on_finish.append(push_alerts.reply_hook(
                    getattr(self.agent, 'name', '') or '', push_alerts.chat_href(str(session.id))))
            # Picked up again if the engine stops mid-turn (sessions/resume.py).
            from cognitrix.sessions import resume as chat_resume
            if not run_on:  # The executor registers its own recovery lease.
                chat_resume.track(run, 'web', prompt=action.get('content') or '')
            session_agent_id = getattr(session, 'agent_id', None)
            if session_agent_id and str(session_agent_id) != str(self.agent.id):
                logger.warning(
                    'Rejected chat session with wrong agent session=%s', session.id
                )
                # Nothing was answered: no "replied" push for this turn.
                run.failed = True
                await emit({
                    'type': 'error',
                    'content': (
                        _ATTACHMENT_UNAVAILABLE if has_media else
                        'Could not load the conversation. Please try again.'
                    ),
                })
                return

            if 'chat_model' in action and isinstance(action.get('chat_model'), dict):
                # What the chat box shows is the chat's model from now on (the
                # agent's own Switch Model and other surfaces read it).
                from cognitrix.providers import chat_model as _chat_model

                _chat_model.remember(session, self.agent, action['chat_model'] or None)
            if run_on:
                options = {
                    k: action[k]
                    for k in (
                        'reasoning_effort',
                        'fast_mode',
                        'service_tier',
                        'action_pacing',
                        'timezone',
                        'chat_model',
                        'swarm',
                    )
                    if action.get(k) is not None
                }
                options.update(attended=True, caller_limit='', bypass_permissions=bool(action.get('bypass_permissions')))
                if active_view is not None:
                    options['active_view'] = active_view
                if action.get('device_folders') is not None:
                    # A new chat's folders on the device it runs on, checked there.
                    options['device_folders'] = action['device_folders']
                # Pictures and files sent with the message go with it: the
                # bytes checked when they were uploaded, fetched by that
                # device a piece at a time (devices/files.py).
                from cognitrix.devices import files as device_files
                from cognitrix.media.staging import _preflight_staged_entries

                if selected_id and selected_image_index is not None:
                    raise MediaValidationError('Select exactly one image edit source')
                pinned = await asyncio.to_thread(_preflight_staged_entries, staged) if staged is not None else []
                if pinned:
                    options['files'] = [{'name': p.staged.filename, 'mime': p.staged.declared_mime,
                                         'size': len(p.snapshot)} for p in pinned]
                if selected_image_index is not None:
                    options['edit_source_image_index'] = selected_image_index
                if selected_id:
                    options['edit_source_artifact_id'] = str(selected_id)
                kept_ids, kept_selected = _kept_turn_image_ids(session) if staged is None else ((), None)
                media = bool(pinned or selected_id or selected_image_index is not None or kept_ids or kept_selected)
                with device_files.offer(run_on, [p.snapshot for p in pinned]) as token:
                    if pinned:
                        options['files_token'] = token
                    terminal = await self._wait_for_remote_turn(run, device_turns.forward(
                        run_on, session, action.get('content') or '', emit, options, **({'media': True} if media else {})))
                got_remote_terminal = True
                return

            ownership = MediaOwnership(
                session_id=str(session.id),
                user_id=self.user_key,
                agent_id=str(self.agent.id),
            )
            selected_ref = None
            if selected_id and selected_image_index is not None:
                raise MediaValidationError('Select exactly one image edit source')
            if selected_id:
                selected_ref = await media_assets.resolve_ref(
                    str(selected_id), ownership
                )
                if self.stop_requested:
                    raise asyncio.CancelledError

            if staged is not None:
                promoted = await promote_staged_attachments(staged, ownership)
                if self.stop_requested:
                    raise asyncio.CancelledError

            image_refs = list(promoted.image_refs) if promoted else []
            documents = list(promoted.document_paths) if promoted else []
            if selected_image_index is not None:
                if (
                    isinstance(selected_image_index, bool)
                    or not isinstance(selected_image_index, int)
                    or selected_image_index < 0
                    or selected_image_index >= len(image_refs)
                ):
                    raise MediaValidationError('Selected upload image is unavailable')
                selected_ref = image_refs[selected_image_index]
            fresh_document_ids = tuple(
                str(item['id']) for item in documents if item.get('id')
            )
            if staged is None and not adopted_document_ids:
                adopted_document_ids = await _kept_turn_document_ids(session)
            # Answering a kept turn again: its pictures come back too, for
            # this turn only (not as new uploads: the turn's entries stay).
            kept_images: list = []
            kept_selected_ref = None
            if staged is None:
                kept_ids, kept_selected = _kept_turn_image_ids(session)
                for image_id in kept_ids:
                    try:
                        kept_images.append(await media_assets.resolve_ref(image_id, ownership))
                    except Exception:  # noqa: BLE001 - deleted or not this chat's: left out
                        logger.debug('Kept image %s is unavailable', image_id, exc_info=True)
                if kept_selected and selected_ref is None:
                    try:
                        kept_selected_ref = await media_assets.resolve_ref(kept_selected, ownership)
                    except Exception:  # noqa: BLE001 - deleted or not this chat's: left out
                        logger.debug('Kept edit source %s is unavailable', kept_selected, exc_info=True)
            document_capabilities = await load_turn_document_capabilities(
                ownership,
                fresh_document_ids=fresh_document_ids,
                adopted_document_ids=tuple(adopted_document_ids),
            )
            attachments = None
            if image_refs or documents or selected_ref is not None:
                attachments = {
                    'images': [item.model_dump() for item in image_refs],
                    'files': documents,
                    'image_selection': (
                        selected_ref.model_dump() if selected_ref is not None else None
                    ),
                    '_on_adopted': mark_adopted,
                }
            user_prompt = action['content']
            bypass = bool(action.get('bypass_permissions'))
            execution_mode = action.get('execution_mode', 'chat')
            picked_model = action.get('chat_model')
            if picked_model and self.agent.llm is not None:
                # A model picked in the chat window: this turn's calls on the
                # agent's own LLM go to it instead (providers.base).
                from cognitrix.providers.base import build_turn_llm, turn_llm_override

                model_token = turn_llm_override.set((
                    self.agent.llm.id,
                    build_turn_llm(self.agent.llm, picked_model['provider'], picked_model['model']),
                ))
            if action.get('swarm'):
                # The Swarm switch in the composer: the agent is told to split
                # the job across workers and may start them without asking.
                from cognitrix.tools.swarm import swarm_requested

                swarm_token = swarm_requested.set(True if action.get('swarm') is True else 'default')
            if execution_mode == 'task':
                await emit({
                    'type': 'status',
                    'content': 'Planning multi-step task...',
                })

                async def notify_task(task_id):
                    await emit({
                        'type': 'status',
                        'content': (
                            'Task created â€” watch it run live on the task page '
                            f'(/tasks/{task_id}).'
                        ),
                        'task_id': task_id,
                    })

                result = await handle_multi_step_task(
                    user_prompt,
                    self.agent,
                    session,
                    self.agent.llm,
                    stream=False,
                    interface='web',
                    on_task_created=notify_task,
                )
                terminal = {
                    'type': 'multistep_result',
                    'content': result,
                    'session_id': session.id,
                }
            else:
                history_start = len(getattr(session, 'chat', None) or [])
                with contextlib.ExitStack() as turn_ctx_stack:
                    from cognitrix.safety.approval_gate import web_turn_ctx
                    from cognitrix.media.context import (
                        MediaTurnContext,
                        reset_media_turn_context,
                        set_media_turn_context,
                    )

                    origin = str(action.get('origin') or '').strip()
                    if not origin:
                        origin = 'desktop' if os.environ.get('COGNITRIX_DESKTOP') == '1' else 'web'
                    token = web_turn_ctx.set({
                        'emit': emit,
                        'session_id': session.id,
                        'bypass': bypass,
                        'user_key': self.user_key,
                        'agent_name': getattr(self.agent, 'name', '') or '',
                        'origin': origin,
                        '_ui_seq': 0,
                        'incognito': bool(getattr(session, 'incognito', False)),
                    })
                    turn_ctx_stack.callback(web_turn_ctx.reset, token)

                    active_view_token = turn_active_view.set(active_view)
                    turn_ctx_stack.callback(turn_active_view.reset, active_view_token)

                    question_token = question_turn_ctx.set(QuestionTurnContext(
                        emit=emit,
                        session_id=str(session.id),
                        stream_id=str(self.stream_id or 'default'),
                        user_key=str(self.user_key or ''),
                        push=not getattr(session, 'incognito', False),
                        agent_name=getattr(self.agent, 'name', '') or '',
                        allow_auto_submit=True,
                    ))
                    turn_ctx_stack.callback(question_turn_ctx.reset, question_token)

                    from cognitrix.computer.pacing import (
                        PACING_NAMES,
                        normalize_pacing,
                        turn_action_pacing,
                    )
                    from cognitrix.providers.base import (
                        normalize_reasoning_effort,
                        normalize_service_tier,
                        turn_fast_mode,
                        turn_reasoning_effort,
                        turn_service_tier,
                    )

                    effort_token = turn_reasoning_effort.set(
                        normalize_reasoning_effort(action.get('reasoning_effort')) or None
                    )
                    turn_ctx_stack.callback(turn_reasoning_effort.reset, effort_token)

                    fast_value = action.get('fast_mode')
                    fast_token = turn_fast_mode.set(fast_value if isinstance(fast_value, bool) else None)
                    turn_ctx_stack.callback(turn_fast_mode.reset, fast_token)

                    tier_token = turn_service_tier.set(
                        normalize_service_tier(action.get('service_tier')) or None
                    )
                    turn_ctx_stack.callback(turn_service_tier.reset, tier_token)

                    raw_pacing = action.get('action_pacing')
                    pacing_value = (
                        normalize_pacing(raw_pacing)
                        if isinstance(raw_pacing, str) and raw_pacing.strip().lower() in PACING_NAMES
                        else None
                    )
                    pacing_token = turn_action_pacing.set(pacing_value)
                    turn_ctx_stack.callback(turn_action_pacing.reset, pacing_token)

                    # The turn runs in the event stream's context, not in the
                    # request that sent the message, so the person's timezone
                    # travels with the queued message.
                    from cognitrix.common.clock import clean_timezone, client_timezone

                    timezone_token = client_timezone.set(
                        clean_timezone(action.get('timezone')) or client_timezone.get()
                    )
                    turn_ctx_stack.callback(client_timezone.reset, timezone_token)

                    media_token = set_media_turn_context(MediaTurnContext(
                        ownership=ownership,
                        current_images=[*image_refs, *kept_images],
                        selected_image=selected_ref or kept_selected_ref,
                        vision_data_uri_cache={},
                    ))
                    turn_ctx_stack.callback(reset_media_turn_context, media_token)

                    # Messages sent to this chat while it runs are read
                    # between tool rounds (Session._take_steering).
                    run.steerable = True
                    run_token = chat_runs.current_run.set(run)
                    turn_ctx_stack.callback(chat_runs.current_run.reset, run_token)

                    await session(
                        user_prompt,
                        self.agent,
                        interface='web',
                        # Home chat renders cognitrix-ui blocks (StreamingMessage + VdomHost).
                        ui_stream=True,
                        stream=True,
                        output=emit,
                        wsquery={'type': 'generate', 'action': 'chat_message'},
                        attachments=attachments,
                        tool_context=ToolExecutionContext(
                            session_id=str(session.id),
                            user_id=self.user_key,
                            agent_id=str(self.agent.id),
                            document_capabilities=document_capabilities,
                            selected_image_artifact_id=(
                                (selected_ref or kept_selected_ref).id
                                if (selected_ref or kept_selected_ref) is not None else None
                            ),
                            host_process_mode=tool_utils.signed_in_host_process_mode(),
                        ),
                    )
                    served_tier = _session_service_tier(session, history_start) or last_service_tier
                    if served_tier and terminal.get('type') == 'turn_complete' and not terminal.get('service_tier'):
                        terminal['service_tier'] = served_tier
                    if getattr(session, 'last_turn_error', None):
                        # The turn reported its error in the stream and
                        # ended normally: no "replied" push for it.
                        run.failed = True
                    if promoted is not None and (
                        promoted.image_refs or promoted.document_paths
                    ) and not adopted:
                        raise MediaValidationError(
                            'Session did not durably adopt promoted attachments'
                        )
        except (chat_runs.RunBusy, CallError) as exc:
            terminal = {'type': 'error', 'content': str(exc), 'session_id': session.id if session else requested_sid}
        except asyncio.CancelledError:
            terminal = {
                'type': 'turn_stopped',
                'content': '',
                'session_id': session.id if session is not None else requested_sid,
            }
        except Exception as exc:
            logger.exception('SSE chat action failed')
            if run is not None:
                run.failed = True  # no "replied" push for a turn that failed
            await emit({
                'type': 'error',
                'content': _ATTACHMENT_UNAVAILABLE if has_media else str(exc),
            })
        finally:
            if model_token is not None:
                from cognitrix.providers.base import turn_llm_override

                turn_llm_override.reset(model_token)
            if swarm_token is not None:
                from cognitrix.tools.swarm import swarm_requested

                swarm_requested.reset(swarm_token)
            cleanup_errors: list[BaseException] = []
            adoption_error: BaseException | None = None
            if adoption_task is not None:
                adoption_error = await _settle_background_task(adoption_task)
                if adoption_error is not None:
                    logger.error(
                        'Document adoption commit failed after Session save',
                        exc_info=(
                            type(adoption_error),
                            adoption_error,
                            adoption_error.__traceback__,
                        ),
                    )
            if promoted is not None and not adopted and ownership is not None:
                try:
                    await rollback_promoted_attachments(promoted, ownership)
                except BaseException as exc:
                    cleanup_errors.append(exc)
                    logger.exception('Failed to roll back unscheduled attachments')
            if staged is not None and cleanup_owned:
                try:
                    await cleanup_staged_attachments(staged)
                except BaseException as exc:
                    cleanup_errors.append(exc)
                    logger.exception('Failed to clean staged chat attachments')
            if cleanup_errors or adoption_error is not None:
                terminal = {
                    'type': 'error',
                    'content': _ATTACHMENT_UNAVAILABLE,
                    'session_id': terminal.get('session_id'),
                }
            elif self.stop_requested and not got_remote_terminal:
                terminal = {
                    'type': 'turn_stopped',
                    'content': '',
                    'session_id': terminal.get('session_id'),
                }
            if run is not None:
                run.finish(terminal)
                if run.unsent:
                    # Sent mid-turn but never read: the page sends them next.
                    # They are saved too, so a page that left in the meantime
                    # finds them when it reopens the chat.
                    terminal = {**terminal, 'unsent': run.unsent}
                    if session is not None:
                        try:
                            session.pending_messages = list(run.unsent)
                            await session.save()
                        except Exception:
                            logger.exception('Could not save unread messages for chat %s', session.id)
            self._complete_turn_output(
                asyncio.current_task(),
                output_queue,
                terminal_event,
                terminal,
            )
            if cleanup_errors:
                raise AttachmentCleanupError(cleanup_errors)
            if adoption_error is not None:
                raise adoption_error

    async def sse_endpoint(self, request: Request):
        async def event_generator(superseded: asyncio.Event):
            snapshot = pending_question(
                str(self.user_key or ''), str(self.stream_id or 'default'),
            )
            if snapshot is not None:
                yield {'event': 'message', 'data': json.dumps(snapshot)}
            while True:
                # A turn may outlive the HTTP response that started it. Drain
                # its manager-owned output before accepting another action.
                turn_queue = self.turn_output_queue
                if turn_queue is not None:
                    terminal_event = self.turn_terminal_event
                    if self._lossy_queue is turn_queue and not self._resync_sent:
                        # Some of this turn's output was dropped while nobody
                        # was reading; the browser should replay it from the
                        # run log instead of showing a gap.
                        self._resync_sent = True
                        yield {'event': 'message', 'data': json.dumps({
                            'type': 'run_resync',
                            'session_id': self._lossy_session_id,
                        })}
                    item = await self._next_queue_item(
                        turn_queue, request, superseded, terminal_event
                    )
                    if item is _CONSUMER_GONE:
                        break
                    if item is _QUEUE_TIMEOUT:
                        yield {'event': 'ping', 'data': ''}
                        continue
                    if item is _TURN_TERMINAL:
                        terminal = self.turn_terminal
                        if self.turn_output_queue is turn_queue:
                            self.turn_output_queue = None
                            self.turn_terminal_event = None
                            self.turn_terminal = None
                            self.completed_output_at = None
                        if self._replay_queue is turn_queue:
                            self._replay_queue = None
                            self._replay_item = _NO_REPLAY
                        if terminal is not None:
                            yield {
                                'event': 'message',
                                'data': json.dumps(terminal),
                            }
                        continue
                    yield {'event': 'message', 'data': json.dumps(item)}
                    continue

                if superseded.is_set() or await request.is_disconnected():
                    break

                action = await self._next_queue_item(
                    self.action_queue, request, superseded
                )
                if action is _CONSUMER_GONE:
                    break
                if action is _QUEUE_TIMEOUT:
                    yield {'event': 'ping', 'data': ''}
                    continue

                if action['type'] == 'chat_history':
                    session_id = action['session_id']

                    if action['action'] == 'get':
                        session = await self._resolve_session(session_id)
                        if session is None:
                            yield {'event': 'message', 'data': json.dumps({
                                'type': 'error',
                                'content': 'This conversation is unavailable.',
                                'session_id': session_id,
                            })}
                            continue

                        if not session.agent_id:
                            session.agent_id = self.agent.id
                            await session.save()

                        if session.agent_id == self.agent.id:
                            loaded_agent = self.agent
                        else:
                            loaded_agent: Agent | None = await Agent.get(session.agent_id)

                        if loaded_agent:
                            self.agent = loaded_agent

                        yield {'event': 'message', 'data': json.dumps({'type': 'chat_history', 'content': session.chat, 'agent_name': self.agent.name, 'action': 'get'})}

                    elif action['action'] == 'delete':
                        try:
                            session = await self._clear_owned_history(session_id)
                        except (OwnershipConflict, OwnershipNotFound):
                            yield {'event': 'message', 'data': json.dumps({
                                'type': 'error',
                                'content': 'This conversation is unavailable.',
                                'session_id': session_id,
                            })}
                            continue
                        yield {'event': 'message', 'data': json.dumps({'type': 'chat_history', 'content': session.chat, 'agent_name': self.agent.name, 'action': 'delete'})}

                elif action['type'] == 'sessions':
                    if action['action'] == 'list':
                        all_sessions = list(await Session.list_sessions())
                        owned_ids = set(await session_ownerships.owned_session_ids(
                            str(self.user_key or '')
                        ))
                        durable = await visible_sessions(
                            all_sessions, browser_authorization(self.user_key)
                        )
                        durable_ids = {str(item.id) for item in durable}
                        allowed = [
                            item for item in all_sessions
                            if str(item.id) in owned_ids or str(item.id) in durable_ids
                        ]
                        sessions = [session_json(sess) for sess in allowed]
                        yield {'event': 'message', 'data': json.dumps({'type': 'sessions', 'content': sessions, 'action': 'list'})}

                    elif action['action'] == 'get':
                        agent_id = action['agent_id']
                        if agent_id:
                            loaded_agent = await Agent.get(agent_id)
                            if loaded_agent:
                                self.agent = loaded_agent
                                session = await Session.get_by_agent_id(
                                    loaded_agent.id,
                                    self.user_key,
                                )
                                yield {'event': 'message', 'data': json.dumps({'type': 'sessions', 'agent_name': self.agent.name, 'content': session_json(session), 'action': 'get'})}

                elif action['type'] == 'generate':
                    default_prompt = action['prompt']
                    prompt = ''
                    name = action.get('name', '')
                    agent = self.agent
                    generate_kind = action.get('action')

                    if generate_kind == 'system_prompt':
                        agent = PromptGenerator(llm=agent.llm)

                        prompt = "Agent Description"
                        if name:
                            prompt += f"""\n\nAgent Name: {name}"""

                        prompt += f"""\n\n{default_prompt}"""

                    elif generate_kind == 'task_instructions':
                        agent = TaskInstructor(llm=agent.llm)

                        prompt = ""
                        if name:
                            prompt += f"""\\nTask Title: {name}"""

                        prompt += f"""\n\nTask Description: {default_prompt}"""

                    async for response in agent.generate(prompt):
                        yield {'event': 'message', 'data': json.dumps({'type': 'generate', 'content': response.current_chunk, 'action': 'system_prompt'})}

                elif action['type'] == 'chat_message':
                    out_queue, out_terminal_event = self._open_turn_output()
                    self._start_chat_action(
                        action, out_queue, out_terminal_event
                    )
                    continue

        async def owned_event_generator():
            generation, superseded = self._claim_consumer()
            try:
                async with self._consumer_lock:
                    # Only an actually iterated response claims ownership. A
                    # later iterator supersedes this one before it can dequeue.
                    if generation != self._consumer_generation:
                        return
                    async for event in event_generator(superseded):
                        if superseded.is_set():
                            break
                        yield event
            finally:
                # Covers cancellation while waiting to acquire the lock too.
                self._release_consumer(generation)

        return EventSourceResponse(owned_event_generator())


# Per-browser SSE managers. Sharing one action queue across tabs/reconnects for
# the same user+agent lets a stale stream dequeue a chat action and receive the
# entire private turn output. The browser's stable stream id makes the POST
# rendezvous with the exact GET that submitted it.
_SSE_MANAGERS: dict[tuple[str, str, str], SSEManager] = {}
_MAX_SSE_MANAGERS = 512
_MAX_SSE_MANAGERS_PER_USER = 16


def get_sse_manager(user_id: str, agent_id: str, agent,
                    stream_id: str | None = None, *,
                    create: bool = True) -> SSEManager | None:
    """Look up the SSE manager, optionally creating it for an SSE GET.

    Chat and stop requests use ``create=False`` so a guessed stream id cannot
    allocate state or enqueue work without an established event stream.
    """
    user_key = str(user_id)
    key = (user_key, str(agent_id), str(stream_id or 'default'))
    mgr = _SSE_MANAGERS.get(key)
    if mgr is None:
        if not create:
            return None

        def evict_idle(*, same_user: bool = False) -> bool:
            candidates = [
                (candidate_key, candidate)
                for candidate_key, candidate in list(_SSE_MANAGERS.items())
                if not same_user or candidate_key[0] == user_key
            ]
            # Prefer managers with no buffered output. Completed output is
            # retained long enough for normal EventSource reconnects, then may
            # be reclaimed under pressure so abandoned streams cannot leak.
            for predicate in (
                lambda candidate: candidate.is_idle,
                lambda candidate: candidate.has_expired_output,
            ):
                for candidate_key, candidate in candidates:
                    if predicate(candidate):
                        _SSE_MANAGERS.pop(candidate_key, None)
                        return True
            return False

        user_manager_count = sum(
            1 for candidate_key in _SSE_MANAGERS if candidate_key[0] == user_key
        )
        if user_manager_count >= _MAX_SSE_MANAGERS_PER_USER:
            if not evict_idle(same_user=True):
                raise SSEManagerCapacityError(
                    "Too many active browser streams for this user"
                )
        if len(_SSE_MANAGERS) >= _MAX_SSE_MANAGERS:
            if not evict_idle():
                raise SSEManagerCapacityError(
                    "The server has reached its active browser stream capacity"
                )
        mgr = SSEManager(agent)
        _SSE_MANAGERS[key] = mgr
    else:
        # Refresh the bound agent (it may have been edited/reloaded).
        mgr.agent = agent
    mgr.user_key = user_key
    mgr.stream_id = str(stream_id or 'default')
    return mgr
