"""Computers a chat can work on, and linked browsers (cognitrix/computer/paired).

A chat's computer is one of the person's group devices that lends itself
(cognitrix/devices/computer.py). Linked browsers (the Cognitrix extension,
cognitrix/browser) connect here over a WebSocket.

    GET    /computer/devices                       the person's computers and linked browsers
    PATCH  /computer/devices/{id}                  rename a linked browser {name}
    DELETE /computer/devices/{id}                  unlink a browser (it is told and forgets its token)
    GET    /computer/devices/{id}/screen           a look at a computer's screen
    GET    /computer/devices/chats/{session_id}    which computer a chat works on
    PUT    /computer/devices/chats/{session_id}    set it {computer: id | null}
    GET    /computer/devices/chats/{session_id}/changes  files its agents changed there
    POST   /computer/devices/chats/{session_id}/undo     {paths?}: put them back
    WS     /computer/devices/connect               a linked browser's connection (first message: hello + token)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from cognitrix.common.security import AuthContext, jwt_only
from cognitrix.computer.paired import PROTOCOL, is_browser

logger = logging.getLogger('cognitrix.paired')

devices_api = APIRouter(prefix='/computer/devices')
def _user_id(ctx: AuthContext) -> str:
    return str(getattr(ctx.user, 'id', '') or '')


def _account(ctx: AuthContext) -> str:
    user = ctx.user
    name = str(getattr(user, 'name', '') or '').strip()
    email = str(getattr(user, 'email', '') or '').strip()
    return ' · '.join(p for p in (name, email) if p)[:160] or 'your account'


def _address(request: Request) -> str:
    # Behind Fly's proxy the client's own address is in Fly-Client-IP.
    if os.environ.get('FLY_APP_NAME') and request.headers.get('fly-client-ip'):
        return request.headers['fly-client-ip']
    return request.client.host if request.client else 'unknown'


def _pairing_error(exc) -> HTTPException:
    return HTTPException(status_code=exc.status, detail={'code': exc.code, 'message': exc.message})


# ---------------------------------------------------------------------------
# The web
# ---------------------------------------------------------------------------

@devices_api.get('')
async def list_devices(ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.computer.paired.store import devices_of, view
    return {'devices': [view(d) for d in await devices_of(_user_id(ctx))]}


class RenameBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)


@devices_api.patch('/{device_id}')
async def rename_device(device_id: str, body: RenameBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.computer.paired import store
    try:
        device = await store.rename_device(_user_id(ctx), device_id, body.name)
    except store.PairingError as exc:
        raise _pairing_error(exc) from None
    if device is None:
        raise HTTPException(status_code=404, detail='No such PC')
    return store.view(device)


@devices_api.delete('/{device_id}')
async def unpair_device(device_id: str, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.computer.paired import store
    try:
        device = await store.unpair_device(_user_id(ctx), device_id, actor=str(getattr(ctx.user, 'email', '') or ''))
    except store.PairingError as exc:
        raise _pairing_error(exc) from None
    if device is None:
        raise HTTPException(status_code=404, detail='No such PC')
    return {'ok': True}


@devices_api.get('/{device_id}/screen')
async def device_screen(device_id: str, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """A fresh picture of the PC's screen, when its owner allowed apps there."""
    from cognitrix.computer.paired import APPS, SCREEN
    from cognitrix.computer.paired.hub import DeviceUnavailable, hub
    from cognitrix.computer.paired.store import device_of
    device = await device_of(_user_id(ctx), device_id)
    if device is None:
        raise HTTPException(status_code=404, detail='No such PC')
    try:
        text, images = await hub.call_full(device.id, SCREEN, {}, power=APPS, timeout=20)
    except DeviceUnavailable as exc:
        reason = str(exc)
        detail = {
            'offline': f'{device.name} is offline.',
            'paused': f'Agents are paused on {device.name}.',
            f'no_{APPS}': f"{device.name} doesn't allow apps, so its screen isn't shared.",
        }.get(reason, reason)
        raise HTTPException(status_code=409, detail=detail) from None
    if not images:
        raise HTTPException(status_code=502, detail=text.removeprefix('Error: ') or "Couldn't see the screen.")
    return {'image': images[0], 'at': time.time()}


