"""Which device of the group runs a chat's turns.

A chat's turn runs on the device the message is sent from, unless the chat
picked another one (in the chat box computer chip, ``Session.runs_on``). Then the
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
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from cognitrix.devices.calls import CallError, op, serving_device

logger = logging.getLogger('cognitrix.devices')

HOLD_S = 180  # a turn's hold lapses this long after the device last said so
BEAT_S = 60
IDLE = '_idle'
RESOLVED = ('approval_resolved', 'question_resolved', 'question_answered')

@dataclass(frozen=True)
class RemotePrompt:
    device: str
    answer_on_device: str | None

    def requires_runner(self, kind: str, args: dict[str, Any]) -> bool:
        # A denial or cancellation needs neither a device identity nor a secret.
        declined = args.get('approved') is False if kind == 'approval' else args.get('action') == 'cancel'
        return bool(self.answer_on_device) and not declined


# A browser on a shared install may only answer its own requests of the given kind.
REMOTE_REQUESTS: dict[tuple[str, str, str], RemotePrompt] = {}


def sync():
    """The running device sync, when this install is in a device group."""
    from cognitrix.devices import service as service_module

    svc = serving_device.get() or service_module._service  # noqa: SLF001 - never start one from here
    if svc is None or svc.engine is None:
        return None
    return svc


# How to run a chat where the message is sent from again (the computer chip's usual computer).
PICK_HERE = 'pick Sandbox or This Computer in the chat box computer chip'
PICK_HERE_SENTENCE = 'To run it on this device, pick Sandbox or This Computer in the chat box computer chip.'


def this_device() -> str:
    svc = sync()
    return svc.home.identity().id if svc is not None else ''


def members() -> dict[str, dict[str, Any]]:
    svc = sync()
    if svc is None:
        return {}
    return {d['id']: d for d in svc.engine.devices() if not d.get('removed_at')}


_UNREACHABLE_CLAIM_CODES = frozenset({'offline', 'timeout', 'interrupted', 'unknown'})


def _is_swarm_worker(session: Any) -> bool:
    started = getattr(session, 'started_by', None)
    return isinstance(started, dict) and bool(started.get('swarm_id') or started.get('via') == 'swarm')


def can_run_on_device(session: Any) -> bool:
    from cognitrix.devices.chats import _personal

    svc = sync()
    return svc is not None and _personal(session, svc.engine.owner) and not _is_swarm_worker(session)


def runs_elsewhere(session: Any) -> str | None:
    """The other device this chat's turns run on, or None for this one."""
    target = str(getattr(session, 'runs_on', '') or '')
    if not target or not can_run_on_device(session) or target == this_device():
        return None
    # A removed member is still a saved pin until the owner clears it.
    # Forwarding reports that condition before attempting any work.
    return target


def _recent_holder(session: Any) -> str | None:
    holder = str(getattr(session, 'turn_on', '') or '')
    try:
        at = float(getattr(session, 'turn_at', None) or 0)
    except (TypeError, ValueError):
        at = 0
    if not holder or time.time() - at >= HOLD_S or not can_run_on_device(session):
        return None
    return holder if holder in members() else None


def held_elsewhere(session: Any) -> str | None:
    """Another device running a turn of this chat right now, or None."""
    holder = _recent_holder(session)
    return holder if holder != this_device() else None


def validate_pick(session: Any, value: Any) -> str | None:
    """Check an explicit selection before saving it or dispatching a turn."""
    if value is None or value == '':
        return None
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError('Invalid device selection.')
    if not can_run_on_device(session):
        raise ValueError('Only a personal, synced chat can be pinned to a device.')
    if value not in members():
        raise ValueError('That device is no longer in your device group. Choose another device.')
    if getattr(session, 'computer', None) and value != this_device():
        raise ValueError('Clear the paired computer before pinning this chat to another device.')
    return value


def name_of(device_id: str) -> str:
    row = members().get(device_id) or {}
    return str(row.get('name') or 'another device')


def traits_of(device_id: str) -> dict[str, str]:
    """A group device's platform, role ('server' or 'desktop') and form
    ('laptop', 'desktop' or 'unknown'), from its synced row. This device fills
    in what its row doesn't say yet; another device's gaps stay out."""
    import platform as _platform

    from cognitrix.devices import service

    row = members().get(device_id) or {}
    traits = {'platform': str(row.get('platform') or ''), 'role': str(row.get('role') or ''),
              'form': str(row.get('form') or '')}
    if device_id == this_device():
        role = traits['role'] or service.device_role()
        traits = {'platform': traits['platform'] or _platform.system() or '', 'role': role,
                  'form': traits['form'] or service.device_form(role)}
    return {k: v for k, v in traits.items() if v}


