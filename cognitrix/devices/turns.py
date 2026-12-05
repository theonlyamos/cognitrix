"""Which device of the group runs a chat's turns.

A chat's turn runs on the device the message is sent from, unless the chat
picked another one ("Runs on" in the chat box, ``Session.runs_on``). Then the
message goes to that device, which runs the turn as its own and sends its
output back as it comes, so the chat looks the same as one running here. The
chat's messages reach every device by sync, as any change does.

While a turn runs, the device running it holds the chat (``turn_on``,
refreshed every minute): another device doesn't start a turn there
meanwhile. Approvals and questions the turn asks for show where the message
was sent from, and the answer goes back to the device that asked.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from cognitrix.devices.calls import CallError, op

logger = logging.getLogger('cognitrix.devices')

HOLD_S = 180  # a turn's hold lapses this long after the device last said so
BEAT_S = 60
ARRIVE_WAIT_S = 20  # how long a device waits for a chat sent to it to arrive by sync
IDLE = '_idle'
RESOLVED = ('approval_resolved', 'question_resolved', 'question_answered')

# Approvals and questions shown here for a turn another device runs:
# request id -> that device.
REMOTE_REQUESTS: dict[str, str] = {}


def sync():
    """The running device sync, when this install is in a device group."""
    from cognitrix.devices import service as service_module

    svc = service_module._service  # noqa: SLF001 - never start one from here
    if svc is None or svc.engine is None:
        return None
    return svc


def this_device() -> str:
    svc = sync()
    return svc.home.identity().id if svc is not None else ''


def members() -> dict[str, dict[str, Any]]:
    svc = sync()
    if svc is None:
        return {}
    return {d['id']: d for d in svc.engine.devices() if not d.get('removed_at')}


def _synced(session: Any) -> bool:
    from cognitrix.devices.chats import _personal

    svc = sync()
    return svc is not None and _personal(session, svc.engine.owner)


def runs_elsewhere(session: Any) -> str | None:
    """The other device this chat's turns run on, or None for this one."""
    target = str(getattr(session, 'runs_on', '') or '')
    if not target or not _synced(session) or target == this_device():
        return None
    return target if target in members() else None


def held_elsewhere(session: Any) -> str | None:
    """Another device running a turn of this chat right now, or None."""
    holder = str(getattr(session, 'turn_on', '') or '')
    try:
        at = float(getattr(session, 'turn_at', None) or 0)
    except (TypeError, ValueError):
        at = 0
    if not holder or holder == this_device() or time.time() - at >= HOLD_S or not _synced(session):
        return None
    return holder if holder in members() else None


def pick(value: Any) -> str | None:
    """A "Runs on" pick: another device of the group, or None for the device
    a message is sent from."""
    value = str(value or '')
    if not value or value == this_device() or value not in members():
        return None
    return value


def name_of(device_id: str) -> str:
    row = members().get(device_id) or {}
    return str(row.get('name') or 'another device')


async def _mark(session: Any, device: str | None) -> None:
    from cognitrix.sessions.base import Session

    at = time.time() if device else None
    # The turn saves the chat as a whole too: it carries the same values.
    object.__setattr__(session, 'turn_on', device)
    object.__setattr__(session, 'turn_at', at)
    if getattr(session, 'id', None):
        await Session.update_one({'id': str(session.id)}, {'turn_on': device, 'turn_at': at})


@contextlib.asynccontextmanager
async def hold(session: Any):
    """Mark this device as running a turn of ``session`` while it runs."""
    if not _synced(session):
        yield
        return
    me = this_device()
    try:
        await _mark(session, me)
    except Exception:  # noqa: BLE001 - a turn never fails for this
        logger.debug('Could not mark chat %s as running here', getattr(session, 'id', ''), exc_info=True)

    async def beat() -> None:
        while True:
            await asyncio.sleep(BEAT_S)
            with contextlib.suppress(Exception):
                await _mark(session, me)

    task = asyncio.create_task(beat())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(Exception):
            await _mark(session, None)


def busy_text(device: str) -> str:
    return (f'This chat is running on {name_of(device)} right now. Wait for it to finish, '
            'or stop it there.')


