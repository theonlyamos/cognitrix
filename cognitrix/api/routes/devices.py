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


@my_devices_api.patch('/this')
async def update_this(body: ThisBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    user_id = _user(ctx)
    await _call(service().update_this(user_id, body.name, body.public_address))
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
        out = computer.save_settings(folders=body.folders, powers=body.powers, paused=body.paused)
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
    try:
        picked = turns.validate_pick(session, body.device)
    except ValueError as exc:
        status = 404 if turns.can_run_on_device(session) and body.device not in turns.members() else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    await session.set_runs_on(picked)
    return await _runs_on_view(session)
