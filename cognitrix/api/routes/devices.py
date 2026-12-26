"""Settings › Devices: this device, the other devices in the person's group,
pairing by code, and removing devices (cognitrix/devices).

Everything here acts on this install only. The devices talk to each other on
their own port (cognitrix/devices/service.py), never through this API.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from cognitrix.common.security import AuthContext, jwt_only
from cognitrix.devices.service import DeviceError, service

my_devices_api = APIRouter(prefix='/devices')


def _user(ctx: AuthContext) -> str:
    user = getattr(ctx, 'user', None)
    user_id = str(getattr(user, 'id', '') or '')
    if not user_id:
        raise HTTPException(status_code=401, detail='Sign in first.')
    return user_id


async def _call(coro):
    try:
        return await coro
    except DeviceError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _view(user_id: str) -> dict[str, Any]:
    out = await service().status(user_id)
    if not out.get('mine'):
        # Another person on this install owns its device group.
        return {'this': out['this'], 'mine': False, 'grouped': out['grouped'], 'devices': [], 'requests': [],
                'join': {}, 'unavailable': out['unavailable']}
    return out


@my_devices_api.get('')
async def get_devices(ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    return await _view(_user(ctx))


class ThisBody(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    public_address: str | None = Field(default=None, max_length=300)
    mirror: bool | None = None
    mirror_budget_mb: int | None = Field(default=None, ge=256, le=1048576)


@my_devices_api.patch('/this')
async def update_this(body: ThisBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    user_id = _user(ctx)
    await _call(service().update_this(
        user_id,
        body.name,
        body.public_address,
        mirror=body.mirror,
        mirror_budget_mb=body.mirror_budget_mb,
    ))
    return await _view(user_id)


@my_devices_api.post('/pair-code')
async def make_pair_code(ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    return await _call(service().make_code(_user(ctx)))


@my_devices_api.delete('/pair-code')
async def cancel_pair_code(ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    user_id = _user(ctx)
    await _call(_owner_only(user_id))
    await service().cancel_codes()
    return {'ok': True}


async def _owner_only(user_id: str) -> None:
    service()._check_owner(user_id)  # noqa: SLF001


@my_devices_api.post('/requests/{request_id}/allow')
async def allow_request(request_id: str, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    user_id = _user(ctx)
    await _call(_owner_only(user_id))
    try:
        service().decide(request_id, True)
    except DeviceError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    return await _view(user_id)


@my_devices_api.post('/requests/{request_id}/deny')
async def deny_request(request_id: str, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    user_id = _user(ctx)
    await _call(_owner_only(user_id))
    try:
        service().decide(request_id, False)
    except DeviceError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    return await _view(user_id)


class JoinBody(BaseModel):
    address: str = Field(max_length=300)
    code: str = Field(max_length=20)
    fresh: bool = False


@my_devices_api.post('/join')
async def join_group(body: JoinBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    return await _call(service().start_join(_user(ctx), body.address, body.code, body.fresh))


@my_devices_api.get('/join')
async def join_status(ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    return service().join_status(_user(ctx))


@my_devices_api.delete('/join')
async def cancel_join(ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    user_id = _user(ctx)
    try:
        service().cancel_join(user_id)
    except DeviceError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    return {'ok': True}


@my_devices_api.post('/find')
async def find_devices(ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    _user(ctx)
    return {'found': await service().find()}


@my_devices_api.post('/sync-now')
async def sync_now(ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    user_id = _user(ctx)
    await _call(_owner_only(user_id))
    service().sync_now()
    return {'ok': True}


@my_devices_api.post('/leave')
async def leave_group(ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    user_id = _user(ctx)
    untold = await _call(service().leave(user_id))
    return {**await _view(user_id), 'untold': untold}


@my_devices_api.delete('/{device_id}')
async def remove_device(device_id: str, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    user_id = _user(ctx)
    await _call(service().remove(user_id, device_id))
    return await _view(user_id)


# -- Use this device as a computer from the group's other devices ----------------


class ComputerBody(BaseModel):
    folders: list[dict[str, Any]] | None = Field(default=None, max_length=50)
    powers: list[str] | None = Field(default=None, max_length=8)
    paused: bool | None = None
    # Stop (and delete) an agent's screen video being made here now.
    stop_recording: bool = False


async def _lender(user_id: str) -> None:
    """Only the group's person, and only where they may run things on this
    install as themselves: a single-person install or its admin."""
    from cognitrix.devices import provider_keys

    svc = service()
    group = svc.home.group()
    if not group or group.get('removed'):
        raise HTTPException(status_code=409, detail='Pair another device first.')
    await _call(_owner_only(user_id))
    if not await provider_keys.may_share(user_id):
        raise HTTPException(status_code=403, detail='Only an admin can lend this install to their devices.')


@my_devices_api.get('/computer')
async def get_computer(ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.devices import computer

    await _lender(_user(ctx))
    return computer.settings()


@my_devices_api.put('/computer')
async def put_computer(body: ComputerBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.devices import computer

    user_id = _user(ctx)
    await _lender(user_id)
    try:
        # On the loop: the group's devices are told of the change from here.
        out = computer.save_settings(folders=body.folders, powers=body.powers, paused=body.paused,
                                     stop_recording=body.stop_recording)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    from cognitrix import audit

    folders = ', '.join(f"{f['path']}{'' if f['writable'] else ' (read only)'}" for f in out['folders']) or 'none'
    audit.record('settings', 'Changed what this device lends to the device group as a computer',
                 user_id=user_id, actor=str(getattr(ctx.user, 'email', '') or ''), outcome='ok',
                 detail=f"Folders: {folders}. Allows: {', '.join(out['powers']) or 'nothing'}."
                        f"{' Paused.' if out['paused'] else ''}"[:500])
    return out


# -- Runs on: which device of the group runs a chat's turns ---------------------


class RunsOnBody(BaseModel):
    # A device id of the group, or null/'' for the device a message is sent from.
    device: str | None = Field(default=None, max_length=64)
    # Sent by the computer chip, where one pick sets both: the chat's computer
    # (a PC or linked browser id, or null for the usual one). Left out: kept.
    computer: str | None = Field(default=None, max_length=64)


async def _runs_on_view(session) -> dict[str, Any]:
    from cognitrix.devices import turns

    held = turns.held_elsewhere(session)
    target = session.runs_on if turns.can_run_on_device(session) else None
    return {'runs_on': target, 'running_on': held,
            'running_on_name': turns.name_of(held) if held else None}


@my_devices_api.get('/chats/{session_id}/runs-on')
async def get_runs_on(session_id: str, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.api.routes.sessions import _load_authorized_session

    _, session = await _load_authorized_session(session_id, ctx)
    return await _runs_on_view(session)


@my_devices_api.put('/chats/{session_id}/runs-on')
async def put_runs_on(session_id: str, body: RunsOnBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """Run this chat's turns on another device of the person's group (from
    its next message), or null to run them where each message is sent from."""
    from cognitrix.api.routes.sessions import _load_authorized_session
    from cognitrix.devices import turns

    _, session = await _load_authorized_session(session_id, ctx)
    if str(getattr(session, 'user_id', '') or '') != _user(ctx):
        raise HTTPException(status_code=403, detail='Only the chat\'s owner can move it to another device.')
    with_computer = 'computer' in body.model_fields_set
    computer = (body.computer or None) if with_computer else getattr(session, 'computer', None)
    if with_computer and computer:
        await _check_chat_computer(session, computer, ctx)
    # Checked against the computer this request leaves the chat with, so both are saved or neither.
    probe = _WithComputer(session, computer) if with_computer else session
    try:
        picked = turns.validate_pick(probe, body.device)
    except ValueError as exc:
        status = 404 if turns.can_run_on_device(session) and body.device not in turns.members() else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    if with_computer and str(session.computer or '') != str(computer or ''):
        from cognitrix.browser.act import without_sites
        from cognitrix.sessions.base import Session

        granted = without_sites(getattr(session, 'granted_access', None))
        await Session.update_one({'id': str(session.id)}, {'computer': computer, 'granted_access': granted})
        session.computer = computer
        session.granted_access = granted
    await session.set_runs_on(picked)
    view = await _runs_on_view(session)
    return {**view, 'computer': getattr(session, 'computer', None) or None} if with_computer else view


class _WithComputer:
    """A chat as it would be with another computer, for checking a pick before saving it."""

    def __init__(self, session: Any, computer: str | None):
        self._session = session
        self.computer = computer

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)


async def _check_chat_computer(session: Any, computer: str, ctx: AuthContext) -> None:
    """The same checks as picking a computer on its own (api/routes/computer_devices.py)."""
    from cognitrix.computer.paired import is_browser
    from cognitrix.computer.paired.store import device_of

    if session.run_id:
        raise HTTPException(status_code=400, detail="A task run's computer can't be changed")
    device = await device_of(_user(ctx), computer)
    if device is None:
        raise HTTPException(status_code=404, detail='No such PC')
    if is_browser(device):
        from cognitrix.browser import companion_on
        if not companion_on():
            raise HTTPException(status_code=400, detail='Linked browsers are switched off on this server')


# ── Folders on another device (devices/folders.py) ──
# A chat that runs on another device works in that device's folders for it.

class FolderPathBody(BaseModel):
    path: str = Field(max_length=4096)


class NewFolderBody(BaseModel):
    parent: str = Field(max_length=4096)
    name: str = Field(max_length=200)


class ChatFoldersBody(BaseModel):
    folders: list[dict[str, Any]]
    # The device the picker showed: an edit never lands on another one.
    device: str = Field(max_length=64)


def _group_device(user_id: str, device_id: str) -> str:
    from cognitrix.devices import turns

    if turns.sync() is None:
        raise HTTPException(status_code=400, detail='This device is not in a device group.')
    try:
        service()._check_owner(user_id)  # noqa: SLF001
    except DeviceError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    if device_id not in turns.members() or device_id == turns.this_device():
        raise HTTPException(status_code=404, detail='That device is not another device of your group.')
    return device_id


async def _on_device(device_id: str, op: str, args: dict[str, Any], *, sync_first: bool = False) -> Any:
    from cognitrix.devices import turns
    from cognitrix.devices.calls import CallError

    try:
        return await turns.sync().call(device_id, op, args, timeout=30, sync_first=sync_first)
    except CallError as exc:
        name = turns.name_of(device_id)
        if exc.code == 'unknown':
            raise HTTPException(status_code=409, detail=f'{name} needs an update before its folders can be '
                                'picked from here.') from None
        status = {'offline': 503, 'interrupted': 503, 'sync': 503, 'missing': 404, 'refused': 403}.get(exc.code, 400)
        raise HTTPException(status_code=status, detail=exc.message) from None


@my_devices_api.get('/{device_id}/folders/browse')
async def browse_device_folders(device_id: str, path: str = '', hidden: bool = False,
                                ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """Subfolders of ``path`` on another device of the group (its folder browser)."""
    device = _group_device(_user(ctx), device_id)
    return await _on_device(device, 'folders_browse', {'path': path, 'hidden': hidden})


@my_devices_api.post('/{device_id}/folders/check')
async def check_device_folder(device_id: str, body: FolderPathBody,
                              ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    device = _group_device(_user(ctx), device_id)
    return await _on_device(device, 'folders_check', {'path': body.path})


@my_devices_api.post('/{device_id}/folders/create')
async def create_device_folder(device_id: str, body: NewFolderBody,
                               ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    device = _group_device(_user(ctx), device_id)
    return await _on_device(device, 'folders_create', {'parent': body.parent, 'name': body.name})


@my_devices_api.get('/{device_id}/folders/defaults')
async def device_folder_defaults(device_id: str, agent_id: str, project_id: str = '',
                                 ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """What a new chat of ``agent_id`` (in ``project_id``) starts with on that device."""
    device = _group_device(_user(ctx), device_id)
    return {**await _on_device(device, 'folders_defaults', {'agent_id': agent_id, 'project_id': project_id}),
            'device': device}


async def _remote_chat(session_id: str, ctx: AuthContext, expected: str) -> tuple[Any, str]:
    from cognitrix.api.routes.sessions import _load_authorized_session
    from cognitrix.devices import turns

    _, session = await _load_authorized_session(session_id, ctx)
    if str(getattr(session, 'user_id', '') or '') != _user(ctx):
        raise HTTPException(status_code=403, detail='Only the chat\'s owner can change its folders on another device.')
    device = turns.runs_elsewhere(session)
    if device is None:
        raise HTTPException(status_code=400, detail='This chat runs on this device: use its own folders.')
    if device != expected:
        # The chat moved to another device since the picker opened.
        raise HTTPException(status_code=409, detail='This chat now runs on another device. Reopen its folders.')
    return session, _group_device(_user(ctx), device)


@my_devices_api.get('/chats/{session_id}/folders')
async def get_device_chat_folders(session_id: str, device: str,
                                  ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """The folders a chat uses on ``device``, the device it runs on
    (``defaults``: what it starts with there while it has none of its own)."""
    session, target = await _remote_chat(session_id, ctx, device)
    # sync_first: a chat made here moments ago reaches that device first.
    out = await _on_device(target, 'chat_folders', {'session_id': str(session.id)}, sync_first=True)
    return {**out, 'device': target}


@my_devices_api.put('/chats/{session_id}/folders')
async def put_device_chat_folders(session_id: str, body: ChatFoldersBody,
                                  ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """Replace a chat's folders on the device it runs on, from its next message."""
    from cognitrix.devices.calls import CallError
    from cognitrix.devices.folders import clean_list

    session, target = await _remote_chat(session_id, ctx, body.device)
    try:
        folders = clean_list(body.folders)
    except CallError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from None
    out = await _on_device(target, 'chat_folders', {'session_id': str(session.id), 'folders': folders}, sync_first=True)
    return {**out, 'device': target}