async def _mark(session: Any, device: str | None, *, releasing: str | None = None) -> None:
    from cognitrix.sessions.base import Session

    at = time.time() if device else None
    # The turn saves the chat as a whole too: it carries the same values.
    object.__setattr__(session, 'turn_on', device)
    object.__setattr__(session, 'turn_at', at)
    if getattr(session, 'id', None):
        query = {'id': str(session.id)}
        if releasing:
            query['turn_on'] = releasing
        await Session.update_one(query, {'turn_on': device, 'turn_at': at})


def _reserve(svc, sid: str, holder: str, token: str, *, local: bool = False) -> str | None:
    now = time.monotonic()
    # Expire abandoned remote reservations, even if their chat is never opened again.
    for key, (_, _, until) in list(svc.turn_claims.items()):
        if until <= now:
            del svc.turn_claims[key]
    current = svc.turn_claims.get(sid)
    if current and current[:2] != (holder, token):
        # Only one task on a device may acquire votes. If that device
        # restarted, its new turn can replace its own abandoned peer vote.
        if local or current[0] != holder:
            return current[0]
    svc.turn_claims[sid] = (holder, token, float('inf') if local else now + HOLD_S)
    return None


def _release(svc, sid: str, holder: str, token: str) -> None:
    current = svc.turn_claims.get(sid)
    if current and current[:2] == (holder, token):
        del svc.turn_claims[sid]


@op('turn_claim')
async def _turn_claim(peer: str, args: dict[str, Any], send) -> str | None:
    svc = sync()
    sid, token = args.get('session_id'), args.get('token')
    if svc is None or not isinstance(sid, str) or not 0 < len(sid) <= 128 \
            or not isinstance(token, str) or len(token) != 32:
        raise CallError('refused', 'Invalid turn reservation.')
    if args.get('release') is True:
        _release(svc, sid, peer, token)
        return None
    return _reserve(svc, sid, peer, token)


@contextlib.asynccontextmanager
async def hold(session: Any):
    """Reserve a chat on the connected devices before executing its turn.

    All contenders acquire the same devices in device-id order. A disconnected
    device can work offline once its last observed foreign hold expires.
    """
    from cognitrix.sessions import runs as chat_runs

    run = chat_runs.current_run.get()
    expected = run.expected_history_revision if run and run.session_id == str(session.id) else None
    if not can_run_on_device(session):
        if expected is not None:
            raise CallError('refused', 'This chat can no longer run on this device.')
        yield
        return
    from cognitrix.sessions.base import Session

    svc = sync()
    sid, me = str(session.id), svc.home.identity().id
    stored = await Session.get(sid)
    holder = held_elsewhere(stored if stored is not None else session)
    if holder:
        raise CallError('busy', busy_text(holder))

    token = uuid.uuid4().hex
    args = {'session_id': sid, 'token': token}
    contacted: set[str] = set()
    timed_out: set[str] = set()
    marked = False
    heartbeat = None
    owner_task = asyncio.current_task()

    def online_peers() -> set[str]:
        return {peer for peer, channel in svc.channels.items() if channel.supports_calls}

    async def claim(peer: str) -> str | None:
        if peer == me:
            return _reserve(svc, sid, me, token, local=True)
        was_contacted = peer in contacted
        contacted.add(peer)
        try:
            conflict = await svc.call(peer, 'turn_claim', args, timeout=5)
        except CallError as exc:
            if exc.code == 'unknown' or (exc.code == 'offline' and not was_contacted):
                contacted.discard(peer)
            elif exc.code in ('timeout', 'interrupted'):
                timed_out.add(peer)
            raise
        timed_out.discard(peer)
        return conflict

    async def beat() -> None:
        while True:
            await asyncio.sleep(BEAT_S)
            for peer in sorted(online_peers()):
                try:
                    conflict = await claim(peer)
                    if conflict and conflict < me:
                        # Two offline turns met. Both sides choose the same
                        # survivor; the higher device id gives up its turn.
                        if owner_task is not None:
                            owner_task.cancel()
                        return
                except CallError:
                    logger.debug('Could not renew turn reservation on %s', peer, exc_info=True)
            try:
                await _mark(session, me)
            except Exception:
                logger.warning('Could not refresh the turn hold for %s', sid, exc_info=True)

    if sid in svc.local_turns:
        raise CallError('busy', busy_text(me))
    svc.local_turns.add(sid)
    try:
        for peer in sorted({me, *online_peers()}):
            try:
                conflict = await claim(peer)
            except CallError as exc:
                if peer == me or exc.code not in _UNREACHABLE_CLAIM_CODES:
                    raise
                logger.warning('Could not confirm turn reservation on %s (%s); continuing locally', peer, exc.code)
                continue
            if conflict:
                raise CallError('busy', busy_text(conflict))
        marked = True
        await _mark(session, me)
        if expected is not None:
            # Another turn can finish during agent lookup or peer admission.
            # Check the committed history while we own every reservation.
            latest = await Session.get(sid)
            if not can_run_on_device(latest) or latest.agent_id != session.agent_id or _history_revision(latest) != expected:
                raise CallError('refused', 'The chat changed while waiting to run. Reopen it before sending.')
        heartbeat = asyncio.create_task(beat())
        yield
    finally:
        try:
            if heartbeat is not None:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            if marked:
                await _mark(session, None, releasing=me)
        finally:
            svc.local_turns.discard(sid)
            _release(svc, sid, me, token)
            # A timed-out acquire may still have reached the other device.
            # Release this token only; a lost release expires on that peer.
            await asyncio.gather(*(svc.call(peer, 'turn_claim', {**args, 'release': True},
                                            timeout=2 if peer in timed_out else 5)
                                   for peer in contacted if peer in svc.channels), return_exceptions=True)