async def forward(device: str, session: Any, text: str, emit: Callable[[dict[str, Any]], Awaitable[None]],
                  options: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run this turn of ``session`` on ``device``. Its output goes to ``emit``
    as it comes; returns the turn's last event (turn_complete, turn_stopped
    or error). Cancelling this stops the turn there."""
    svc = sync()
    sid = str(session.id)
    if svc is None:
        return {'type': 'error', 'content': 'This device is no longer in a device group.', 'session_id': sid}
    name = name_of(device)
    # Saved here first, so the other device can find it (it waits for it).
    await session.save()

    asked: set[str] = set()

    async def on_event(event: Any) -> None:
        if not isinstance(event, dict) or event.get('type') == IDLE:
            return
        request_id = str(event.get('request_id') or '')
        if request_id and event.get('type') in ('approval_request', 'question_request'):
            REMOTE_REQUESTS[request_id] = device
            asked.add(request_id)
        elif request_id and event.get('type') in RESOLVED:
            REMOTE_REQUESTS.pop(request_id, None)
        await emit(event)

    try:
        terminal = await svc.call(device, 'chat_turn', {
            'session_id': sid, 'agent_id': str(session.agent_id), 'text': text, **(options or {}),
        }, on_event=on_event, timeout=120)
    except CallError as exc:
        _forget(asked)
        if exc.code == 'offline':
            content = (f'{name} is offline, so this message wasn\'t run. Pick "This device" in Runs on '
                       f'to run it here, or send it again once {name} is back.')
        elif exc.code == 'unknown':
            content = f'{name} needs an update before it can run turns sent from here.'
        else:
            content = exc.message
        return {'type': 'error', 'content': content, 'session_id': sid}
    except BaseException:
        _forget(asked)
        raise
    # The turn is over there: whatever it still asked for is moot.
    _forget(asked)
    if not isinstance(terminal, dict) or not terminal.get('type'):
        terminal = {'type': 'turn_complete', 'content': ''}
    return {**terminal, 'session_id': sid}


def _forget(request_ids: set[str]) -> None:
    for request_id in request_ids:
        REMOTE_REQUESTS.pop(request_id, None)


def pending_remote(request_id: str) -> bool:
    """An approval or question another device's turn asked for, still unanswered."""
    return request_id in REMOTE_REQUESTS


async def attached_files(staged: Any) -> list[dict[str, Any]]:
    """Pictures and files sent with a message, to go with it to the device
    that runs it: [{name, mime, data (base64)}]. They are within the upload
    limits already (media/staging.py)."""
    import base64

    out = []
    for entry in getattr(staged, 'entries', None) or []:
        data = await asyncio.to_thread(Path(entry.path).read_bytes)
        out.append({'name': entry.filename, 'mime': entry.declared_mime,
                    'data': base64.b64encode(data).decode('ascii')})
    return out


async def answer(kind: str, request_id: str, args: dict[str, Any]) -> bool:
    """Send an answer to an approval or question that another device's turn
    asked for. False when it isn't one, or that device is gone."""
    device = REMOTE_REQUESTS.get(request_id)
    svc = sync()
    if not device or svc is None:
        return False
    try:
        ok = bool(await svc.call(device, kind, {'request_id': request_id, **args}))
    except CallError:
        return False
    if ok:
        REMOTE_REQUESTS.pop(request_id, None)
    return ok


# -- on the device that runs it ------------------------------------------------