# ── Continue on another machine (devices/handoff.py) ──
# Move a coding chat's git branch, uncommitted changes, and untracked files to
# another paired device in the person's device group.


class HandoffCreateBody(BaseModel):
    target_device: str = Field(min_length=1, max_length=64)
    source_path: str | None = Field(default=None, max_length=4096)
    target_path: str | None = Field(default=None, max_length=4096)
    include_secrets: bool = False
    stash_on_sender: bool = False
    switch_thread: bool = True


async def _handoff_session(session_id: str, ctx: AuthContext) -> tuple[str, Any]:
    from cognitrix.api.routes.sessions import _load_authorized_session
    from cognitrix.devices import turns

    user_id = _user(ctx)
    _, session = await _load_authorized_session(session_id, ctx)
    if str(getattr(session, 'user_id', '') or '') != user_id:
        raise HTTPException(status_code=403, detail="Only the chat's owner can hand off its working state.")
    if turns.sync() is None:
        raise HTTPException(status_code=400, detail='This device is not in a device group.')
    await _call(_owner_only(user_id))
    if not turns.can_run_on_device(session):
        raise HTTPException(status_code=403, detail='Only a personal, synced chat can be handed off.')
    return user_id, session


@my_devices_api.get('/chats/{session_id}/handoff/inspect')
async def inspect_chat_handoff(
    session_id: str,
    source_path: str | None = None,
    target_device: str | None = None,
    target_path: str | None = None,
    include_secrets: bool = False,
    ctx: AuthContext = Depends(jwt_only),
) -> dict[str, Any]:
    """Preview a chat's transferable git state and optionally inspect a target paired device."""
    from cognitrix.devices import git_handoff, handoff

    user_id, session = await _handoff_session(session_id, ctx)
    if target_device:
        _group_device(user_id, target_device)
    try:
        return await handoff.inspect_handoff(
            user_id,
            session,
            source_path=source_path,
            target_device=target_device,
            target_path=target_path,
            include_secrets=include_secrets,
        )
    except git_handoff.HandoffError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from None