def busy_text(device: str) -> str:
    return (f'This chat is running on {name_of(device)} right now. Wait for it to finish, '
            'or stop it there.')


async def forward(device: str, session: Any, text: str, emit: Callable[[dict[str, Any]], Awaitable[None]],
                  options: dict[str, Any] | None = None, *, media: bool = False) -> dict[str, Any]:
    """Run this turn of ``session`` on ``device``. Its output goes to ``emit``
    as it comes; returns the turn's last event (turn_complete, turn_stopped
    or error). Cancelling this stops the turn there. ``media``: pictures or
    files go with it (``chat_turn_media``, which a device too old to take
    them refuses rather than running the text alone)."""
    svc = sync()
    sid = str(session.id)
    if svc is None:
        return {'type': 'error', 'content': 'This device is no longer in a device group.', 'session_id': sid}
    if device not in members():
        return {'type': 'error', 'content': 'The device pinned to this chat is no longer in your group. '
                f'{PICK_HERE_SENTENCE}', 'session_id': sid}
    from cognitrix.sessions import runs as chat_runs

    mirror = chat_runs.get_run(str(session.user_id), sid)
    steering = {}
    if mirror is not None and mirror.running:
        mirror.remote_device = device
        steering['steering_run_id'] = mirror.run_id
    name = name_of(device)
    # The sync barrier sends this save and waits for the destination to apply it.
    await session.save()

    owner = str(session.user_id)
    asked: dict[tuple[str, str, str], RemotePrompt] = {}

    async def on_event(event: Any) -> None:
        if not isinstance(event, dict) or event.get('type') == IDLE:
            return
        request_id = str(event.get('request_id') or '')
        event_type = event.get('type')
        if request_id and event_type in ('approval_request', 'question_request'):
            from cognitrix.safety.approval_gate import DEVICE_BOUND_CATEGORIES

            # Sign-ins, signed-device, and app-control approvals belong to the runner's installation.
            runner_only = bool(
                event.get('secret')
                or (DEVICE_BOUND_CATEGORIES & set(event.get('categories') or ()))
            )
            prompt = RemotePrompt(device, name if runner_only else None)
            key = (owner, event_type.removesuffix('_request'), request_id)
            REMOTE_REQUESTS[key] = asked[key] = prompt
            if runner_only:
                event = {**event, 'answer_on_device': name}
        elif request_id and event_type in RESOLVED:
            key = (owner, event_type.partition('_')[0], request_id)
            prompt = asked.pop(key, None)
            if prompt is not None and REMOTE_REQUESTS.get(key) is prompt:
                REMOTE_REQUESTS.pop(key)
        await emit(event)

    # Folders picked there go only to a device that applies them (devices/folders.py).
    with_folders = 'device_folders' in (options or {})
    name_op = ('chat_turn_media' if media else 'chat_turn') + ('_folders' if with_folders else '')
    try:
        terminal = await svc.call(device, name_op, {
            **(options or {}), **steering, 'session_id': sid, 'agent_id': str(session.agent_id),
            'history_revision': _history_revision(session), 'text': text,
            # Where the tools work, as picked on this device: picking a device
            # in the computer chip is one choice, so the receiver doesn't use
            # a computer it saved for the chat itself (_follow_computer).
            'computer': getattr(session, 'computer', None) or None,
        }, on_event=on_event, timeout=120, sync_first=True)
    except CallError as exc:
        if exc.code == 'offline':
            content = (f'{name} is offline, so this message wasn\'t run. To run it here, {PICK_HERE}, '
                       f'or send it again once {name} is back.')
        elif exc.code == 'unknown' and with_folders:
            content = (f'{name} needs an update before it can use folders picked from here. '
                       f'Update it, or {PICK_HERE}.')
        elif exc.code == 'unknown' and media:
            content = (f'{name} needs an update before it can take pictures and files sent from here. '
                       f'Update it, or {PICK_HERE}.')
        elif exc.code == 'unknown':
            content = f'{name} needs an update before it can run turns sent from here.'
        else:
            content = exc.message
        return {'type': 'error', 'content': content, 'session_id': sid}
    finally:
        for key, prompt in asked.items():
            if REMOTE_REQUESTS.get(key) is prompt:
                REMOTE_REQUESTS.pop(key)
    if not isinstance(terminal, dict) or not terminal.get('type'):
        terminal = {'type': 'turn_complete', 'content': ''}
    return {**terminal, 'session_id': sid}


