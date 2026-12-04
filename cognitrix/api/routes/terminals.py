"""Terminals in the chat's drawer (cognitrix/terminals).

    GET    /terminals/places?session_id=&agent_id=   where this chat's terminal can run
    GET    /terminals?session_id=                    the chat's terminals + agents' live commands
    POST   /terminals                                {session_id?, agent_id?, place, folder?, cols, rows}
    POST   /terminals/{id}/ticket                    a one-use ticket for the socket
    DELETE /terminals/{id}                           close it (the shell ends)
    POST   /terminals/jobs/ticket                    {session_id, key}: watch an agent's command
    POST   /terminals/jobs/stop                      {session_id, key}: stop it
    WS     /terminals/socket?ticket=...              the terminal itself

Browsers can't put a session header on a websocket, so a signed-in POST hands
out a one-use ticket first, like live voice does.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from cognitrix.agents import access as agent_access
from cognitrix.common.security import AuthContext, jwt_only
from cognitrix.terminals import DEFAULT_COLS, DEFAULT_ROWS, MAX_INPUT_CHARS
from cognitrix.terminals.manager import TerminalError, manager

logger = logging.getLogger('cognitrix.terminals')

terminals_api = APIRouter(prefix='/terminals')

# Output joined into one socket message at most.
MAX_FRAME_CHARS = 64_000


def _owner(ctx: AuthContext) -> str:
    return agent_access.owner_key(ctx.user)


def _http(exc: TerminalError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


async def _chat(ctx: AuthContext, session_id: str | None, agent_id: str | None = None) -> tuple[Any, Any]:
    """(session or None, its agent or the picked one)."""
    if session_id:
        from cognitrix.api.routes.sessions import _load_authorized_session
        _, session = await _load_authorized_session(session_id, ctx)
        agent = await session.agent
        return session, agent
    agent = await agent_access.find_visible_agent(_owner(ctx), agent_id=agent_id) if agent_id else None
    return None, agent


def _agent_names(*agents: Any) -> dict[str, str]:
    return {str(getattr(a, 'id', '') or ''): str(getattr(a, 'name', '') or '') for a in agents if a is not None}


@terminals_api.get('/places')
async def get_places(request: Request, session_id: str | None = None, agent_id: str | None = None,
                     ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.terminals.places import places_for
    session, agent = await _chat(ctx, session_id, agent_id)
    return await places_for(ctx.user, session, agent, request)


@terminals_api.get('')
async def list_terminals(request: Request, session_id: str | None = None,
                         ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.terminals import jobs
    from cognitrix.terminals.places import sandbox_identity_for
    session, agent = await _chat(ctx, session_id)
    chat = str(getattr(session, 'id', '') or '')
    out_jobs: list[dict[str, Any]] = []
    if session is not None:
        out_jobs = jobs.local_jobs(ctx.user, chat, _agent_names(agent))
        if agent is not None:
            desktop = await sandbox_identity_for(session, getattr(agent, 'id', None))
            out_jobs += await asyncio.to_thread(jobs.sandbox_jobs, session, desktop,
                                                str(getattr(agent, 'name', '') or 'Agent'))
    return {'terminals': [t.view() for t in manager.list(_owner(ctx), chat) if _reachable(t, request)],
            'jobs': sorted(out_jobs, key=lambda j: j['started'])}


class OpenBody(BaseModel):
    session_id: str | None = Field(default=None, max_length=100)
    agent_id: str | None = Field(default=None, max_length=100)
    place: str = Field(max_length=120)
    folder: str | None = Field(default=None, max_length=2000)
    cols: int = Field(default=DEFAULT_COLS, ge=10, le=500)
    rows: int = Field(default=DEFAULT_ROWS, ge=4, le=300)


@terminals_api.post('')
async def open_terminal(body: OpenBody, request: Request, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.terminals.places import start
    session, agent = await _chat(ctx, body.session_id, body.agent_id)
    try:
        term = await start(owner=_owner(ctx), user=ctx.user, session=session, agent=agent, request=request,
                           place_id=body.place, folder=body.folder, cols=body.cols, rows=body.rows)
    except TerminalError as exc:
        raise _http(exc) from None
    return term.view()


# Before the /{term_id} routes, so 'jobs' is never read as a terminal id.
class JobBody(BaseModel):
    session_id: str = Field(max_length=100)
    key: str = Field(max_length=200)


@terminals_api.post('/jobs/ticket')
async def job_ticket(body: JobBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.terminals import jobs
    await _chat(ctx, body.session_id)  # the person's own chat
    try:
        jobs.parse_key(body.key)
    except TerminalError as exc:
        raise _http(exc) from None
    token = manager.issue(_owner(ctx), 'job', json.dumps([body.session_id, body.key]))
    return {'path': f'terminals/socket?ticket={token}'}


@terminals_api.post('/jobs/stop')
async def stop_job(body: JobBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.terminals import jobs
    session, _ = await _chat(ctx, body.session_id)
    try:
        await asyncio.to_thread(jobs.stop, ctx.user, session, body.key)
    except TerminalError as exc:
        raise _http(exc) from None
    return {'stopped': body.key}


def _reachable(term: Any, request: Any) -> bool:
    """A shell on this PC is only for the app on this PC itself, every time, not
    just when it opens (a session over the tailnet or the network gets none)."""
    from cognitrix.terminals import THIS_PC
    from cognitrix.terminals.places import this_pc_allowed
    return term.place != THIS_PC or this_pc_allowed(request)[0]


@terminals_api.post('/{term_id}/ticket')
async def terminal_ticket(term_id: str, request: Request, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    try:
        term = manager.get(_owner(ctx), term_id)
    except TerminalError as exc:
        raise _http(exc) from None
    if not _reachable(term, request):
        raise HTTPException(status_code=403, detail='Only the Cognitrix app on this PC itself can use its terminals.')
    return {'path': f'terminals/socket?ticket={manager.issue(_owner(ctx), "terminal", term.id)}'}


@terminals_api.delete('/{term_id}')
async def close_terminal(term_id: str, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    try:
        await asyncio.to_thread(manager.close, _owner(ctx), term_id)
    except TerminalError as exc:
        raise _http(exc) from None
    return {'closed': term_id}


# ---------------------------------------------------------------------------
# The socket
# ---------------------------------------------------------------------------

@terminals_api.websocket('/socket')
async def terminal_socket(websocket: WebSocket, ticket: str = '') -> None:
    entry = manager.redeem(ticket)
    if entry is None:
        await websocket.close(code=4401)
        return
    await websocket.accept()
    try:
        if entry.kind == 'terminal':
            await _terminal(websocket, entry.owner, entry.target)
        else:
            await _job(websocket, entry.owner, entry.target)
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.debug('A terminal socket failed', exc_info=True)
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


async def _send(websocket: WebSocket, message: dict[str, Any]) -> None:
    await websocket.send_text(json.dumps(message))


async def _terminal(websocket: WebSocket, owner: str, term_id: str) -> None:
    try:
        term = manager.get(owner, term_id)
    except TerminalError:
        await _send(websocket, {'t': 'closed'})
        return
    if not _reachable(term, websocket):
        await _send(websocket, {'t': 'closed'})
        return
    view, seen = term.attach(asyncio.get_running_loop())
    try:
        await _send(websocket, {'t': 'hello', 'terminal': term.view(), 'd': seen})
        if term.exited:
            await _send(websocket, {'t': 'exit', 'code': term.exit_code})

        async def flush(parts: list[str]) -> None:
            text = ''.join(parts)
            for at in range(0, len(text), MAX_FRAME_CHARS):
                await _send(websocket, {'t': 'out', 'd': text[at:at + MAX_FRAME_CHARS]})

        async def pump_out() -> None:
            while True:
                items = [await view.queue.get()]
                while not view.queue.empty() and len(items) < 1024:
                    items.append(view.queue.get_nowait())
                parts: list[str] = []
                for kind, value in items:
                    if kind == 'data':
                        parts.append(value)
                        continue
                    await flush(parts)
                    parts = []
                    if kind == 'exit':
                        await _send(websocket, {'t': 'exit', 'code': value})
                    elif kind == 'closed':
                        await _send(websocket, {'t': 'closed'})
                        return
                await flush(parts)

        async def pump_in() -> None:
            while True:
                raw = await websocket.receive_text()
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                kind = message.get('t')
                if kind == 'in':
                    data = str(message.get('d') or '')[:MAX_INPUT_CHARS]
                    if data:
                        await asyncio.to_thread(term.write, data)
                elif kind == 'resize':
                    try:
                        term.resize(int(message.get('c') or 0), int(message.get('r') or 0))
                    except (TypeError, ValueError):
                        pass

        out_task = asyncio.create_task(pump_out())
        in_task = asyncio.create_task(pump_in())
        done, pending = await asyncio.wait({out_task, in_task}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        for task in done:
            exc = task.exception()
            if exc is not None and not isinstance(exc, WebSocketDisconnect):
                raise exc
    finally:
        term.detach(view)


async def _job(websocket: WebSocket, owner: str, target: str) -> None:
    from types import SimpleNamespace

    from cognitrix.sessions.base import Session
    from cognitrix.terminals import jobs

    session_id, key = json.loads(target)
    user = SimpleNamespace(id=owner)
    session = None
    if jobs.parse_key(key)[0] == 'sandbox':  # this PC's commands need no chat record
        session = await Session.find_one({'id': session_id})
        if session is None:
            await _send(websocket, {'t': 'closed'})
            return
    stopped = asyncio.Event()

    async def send(kind: str, value: Any) -> None:
        if kind == 'data':
            await _send(websocket, {'t': 'out', 'd': value})
        elif kind == 'exit':
            await _send(websocket, {'t': 'exit', 'code': value})

    async def watch_close() -> None:
        try:
            while True:
                await websocket.receive_text()
        finally:
            stopped.set()

    await _send(websocket, {'t': 'hello', 'job': key, 'd': ''})
    closer = asyncio.create_task(watch_close())
    try:
        await jobs.stream(user, session, key, send, stopped)
    except TerminalError as exc:
        await _send(websocket, {'t': 'out', 'd': f'[{exc}]\r\n'})
        await _send(websocket, {'t': 'exit', 'code': None})
    finally:
        closer.cancel()
