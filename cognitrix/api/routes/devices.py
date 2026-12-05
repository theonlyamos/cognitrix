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