def pending_remote(owner: str, kind: str, request_id: str) -> RemotePrompt | None:
    """The remote request visible to this locally authenticated user."""
    return REMOTE_REQUESTS.get((owner, kind, request_id))


async def answer(owner: str, kind: str, request_id: str, args: dict[str, Any]) -> bool:
    """Send an answer to an approval or question that another device's turn
    asked for. False when it isn't one, or that device is gone."""
    prompt = pending_remote(owner, kind, request_id)
    svc = sync()
    if not prompt or prompt.requires_runner(kind, args) or svc is None or owner != str(svc.engine.owner):
        return False
    try:
        ok = bool(await svc.call(prompt.device, kind, {**args, 'request_id': request_id}))
    except CallError as exc:
        if exc.code == 'conflict':
            raise
        return False
    if ok and (kind != 'question' or args.get('action') != 'stop_timer'):
        if pending_remote(owner, kind, request_id) is prompt:
            REMOTE_REQUESTS.pop((owner, kind, request_id))
    return ok


async def mark_approval_seen(owner: str, request_id: str) -> bool:
    prompt = pending_remote(owner, 'approval', request_id)
    svc = sync()
    if not prompt or svc is None or owner != str(svc.engine.owner):
        return False
    if prompt.answer_on_device:
        return True  # keep notifying the runner where this card must be answered
    try:
        return bool(await svc.call(prompt.device, 'approval_seen', {'request_id': request_id}))
    except CallError:
        return False


# -- on the device that runs it ------------------------------------------------


class _Upload:
    """An attachment fetched from the sending device, read like an upload."""

    def __init__(self, data: bytes, filename: str, content_type: str):
        self._data = data
        self._at = 0
        self.filename = filename
        self.content_type = content_type

    async def read(self, size: int = -1) -> bytes:
        end = len(self._data) if size is None or size < 0 else self._at + size
        piece = self._data[self._at:end]
        self._at += len(piece)
        return piece

    async def close(self) -> None:
        self._data = b''