@my_devices_api.post('/chats/{session_id}/handoff')
async def start_chat_handoff(
    session_id: str,
    body: HandoffCreateBody,
    ctx: AuthContext = Depends(jwt_only),
) -> dict[str, Any]:
    """Package and transfer a coding chat's working state to another paired device."""
    from cognitrix import audit
    from cognitrix.devices import git_handoff, handoff

    user_id, session = await _handoff_session(session_id, ctx)
    target = _group_device(user_id, body.target_device)
    actor = str(getattr(ctx.user, 'email', '') or '')
    try:
        result = await handoff.execute_handoff(
            user_id,
            session,
            target_device=target,
            source_path=body.source_path,
            target_path=body.target_path,
            include_secrets=body.include_secrets,
            stash_on_sender=body.stash_on_sender,
            switch_thread=body.switch_thread,
        )
    except git_handoff.HandoffError as exc:
        audit.record(
            'devices',
            'Coding thread handoff failed',
            user_id=user_id,
            actor=actor,
            outcome='error',
            detail=f'{exc.code}: {exc.message}'[:500],
        )
        raise HTTPException(status_code=exc.status, detail=exc.message) from None
    applied = result.get('applied') or {}
    audit.record(
        'devices',
        f"Handed off chat working state to {result.get('target_device_name') or target}",
        user_id=user_id,
        actor=actor,
        outcome='ok',
        detail=(
            f"Branch: {applied.get('branch', '')}. Commits: {applied.get('commit_count', 0)}, "
            f"staged: {applied.get('staged_count', 0)}, unstaged: {applied.get('unstaged_count', 0)}, "
            f"untracked: {applied.get('untracked_count', 0)}. Stashed: {result.get('stashed', False)}."
        )[:500],
    )
    return result


@my_devices_api.get('/handoffs/{handoff_id}')
async def get_handoff_status(
    handoff_id: str,
    ctx: AuthContext = Depends(jwt_only),
) -> dict[str, Any]:
    """Check the status and result of a working-state handoff initiated by the signed-in user."""
    from cognitrix.devices import handoff

    user_id = _user(ctx)
    record = handoff.get_transfer(handoff_id, user_id)
    if record is None:
        raise HTTPException(status_code=404, detail='Handoff transfer not found.')
    return record