@devices_api.post('/relay', include_in_schema=False)
async def relay_call(request: Request) -> dict[str, Any]:
    """The task worker reaching a PC through this process (see relay.py)."""
    from cognitrix.computer.paired import relay
    from cognitrix.computer.paired.hub import DeviceUnavailable, hub, status
    body = await request.body()
    if not relay.verify(body, request.headers.get(relay.HEADER, '')):
        raise HTTPException(status_code=403, detail='Not allowed')
    data = json.loads(body or b'{}')
    if data.get('op') == 'paired_manage':
        # Manage Paired Computers from a task worker (cognitrix/tools/paired.py).
        from cognitrix.tools.paired import serve as serve_paired
        hub.serving = True
        return await serve_paired(data)
    if str(data.get('op') or '').startswith('tailnet_'):
        # A worker without Tailscale of its own (cognitrix/tailscale/devices.py).
        from cognitrix.tailscale import devices as tailnet_devices
        return await tailnet_devices.serve(str(data['op']), data)
    if data.get('op') == 'group_device':
        # A task worker resolving a group device lent to this person (devices/computer.py).
        from cognitrix.devices import computer as group_computer
        row = group_computer.record(str(data.get('user_id') or ''), str(data.get('device_id') or ''))
        return {'device': group_computer.record_fields(row)}
    hub.serving = True
    device_id = str(data.get('device_id') or '')
    if data.get('op') == 'status':
        return await status(device_id) or {'online': False}
    if data.get('op') == 'tell':
        # A task run's turn in a linked browser ended: the browser lets go of its tabs.
        message = data.get('message') if isinstance(data.get('message'), dict) else {}
        if message.get('type') != 'turn_end':
            raise HTTPException(status_code=400, detail='Unknown message')
        return {'told': await hub.tell(device_id, {'type': 'turn_end', 'session_id': str(message.get('session_id') or '')[:80],
                                                   'turn': str(message.get('turn') or '')[:40]})}
    if data.get('op') != 'call':
        raise HTTPException(status_code=400, detail='Unknown op')
    _note_run_browser(data.get('ctx'), device_id)
    try:
        text, images, effect = await hub.call_effect(
            device_id, str(data.get('tool') or ''), data.get('args') or {}, power=str(data.get('power') or ''),
            ctx=data.get('ctx') or {}, timeout=min(float(data.get('timeout') or 150), 900))
    except DeviceUnavailable as exc:
        # Only the reason the hub gives (offline, paused, no_<power>, or a sentence for the person).
        return {'error': exc.args[0] if exc.args else 'offline', 'detail': str(getattr(exc, 'detail', '') or '')}
    return {'text': text, 'images': images, 'effect': effect}


class ChatComputerBody(BaseModel):
    computer: str | None = None


async def _chat_view(session, ctx: AuthContext) -> dict[str, Any]:
    from cognitrix.computer.paired.store import device_of, view
    device = await device_of(_user_id(ctx), session.computer) if session.computer else None
    return {'computer': str(device.id) if device is not None else None,
            'device': view(device) if device is not None else None}