class _Attached:
    """Pictures and files that came with a message from another device,
    fetched from it a piece at a time (devices/files.py) and taken in as if
    they were uploaded here (media/staging.py), with the same adopt-or-roll-back
    care as a message sent here (utils/sse.py)."""

    def __init__(self, ownership: Any):
        self.ownership = ownership
        self.staged = None
        self.promoted = None
        self.adopted = False
        self.adoption: asyncio.Task | None = None
        self.images: list = []
        self.selected = None
        self.kept_images: list = []
        self.kept_selected = None

    async def take(self, peer: str, owner: str, session: Any, args: dict[str, Any], send) -> None:
        from fastapi import HTTPException

        from cognitrix.devices import files as group_files
        from cognitrix.media import MediaError, media_assets
        from cognitrix.media.staging import (
            MAX_UPLOAD_COUNT,
            MAX_UPLOAD_FILE_BYTES,
            MAX_UPLOAD_TOTAL_BYTES,
            promote_staged_attachments,
            stage_upload_files,
        )

        listing = args.get('files')
        listing = listing if isinstance(listing, list) else []
        token = args.get('files_token')
        sizes = [f.get('size') if isinstance(f, dict) else None for f in listing]
        if len(listing) > MAX_UPLOAD_COUNT or (listing and not isinstance(token, str)) \
                or any(not isinstance(n, int) or isinstance(n, bool) or not 0 <= n <= MAX_UPLOAD_FILE_BYTES
                       for n in sizes) or sum(n for n in sizes if isinstance(n, int)) > MAX_UPLOAD_TOTAL_BYTES:
            raise CallError('refused', 'The pictures or files sent with it are over the upload limits.')
        try:
            if listing:
                said = time.monotonic()

                async def still_here() -> None:
                    # The sender waits for this turn's events: pieces coming
                    # in count as signs of life.
                    nonlocal said
                    if time.monotonic() - said >= 10:
                        said = time.monotonic()
                        await send({'type': IDLE})

                uploads = []
                for index, item in enumerate(listing):
                    data = await group_files.receive_bytes(
                        peer, 'attachment_file', {'token': token, 'index': index}, sizes[index], still_here)
                    uploads.append(_Upload(data, str(item.get('name') or 'file'),
                                           str(item.get('mime') or 'application/octet-stream')))
                self.staged = await stage_upload_files(uploads, user_key=owner, stream_id=f'device-{session.id}')
                self.promoted = await promote_staged_attachments(self.staged, self.ownership)
                self.images = list(self.promoted.image_refs)
            artifact_id = args.get('edit_source_artifact_id')
            index = args.get('edit_source_image_index')
            if artifact_id is not None and index is not None:
                raise CallError('refused', 'Select exactly one picture to edit.')
            if artifact_id is not None:
                if not isinstance(artifact_id, str) or not artifact_id:
                    raise CallError('refused', 'The picture picked to edit is unavailable.')
                self.selected = await media_assets.resolve_ref(artifact_id, self.ownership)
            elif index is not None:
                if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(self.images):
                    raise CallError('refused', 'The picture picked to edit is unavailable.')
                self.selected = self.images[index]
            if not listing:
                # Answering a kept turn again (edit, regenerate): its pictures
                # come back for this turn only, from the chat's own history,
                # as on the device it was sent from (utils/sse.py). They are
                # fetched from the device that has them when looked at.
                from cognitrix.utils.sse import _kept_turn_image_ids

                kept_ids, kept_selected = _kept_turn_image_ids(session)
                for image_id in kept_ids:
                    try:
                        self.kept_images.append(await media_assets.resolve_ref(image_id, self.ownership))
                    except Exception:  # noqa: BLE001 - deleted or not this chat's: left out
                        logger.debug('Kept image %s is unavailable', image_id, exc_info=True)
                if kept_selected and self.selected is None:
                    try:
                        self.kept_selected = await media_assets.resolve_ref(kept_selected, self.ownership)
                    except Exception:  # noqa: BLE001
                        logger.debug('Kept edit source %s is unavailable', kept_selected, exc_info=True)
        except HTTPException as exc:
            raise CallError('refused', str(exc.detail)) from exc
        except MediaError as exc:
            raise CallError('refused', f'The pictures or files sent with it couldn\'t be taken in: {exc}') from exc

    @property
    def edit_source(self):
        return self.selected or self.kept_selected

    def mark_adopted(self) -> None:
        """The turn saved the message with them: they stay. The sending
        browser hears which pictures they became, as for a message sent there."""
        from cognitrix.media.documents import document_assets
        from cognitrix.media.staging import release_promoted_attachment_reservation
        from cognitrix.sessions import runs as chat_runs

        if self.adopted or self.promoted is None:
            return
        self.adopted = True
        release_promoted_attachment_reservation(self.promoted)
        ids = [str(item['id']) for item in self.promoted.document_paths if item.get('id')]
        if ids:
            self.adoption = asyncio.create_task(document_assets.mark_documents_adopted(ids, self.ownership))
        run = chat_runs.current_run.get()
        if run is not None:
            run.record({'type': 'attachments_ingested',
                        'artifacts': [item.model_dump() for item in self.promoted.image_refs],
                        'document_count': len(self.promoted.document_paths),
                        'session_id': self.ownership.session_id})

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

    async def settle(self) -> BaseException | None:
        """Keep what the turn adopted, roll back the rest. Returns the error
        of a failed adoption or cleanup (the turn's result is then an error)."""
        from cognitrix.media.staging import cleanup_staged_attachments, rollback_promoted_attachments

        failed: BaseException | None = None
        if self.adoption is not None:
            try:
                await self.adoption
            except BaseException as exc:  # noqa: BLE001 - reported to the sender
                logger.error('Document adoption failed after a turn from another device', exc_info=exc)
                failed = exc
        if self.promoted is not None and not self.adopted:
            try:
                await rollback_promoted_attachments(self.promoted, self.ownership)
            except Exception as exc:  # noqa: BLE001
                logger.exception('Could not roll back attachments of a turn from another device')
                failed = failed or exc
        if self.staged is not None:
            try:
                await cleanup_staged_attachments(self.staged)
            except Exception as exc:  # noqa: BLE001
                logger.exception('Could not clean up attachments of a turn from another device')
                failed = failed or exc
        self.staged = self.promoted = self.adoption = None
        return failed