class _Attached:
    """Pictures and files that came with a message from another device,
    taken in as if they were uploaded here (media/staging.py), with the same
    adopt-or-roll-back care as a message sent here (utils/sse.py)."""

    def __init__(self, ownership: Any):
        self.ownership = ownership
        self.staged = None
        self.promoted = None
        self.adopted = False
        self.adoption = None
        self.images: list = []
        self.selected = None

    async def take(self, owner: str, sid: str, files: list, args: dict[str, Any]) -> None:
        from fastapi import HTTPException

        from cognitrix.media import MediaError, media_assets
        from cognitrix.media.staging import promote_staged_attachments, stage_legacy_data_urls

        try:
            if files:
                values = [{'name': str(f.get('name') or 'file'),
                           'dataUrl': f"data:{f.get('mime') or 'application/octet-stream'};base64,{f.get('data') or ''}"}
                          for f in files if isinstance(f, dict)]
                self.staged = await stage_legacy_data_urls(values, user_key=owner, stream_id=f'device-{sid}')
                self.promoted = await promote_staged_attachments(self.staged, self.ownership)
                self.images = list(self.promoted.image_refs)
            index = args.get('edit_source_image_index')
            if args.get('edit_source_artifact_id'):
                self.selected = await media_assets.resolve_ref(str(args['edit_source_artifact_id']), self.ownership)
            elif isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(self.images):
                self.selected = self.images[index]
        except HTTPException as exc:
            raise CallError('refused', str(exc.detail)) from exc
        except MediaError as exc:
            raise CallError('refused', f'The pictures or files sent with it couldn\'t be taken in: {exc}') from exc

    def mark_adopted(self) -> None:
        from cognitrix.media.documents import document_assets
        from cognitrix.media.staging import release_promoted_attachment_reservation

        if self.adopted or self.promoted is None:
            return
        self.adopted = True
        release_promoted_attachment_reservation(self.promoted)
        ids = [str(item['id']) for item in self.promoted.document_paths if item.get('id')]
        if ids:
            self.adoption = asyncio.create_task(document_assets.mark_documents_adopted(ids, self.ownership))

    def attachments(self) -> dict[str, Any] | None:
        documents = list(self.promoted.document_paths) if self.promoted else []
        if not self.images and not documents and self.selected is None:
            return None
        return {'images': [item.model_dump() for item in self.images], 'files': documents,
                'image_selection': self.selected.model_dump() if self.selected is not None else None,
                '_on_adopted': self.mark_adopted}

    async def capabilities(self):
        from cognitrix.media.document_capabilities import load_turn_document_capabilities

        documents = list(self.promoted.document_paths) if self.promoted else []
        return await load_turn_document_capabilities(
            self.ownership, fresh_document_ids=tuple(str(d['id']) for d in documents if d.get('id')),
            adopted_document_ids=())

    async def settle(self) -> None:
        from cognitrix.media.staging import cleanup_staged_attachments, rollback_promoted_attachments

        if self.adoption is not None:
            with contextlib.suppress(BaseException):
                await self.adoption
        if self.promoted is not None and not self.adopted:
            with contextlib.suppress(Exception):
                await rollback_promoted_attachments(self.promoted, self.ownership)
        if self.staged is not None:
            with contextlib.suppress(Exception):
                await cleanup_staged_attachments(self.staged)


async def _arrived(session_id: str):
    from cognitrix.sessions.base import Session

    deadline = time.monotonic() + ARRIVE_WAIT_S
    while True:
        session = await Session.get(session_id)
        if session is not None or time.monotonic() >= deadline:
            return session
        await asyncio.sleep(0.25)


_SETTLING: set[asyncio.Task] = set()


async def _settle_when_done(run: Any, attached: _Attached) -> None:
    """Once the turn is over: keep what it took in, or roll it back."""
    with contextlib.suppress(Exception):
        async for _event in run.follow():
            pass
    await attached.settle()