@devices_api.get('/chats/{session_id}')
async def get_chat_computer(session_id: str, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.api.routes.sessions import _load_authorized_session
    _, session = await _load_authorized_session(session_id, ctx)
    return await _chat_view(session, ctx)


@devices_api.put('/chats/{session_id}')
async def put_chat_computer(session_id: str, body: ChatComputerBody,
                            ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """Work on one of the person's PCs in this chat (from its next message), or null for the usual computer."""
    from cognitrix.api.routes.sessions import _load_authorized_session
    from cognitrix.computer.paired.store import device_of
    _, session = await _load_authorized_session(session_id, ctx)
    if session.run_id:
        raise HTTPException(status_code=400, detail="A task run's computer can't be changed")
    device = await device_of(_user_id(ctx), body.computer) if body.computer else None
    if body.computer and device is None:
        raise HTTPException(status_code=404, detail='No such PC')
    if device is not None and is_browser(device):
        from cognitrix.browser import companion_on
        if not companion_on():
            raise HTTPException(status_code=400, detail='Linked browsers are switched off on this server')
    if str(session.computer or '') != str(body.computer or ''):
        # Sites allowed in a linked browser were for that browser: they don't follow the chat to another.
        from cognitrix.browser.act import without_sites
        session.granted_access = without_sites(getattr(session, 'granted_access', None))
    session.computer = body.computer or None
    await session.save()
    return await _chat_view(session, ctx)


class UndoBody(BaseModel):
    # None puts back every file the chat changed on the PC.
    paths: list[str] | None = Field(default=None, max_length=500)


async def _chat_pc_call(session_id: str, ctx: AuthContext, op: str, args: dict[str, Any]) -> dict[str, Any]:
    """Ask the chat's PC about the files its agents changed there."""
    from cognitrix.api.routes.sessions import _load_authorized_session
    from cognitrix.computer.paired import FILES
    from cognitrix.computer.paired.hub import DeviceUnavailable, hub
    from cognitrix.computer.paired.store import device_of
    _, session = await _load_authorized_session(session_id, ctx)
    device = await device_of(_user_id(ctx), session.computer) if getattr(session, 'computer', None) else None
    if device is None:
        raise HTTPException(status_code=404, detail="This chat doesn't work on one of your PCs")
    try:
        text = await hub.call(device.id, op, args, power=FILES, ctx={'session_id': str(session.id)}, timeout=60)
    except DeviceUnavailable as exc:
        reason = str(exc)
        detail = {
            'offline': f'{device.name} is offline.',
            'paused': f'Agents are paused on {device.name}.',
            f'no_{FILES}': f"{device.name} doesn't allow files.",
        }.get(reason, reason)
        raise HTTPException(status_code=409, detail=detail) from None
    try:
        out = json.loads(text)
    except ValueError:
        raise HTTPException(status_code=502, detail=text.removeprefix('Error: ') or 'The PC did not answer.') from None
    return {**out, 'device': {'id': device.id, 'name': device.name}}


@devices_api.get('/chats/{session_id}/changes')
async def chat_pc_changes(session_id: str, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """Files agents in this chat changed on its PC, which can be put back."""
    from cognitrix.computer.paired.undo import CHANGES
    return await _chat_pc_call(session_id, ctx, CHANGES, {})


@devices_api.post('/chats/{session_id}/undo')
async def chat_pc_undo(session_id: str, body: UndoBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """Put files on the PC back as they were before this chat's agents changed them."""
    from cognitrix.computer.paired.undo import UNDO
    return await _chat_pc_call(session_id, ctx, UNDO, {'paths': body.paths})


# ---------------------------------------------------------------------------
# A linked browser's connection
# ---------------------------------------------------------------------------

# run id -> the browser its steps send their calls to, as seen by this (the
# web) process when a task worker relays them. Newest last, a few hundred kept.
_run_browsers: dict[str, str] = {}


def _note_run_browser(ctx: Any, device_id: str) -> None:
    owner = str((ctx or {}).get('session_id') or '') if isinstance(ctx, dict) else ''
    if not owner.startswith('run:') or not device_id:
        return
    _run_browsers.pop(owner[4:], None)
    _run_browsers[owner[4:]] = device_id
    while len(_run_browsers) > 400:
        _run_browsers.pop(next(iter(_run_browsers)))


async def _stop_task_run(device: Any, run_id: str) -> bool:
    """Cancel the task run a browser's Stop names. Only its owner's own run,
    and only one that works in this browser: the browser the run's calls go to
    (a task edited since the run began still points the run at the browser it
    started with), else the one saved on the task. True when the run is being
    cancelled or is already over, so the browser may stop repeating the Stop."""
    try:
        from cognitrix.api.routes.tasks import cancel_active_run
        from cognitrix.browser import act
        from cognitrix.tasks.base import Task
        from cognitrix.tasks.run import TaskRun, TaskRunStatus

        run = await TaskRun.get(run_id)
        if run is None:
            return True
        task = await Task.get(run.task_id)
        if task is None or str(getattr(task, 'owner_id', '')) != str(device.user_id):
            return False
        # The browser saved on the run when it started comes first: it is the same in
        # every process and after a restart. What this process saw the run's calls go
        # to is next; the task's own setting only counts for a run that has not started.
        saved = getattr(run, 'computer', None)
        if saved is not None:
            where = str(saved)   # chosen when the run was let in; '' is a run that uses no browser
        else:
            where = (_run_browsers.get(run_id) or act.run_browser_id(run_id)
                     or str(getattr(task, 'computer', '') or ''))
        if not where or where != str(device.id):
            return False
        over = (TaskRunStatus.COMPLETED, TaskRunStatus.FAILED, TaskRunStatus.CANCELLED, TaskRunStatus.CANCELLING)
        if run.status in over:
            return True
        after = await cancel_active_run(task, run)
        return after is not None and after.status in (TaskRunStatus.CANCELLED, TaskRunStatus.CANCELLING)
    except Exception:
        logger.debug('Could not stop the task run from the browser', exc_info=True)
        return False


@devices_api.websocket('/connect')
async def connect(websocket: WebSocket) -> None:
    """A paired PC's connection. Its first message proves which PC it is."""
    from cognitrix.computer.paired.hub import Connection, hub
    from cognitrix.computer.paired.store import device_for_token, now_stamp
    from cognitrix.models.paired_device import PairedDevice

    await websocket.accept()
    hub.serving = True
    try:
        server = websocket.scope.get('server') or ()
        if len(server) > 1 and server[1]:
            from cognitrix.computer.paired.relay import remember_address
            remember_address(int(server[1]))
    except Exception:
        logger.debug('Could not note the relay address', exc_info=True)
    try:
        hello = json.loads(await asyncio.wait_for(websocket.receive_text(), 20))
    except Exception:
        await websocket.close(code=4400)
        return
    device = await device_for_token(str(hello.get('token') or '')) if isinstance(hello, dict) else None
    if device is not None and not is_browser(device):
        # PCs paired the old way: computers are group devices now (Settings › Devices).
        await PairedDevice.delete_many({'id': device.id})
        device = None
    if device is None:
        try:
            await websocket.send_text(json.dumps({'type': 'error', 'code': 'revoked',
                                                  'message': 'This device is not linked with this server any more.'}))
        finally:
            await websocket.close(code=4401)
        return
    from cognitrix.computer.paired.store import powers_for
    folders: list[dict[str, Any]] = []
    powers = powers_for(device, hello.get('powers'))
    paused = bool(hello.get('paused'))
    from cognitrix.browser.act import clean_sites
    sites = clean_sites(hello.get('sites'))
    any_site = hello.get('ask_sites') is False
    await PairedDevice.update_one({'id': device.id}, {
        'last_seen_at': now_stamp(), 'folders_json': json.dumps(folders), 'powers': ','.join(powers),
        'paused': paused, 'version': str(hello.get('version') or '')[:40],
        'platform': str(hello.get('platform') or device.platform or '')[:80],
        'sites_json': json.dumps(sites), 'any_site': any_site,
    })
    conn = Connection(device_id=str(device.id), user_id=str(device.user_id), name=device.name, socket=websocket,
                      loop=asyncio.get_running_loop(), platform=str(hello.get('platform') or device.platform or ''),
                      folders=folders, powers=powers, paused=paused, sites=sites,
                      any_site=any_site)
    old = hub.register(conn)
    if old is not None:
        try:
            await old.socket.close(code=4000)
        except Exception:
            pass
        hub.unregister(old)
    # What it always allows may have changed while it was away: running turns follow.
    from cognitrix.browser.act import sites_changed
    sites_changed(device.id, sites)
    await conn.send({'type': 'welcome', 'protocol': PROTOCOL, 'device_id': str(device.id), 'name': device.name})
    last_touch = asyncio.get_running_loop().time()
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            kind = message.get('type')
            if kind == 'result':
                hub.answer(conn, message)
            elif kind == 'state':
                conn.powers = powers_for(device, message.get('powers'))
                conn.paused = bool(message.get('paused'))
                if 'sites' in message:
                    conn.sites = clean_sites(message.get('sites'))
                    # A site taken off the list in the extension: a running turn loses it at once.
                    from cognitrix.browser.act import sites_changed
                    sites_changed(device.id, conn.sites)
                if 'ask_sites' in message:
                    conn.any_site = message.get('ask_sites') is False
                await PairedDevice.update_one({'id': device.id}, {
                    'folders_json': json.dumps(conn.folders), 'powers': ','.join(conn.powers), 'paused': conn.paused,
                    'sites_json': json.dumps(conn.sites), 'any_site': conn.any_site})
            elif kind == 'stop':
                # Stop pressed in the browser, on the tab an agent is working in: end that chat's turn.
                # Only the browser owner's own chats can be reached this way.
                # the turn that is working in this browser right now (a late Stop for an older turn is dropped).
                from cognitrix.browser.act import stop_from_browser
                from cognitrix.sessions import runs as chat_runs
                stop_sid = str(message.get('session_id') or '')[:80]
                stop_turn = str(message.get('turn') or '')[:40]
                heard = True
                if stop_sid.startswith('run:'):
                    # A task run working in this browser: Stop cancels the run. It is
                    # only called heard once the run is being cancelled or is over.
                    stop_from_browser(device.id, stop_sid, stop_turn)
                    heard = await _stop_task_run(device, stop_sid[4:])
                elif stop_from_browser(device.id, stop_sid, stop_turn):
                    chat_runs.stop_run(str(device.user_id), stop_sid)
                # Heard: the browser keeps a Stop until it is told so (or the turn ends).
                if heard:
                    try:
                        await conn.send({'type': 'stop_ack', 'session_id': stop_sid, 'turn': stop_turn})
                    except Exception:
                        pass
            elif kind == 'unpair':
                await PairedDevice.delete_many({'id': device.id})
                break
            now = asyncio.get_running_loop().time()
            if now - last_touch > 600:
                last_touch = now
                await PairedDevice.update_one({'id': device.id}, {'last_seen_at': now_stamp()})
    except (WebSocketDisconnect, RuntimeError):
        pass
    except Exception:
        logger.debug('Linked browser connection failed', exc_info=True)
    finally:
        hub.unregister(conn)
        try:
            await PairedDevice.update_one({'id': device.id}, {'last_seen_at': now_stamp()})
        except Exception:
            pass