def _history_revision(session: Any) -> str:
    from cognitrix.devices.chat_merge import item_hash

    return item_hash(getattr(session, 'chat', None) or [])


_SETTLING: set[asyncio.Task] = set()


async def _settle_when_done(run: Any, attached: _Attached) -> None:
    """A turn stopped from the sender: once it is over, keep what it took in,
    or roll it back."""
    with contextlib.suppress(Exception):
        async for _event in run.follow():
            pass
    await attached.settle()


async def _follow_computer(session: Any, owner: str, value: Any) -> None:
    """Use the computer the sender's chip shows for this chat. The sender's
    usual computer, or this device lent to it, is this device's usual one
    here. Another of the group's devices lent as a computer is kept when it
    lends itself here too. Anything else (a linked browser, a PC known only
    there) belongs to the sender's install: the usual computer is used here.
    The chat's computer is this device's own field, so the save stays here."""
    from cognitrix.devices.computer import is_group_device, peer_of

    target = value if isinstance(value, str) and 0 < len(value) <= 64 else None
    if target and is_group_device(target) and peer_of(target) != this_device():
        from cognitrix.computer.paired import is_browser
        from cognitrix.computer.paired.store import device_of

        try:
            device = await device_of(owner, target)
        except Exception:  # noqa: BLE001 - not known here: the usual computer
            logger.debug('Could not look up the computer %s', target, exc_info=True)
            device = None
        if device is None or is_browser(device):
            target = None
    elif target:
        target = None
    if str(getattr(session, 'computer', None) or '') == str(target or ''):
        return
    from cognitrix.browser.act import without_sites
    from cognitrix.sessions.base import Session

    granted = without_sites(getattr(session, 'granted_access', None))
    await Session.update_one({'id': str(session.id)}, {'computer': target, 'granted_access': granted})
    session.computer = target
    session.granted_access = granted
    mark = getattr(session, 'mark_saved', None)
    if callable(mark):
        mark('computer')