@op('chat_turn')
async def _chat_turn(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    from cognitrix.agents import Agent
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.sessions.agent_chats import run_in_background

    svc = sync()
    if svc is None:
        raise CallError('refused', 'This device is no longer in your device group.')
    owner = str(svc.engine.owner)
    sid = str(args.get('session_id') or '')
    text = args.get('text')
    if not sid or not isinstance(text, str):
        raise CallError('refused', 'Nothing to run.')
    session = await _arrived(sid)
    me = svc.home.identity().name
    if session is None:
        raise CallError('missing', f'This chat hasn\'t reached {me} yet. Send the message again in a moment.')
    if str(getattr(session, 'user_id', '') or '') != owner or not _synced(session):
        raise CallError('refused', 'This chat can\'t run on another device.')
    running = chat_runs.get_run(owner, sid)
    if running is not None and running.running:
        raise CallError('busy', f'This chat is already running on {me}.')
    agent = await Agent.get(str(session.agent_id))
    if agent is None:
        raise CallError('missing', f'This chat\'s agent hasn\'t reached {me} yet.')

    effort = args.get('reasoning_effort')
    fast = args.get('fast_mode')
    timezone = args.get('timezone')
    model = args.get('chat_model') if isinstance(args.get('chat_model'), dict) else None

    def setup() -> None:
        from cognitrix.common.clock import clean_timezone, client_timezone
        from cognitrix.providers.base import normalize_reasoning_effort, turn_fast_mode, turn_reasoning_effort

        if effort:
            turn_reasoning_effort.set(normalize_reasoning_effort(effort) or None)
        if isinstance(fast, bool):
            turn_fast_mode.set(fast)
        if timezone:
            client_timezone.set(clean_timezone(timezone) or client_timezone.get())
        if model and agent.llm is not None:
            # A model picked in the chat box for this message.
            from cognitrix.providers.base import build_turn_llm, turn_llm_override

            turn_llm_override.set((agent.llm.id, build_turn_llm(agent.llm, model.get('provider'), model.get('model'))))

    # Sent here to run here: never routed again from a "Runs on" that the
    # sender changed and sync hasn't brought yet.
    object.__setattr__(session, 'runs_on', svc.home.identity().id)
    from cognitrix.media import MediaOwnership
    from cognitrix.tools.utils import ToolExecutionContext, signed_in_host_process_mode

    attached = _Attached(MediaOwnership(session_id=sid, user_id=owner, agent_id=str(agent.id)))
    files = args.get('files') if isinstance(args.get('files'), list) else []
    try:
        await attached.take(owner, sid, files, args)
        tool_context = ToolExecutionContext(
            session_id=sid, user_id=owner, agent_id=str(agent.id),
            document_capabilities=await attached.capabilities(),
            selected_image_artifact_id=attached.selected.id if attached.selected is not None else None,
            host_process_mode=signed_in_host_process_mode(),
        )
    except BaseException:
        await attached.settle()
        raise
    base_setup = setup

    def setup() -> None:
        from cognitrix.media.context import MediaTurnContext, set_media_turn_context

        base_setup()
        set_media_turn_context(MediaTurnContext(
            ownership=attached.ownership, current_images=list(attached.images),
            selected_image=attached.selected, vision_data_uri_cache={},
        ))

    run = run_in_background(owner, agent, session, text, setup=setup, tool_context=tool_context,
                            attachments=attached.attachments())
    run.started_by_agent = False  # the person's own turn, sent from another device
    try:
        async for event in run.follow():
            if event is chat_runs.IDLE:
                await send({'type': IDLE})
                continue
            if not run.running and run.events and event is run.events[-1]:
                break  # the turn's last event: the answer to this call
            await send(event)
    except asyncio.CancelledError:
        if run.stop is not None:
            run.stop()
        raise
    finally:
        if attached.staged is not None or attached.promoted is not None:
            task = asyncio.create_task(_settle_when_done(run, attached))
            _SETTLING.add(task)
            task.add_done_callback(_SETTLING.discard)
    terminal = dict(run.events[-1]) if run.events else {'type': 'turn_complete', 'content': ''}
    if run.status == 'complete':
        from cognitrix.sessions.agent_chats import last_reply

        terminal['reply'] = last_reply(session)  # what an agent that started the chat reads
    return terminal


@op('approval')
async def _approval(peer: str, args: dict[str, Any], send) -> bool:
    from cognitrix.safety.approval_gate import resolve_web_approval

    svc = sync()
    if svc is None:
        return False
    remember_app = args.get('remember_app')
    grant = args.get('grant')
    return bool(resolve_web_approval(
        str(args.get('request_id') or ''), approved=bool(args.get('approved')), user_key=str(svc.engine.owner),
        remember=bool(args.get('remember')), remember_shell=bool(args.get('remember_shell')),
        remember_app=remember_app if remember_app in ('chat', 'always') else None,
        always=bool(args.get('always')), grant=grant if grant in ('chat', 'agent', 'once') else None, sid='',
    ))


@op('question')
async def _question(peer: str, args: dict[str, Any], send) -> bool:
    from cognitrix.questions.broker import resolve_question
    from cognitrix.questions.models import QuestionAction

    svc = sync()
    if svc is None:
        return False
    try:
        action = QuestionAction(args.get('action'))
    except (TypeError, ValueError):
        return False
    return bool(await resolve_question(
        str(args.get('request_id') or ''), str(svc.engine.owner), action,
        option_id=args.get('option_id'), text=args.get('text'), answers=args.get('answers'),
    ))