@op('chat_turn')
@op('chat_turn_media')
@op('chat_turn_folders')
@op('chat_turn_media_folders')
async def _chat_turn(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    from cognitrix.agents.access import find_visible_agent
    from cognitrix.session_ownership import OwnershipError, require_active_owned
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.sessions.agent_chats import run_in_background
    from cognitrix.sessions.base import Session

    svc = sync()
    if svc is None:
        raise CallError('refused', 'This device is no longer in your device group.')
    owner = str(svc.engine.owner)
    sid = str(args.get('session_id') or '')
    text = args.get('text')
    if not sid or not isinstance(text, str):
        raise CallError('refused', 'Nothing to run.')
    session = await Session.get(sid)
    me = svc.home.identity().name
    if session is None:
        raise CallError('missing', f'This chat hasn\'t reached {me} yet. Send the message again in a moment.')
    if not can_run_on_device(session):
        raise CallError('refused', 'This chat can\'t run on another device.')
    requested_agent = str(args.get('agent_id') or '')
    agent_id = str(session.agent_id)
    if requested_agent != agent_id and (
            not requested_agent or await asyncio.to_thread(svc.engine.agent_id, requested_agent) != agent_id):
        raise CallError('refused', f'The agent for this chat differs on {me}. Reopen the chat and try again.')
    if _history_revision(session) != args.get('history_revision'):
        raise CallError('refused', f'The chat history changed during sync with {me}. Reopen it before sending.')
    try:
        await require_active_owned(sid, owner, agent_id)
    except OwnershipError as exc:
        raise CallError('refused', f'This chat is no longer available on {me}.') from exc
    agent = await find_visible_agent(owner, agent_id=agent_id)
    if agent is None:
        raise CallError('refused', f'This chat\'s agent is unavailable to you on {me}.')
    if 'computer' in args:
        await _follow_computer(session, owner, args.get('computer'))
    if 'device_folders' in args:
        # A new chat's folders, picked from this device's folders on the sender.
        from cognitrix.devices.folders import checked

        await session.set_folders(checked(session, args['device_folders']))

    effort = args.get('reasoning_effort')
    fast = args.get('fast_mode')
    service_tier = args.get('service_tier')
    action_pacing = args.get('action_pacing')
    timezone = args.get('timezone')
    model = args.get('chat_model') if isinstance(args.get('chat_model'), dict) else None
    if model and agent.llm is not None:
        # Picked on another device: checked here, with this device's keys and CLIs.
        from cognitrix.providers.base import build_turn_llm

        try:
            build_turn_llm(agent.llm, model.get('provider'), model.get('model'))
        except ValueError as exc:
            raise CallError('refused', f'{exc} (on {me})') from None
    if model is not None:
        # The chat box's model is the chat's model here too ({}: the agent's own).
        from cognitrix.providers import chat_model as _chat_model

        _chat_model.remember(session, agent, model or None)
    attended = args.get('attended')
    caller_limit = args.get('caller_limit')
    if not isinstance(attended, bool) or not isinstance(caller_limit, str) or (attended and caller_limit):
        raise CallError('refused', 'The device did not send a valid turn origin and caller permissions.')
    recovery_kind = 'web' if attended else 'agent' if args.get('recovery_kind') == 'agent' else ''

    def setup() -> None:
        from cognitrix.common.clock import clean_timezone, client_timezone
        from cognitrix.computer.pacing import PACING_NAMES, normalize_pacing, turn_action_pacing
        from cognitrix.providers.base import (
            normalize_reasoning_effort,
            normalize_service_tier,
            turn_fast_mode,
            turn_reasoning_effort,
            turn_service_tier,
        )

        if effort:
            turn_reasoning_effort.set(normalize_reasoning_effort(effort) or None)
        if isinstance(fast, bool):
            turn_fast_mode.set(fast)
        if service_tier:
            turn_service_tier.set(normalize_service_tier(service_tier) or None)
        if action_pacing:
            pacing_val = (
                normalize_pacing(action_pacing)
                if isinstance(action_pacing, str) and action_pacing.strip().lower() in PACING_NAMES
                else None
            )
            turn_action_pacing.set(pacing_val)
        if timezone:
            client_timezone.set(clean_timezone(timezone) or client_timezone.get())
        if attended and args.get('swarm') in (True, 'default'):
            from cognitrix.tools.swarm import swarm_requested

            swarm_requested.set(args['swarm'])
        if attended and args.get('active_view'):
            from cognitrix.app_control.active_view import sanitize_active_view, turn_active_view

            turn_active_view.set(sanitize_active_view(args.get('active_view')))
        if model and agent.llm is not None:
            # A model picked in the chat box for this message.
            from cognitrix.providers.base import build_turn_llm, turn_llm_override

            turn_llm_override.set((agent.llm.id, build_turn_llm(agent.llm, model.get('provider'), model.get('model'))))

    from cognitrix.media import MediaOwnership
    from cognitrix.tools.utils import ToolExecutionContext, signed_in_host_process_mode

    # Pictures and files sent with the message, fetched from the sender and
    # taken in as if uploaded here (only with chat_turn_media: an older device
    # refuses that op instead of running the text alone).
    attached = _Attached(MediaOwnership(session_id=sid, user_id=owner, agent_id=agent_id))
    try:
        await attached.take(peer, owner, session, args, send)
        edit_source = attached.edit_source
        tool_context = ToolExecutionContext(
            session_id=sid, user_id=owner, agent_id=agent_id,
            document_capabilities=await attached.capabilities(),
            selected_image_artifact_id=edit_source.id if edit_source is not None else None,
            host_process_mode=signed_in_host_process_mode(),
        )
    except BaseException:
        await attached.settle()
        raise
    base_setup = setup

    def setup() -> Any:
        from cognitrix.media.context import MediaTurnContext, set_media_turn_context

        result = base_setup()
        set_media_turn_context(MediaTurnContext(
            ownership=attached.ownership, current_images=[*attached.images, *attached.kept_images],
            selected_image=attached.edit_source, vision_data_uri_cache={},
        ))
        return result

    try:
        run = run_in_background(owner, agent, session, text, setup=setup, tool_context=tool_context,
                                force_local=True, attended=attended, caller_limit=caller_limit,
                                recovery_kind=recovery_kind, bypass_permissions=args.get('bypass_permissions') is True,
                                attachments=attached.attachments())
    except BaseException as exc:
        await attached.settle()
        if isinstance(exc, chat_runs.RunBusy):
            raise CallError('busy', f'This chat is already running on {me}.') from exc
        raise
    run.expected_history_revision = args['history_revision']
    # The sender owns follow-up delivery. For an agent chat it starts the
    # next turn with its original report-back callback and caller limit.
    run.follows_up = False
    sender_run = args.get('steering_run_id')
    if isinstance(sender_run, str) and 0 < len(sender_run) <= 64:
        run.forwarded_from = (peer, sender_run)
    followed = False
    try:
        async for event in run.follow():
            if event is chat_runs.IDLE:
                await send({'type': IDLE})
                continue
            if not run.running and run.events and event is run.events[-1]:
                break  # the turn's last event: the answer to this call
            await send(event)
        followed = True
    finally:
        # The executor is a separate background task. A failed write to a
        # disconnected peer must stop it just as an explicit cancel does.
        if run.running and run.stop is not None:
            run.stop()
        if not followed and (attached.staged is not None or attached.promoted is not None):
            # Stopped from the sender: settled once the turn is over.
            task = asyncio.create_task(_settle_when_done(run, attached))
            _SETTLING.add(task)
            task.add_done_callback(_SETTLING.discard)
    terminal = dict(run.events[-1]) if run.events else {'type': 'turn_complete', 'content': ''}
    # What the turn took in is kept (or rolled back) before the sender hears
    # it is done, as for a message sent there (utils/sse.py).
    if await attached.settle() is not None:
        from cognitrix.utils.sse import _ATTACHMENT_UNAVAILABLE

        return {'type': 'error', 'content': _ATTACHMENT_UNAVAILABLE}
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


@op('approval_seen')
async def _approval_seen(peer: str, args: dict[str, Any], send) -> bool:
    from cognitrix.safety.approval_alerts import mark_seen

    svc = sync()
    return bool(svc and mark_seen(str(args.get('request_id') or ''), str(svc.engine.owner)))


@op('question')
async def _question(peer: str, args: dict[str, Any], send) -> bool:
    from cognitrix.questions.broker import has_pending_question, pending_secret, resolve_question
    from cognitrix.questions.models import QuestionAction

    svc = sync()
    if svc is None:
        return False
    try:
        action = QuestionAction(args.get('action'))
    except (TypeError, ValueError):
        return False
    request_id = str(args.get('request_id') or '')
    owner = str(svc.engine.owner)
    if action != QuestionAction.CANCEL and pending_secret(request_id, owner):
        return False
    auto_submitted = args.get('auto_submitted')
    if auto_submitted is not None and not isinstance(auto_submitted, bool):
        return False
    if action is not QuestionAction.ANSWER and auto_submitted is not None:
        return False
    auto_submitted_flag = bool(auto_submitted)
    resolved = bool(await resolve_question(
        request_id, owner, action,
        option_id=args.get('option_id'), text=args.get('text'), answers=args.get('answers'),
        auto_submitted=auto_submitted_flag,
    ))
    if (
        not resolved
        and action is QuestionAction.ANSWER
        and auto_submitted_flag
        and has_pending_question(request_id, owner)
    ):
        raise CallError('conflict', 'Auto-submit rejected because the question is still pending.')
    return resolved
