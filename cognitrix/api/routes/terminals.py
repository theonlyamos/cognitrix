"""Terminals in the chat's drawer (cognitrix/terminals).

    GET    /terminals/places?session_id=&agent_id=&draft=   where this chat's terminal can run
    GET    /terminals?session_id=&draft_key=                the chat's terminals + agents' live commands
    POST   /terminals                                {session_id?, agent_id?, draft?, place, folder?, cols, rows}
    POST   /terminals/adopt                          {draft_key, session_id}: a draft chat was saved
    POST   /terminals/{id}/ticket                    a one-use ticket for the socket
    DELETE /terminals/{id}                           close it (the shell ends)
    POST   /terminals/jobs/ticket                    {session_id, key}: watch an agent's command
    POST   /terminals/jobs/stop                      {session_id, key}: stop it
    WS     /terminals/socket?ticket=...              the terminal itself

A new chat with no record yet (a draft) sends where it will work (``draft``:
its key, computer, folders, sandbox switch and project); its terminals move
to the chat once the chat is saved.

Browsers can't put a session header on a websocket, so a signed-in POST hands
out a one-use ticket first, like live voice does. The ticket remembers the
signed-in device that asked: signing that device out (or the account being
disabled, or signed out everywhere) ends its open terminals.

Terminals on this PC answer only the desktop app's own window
(X-Cognitrix-Desktop-Token, see places.native_app).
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
from cognitrix.terminals.manager import TerminalError, Ticket, manager

logger = logging.getLogger('cognitrix.terminals')

terminals_api = APIRouter(prefix='/terminals')

# Output joined into one socket message at most.
MAX_FRAME_CHARS = 64_000


def _owner(ctx: AuthContext) -> str:
    return agent_access.owner_key(ctx.user)


def _http(exc: TerminalError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


class DraftBody(BaseModel):
    """A new chat with no record yet, as its message box has it set."""
    key: str = Field(min_length=6, max_length=80, pattern=r'^[A-Za-z0-9_-]+$')
    folders: list[dict[str, Any]] | None = Field(default=None, max_length=50)
    computer: str | None = Field(default=None, max_length=120)
    run_in_sandbox: bool | None = None
    project_id: str | None = Field(default=None, max_length=100)


def _draft(raw: str | None) -> DraftBody | None:
    if not raw:
        return None
    try:
        return DraftBody.model_validate_json(raw)
    except ValueError:
        raise HTTPException(status_code=422, detail='Bad draft.') from None


async def _chat(ctx: AuthContext, session_id: str | None, agent_id: str | None = None,
                draft: DraftBody | None = None) -> tuple[Any, Any]:
    """(the chat: its session, a draft, or None; its agent or the picked one)."""
    if session_id:
        from cognitrix.api.routes.sessions import _load_authorized_session
        _, session = await _load_authorized_session(session_id, ctx)
        agent = await session.agent
        return session, agent
    agent = await agent_access.find_visible_agent(_owner(ctx), agent_id=agent_id) if agent_id else None
    if draft is None:
        return None, agent
    from cognitrix.terminals.places import DraftChat
    chat = DraftChat(key=draft.key, user_id=str(getattr(ctx.user, 'id', '') or ''),
                     agent_id=str(getattr(agent, 'id', '') or ''), folders=draft.folders,
                     computer=draft.computer or '', run_in_sandbox=draft.run_in_sandbox,
                     project_id=draft.project_id or '')
    return chat, agent


def _chat_key(session: Any) -> str:
    """The key a chat's terminals are filed under."""
    from cognitrix.terminals.places import DraftChat
    if isinstance(session, DraftChat):
        return session.chat
    return str(getattr(session, 'id', '') or '')


def _agent_names(*agents: Any) -> dict[str, str]:
    return {str(getattr(a, 'id', '') or ''): str(getattr(a, 'name', '') or '') for a in agents if a is not None}


@terminals_api.get('/places')
async def get_places(request: Request, session_id: str | None = None, agent_id: str | None = None,
                     draft: str | None = None, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.terminals.places import places_for
    session, agent = await _chat(ctx, session_id, agent_id, _draft(draft))
    return await places_for(ctx.user, session, agent, request)


@terminals_api.get('')
async def list_terminals(request: Request, session_id: str | None = None, draft_key: str | None = None,
                         ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.terminals import jobs
    from cognitrix.terminals.places import sandbox_identity_for
    session, agent = await _chat(ctx, session_id)
    chat = str(getattr(session, 'id', '') or '') or (f'draft:{draft_key}' if draft_key else '')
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
    draft: DraftBody | None = None
    place: str = Field(max_length=120)
    folder: str | None = Field(default=None, max_length=2000)
    cols: int = Field(default=DEFAULT_COLS, ge=10, le=500)
    rows: int = Field(default=DEFAULT_ROWS, ge=4, le=300)


@terminals_api.post('')
async def open_terminal(body: OpenBody, request: Request, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.terminals.places import start
    session, agent = await _chat(ctx, body.session_id, body.agent_id, body.draft)
    try:
        term = await start(owner=_owner(ctx), user=ctx.user, session=session, agent=agent, request=request,
                           place_id=body.place, folder=body.folder, cols=body.cols, rows=body.rows,
                           chat=_chat_key(session))
    except TerminalError as exc:
        raise _http(exc) from None
    return term.view()


class AdoptBody(BaseModel):
    draft_key: str = Field(min_length=6, max_length=80, pattern=r'^[A-Za-z0-9_-]+$')
    session_id: str = Field(max_length=100)


@terminals_api.post('/adopt')
async def adopt_draft(body: AdoptBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """A new chat was saved: the terminals opened while it was a draft are its own now."""
    from cognitrix.terminals.places import adopt
    session, _ = await _chat(ctx, body.session_id)
    moved = adopt(_owner(ctx), f'draft:{body.draft_key}', str(session.id))
    return {'moved': moved}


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
    token = manager.issue(_owner(ctx), 'job', json.dumps([body.session_id, body.key]), **_signed_in(ctx))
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


def _reachable(term: Any, request: Any, native: bool | None = None) -> bool:
    """A shell on this PC is only for the app on this PC itself, every time, not
    just when it opens (a session over the tailnet or the network, or a browser
    on the same PC, gets none)."""
    from cognitrix.terminals import THIS_PC
    from cognitrix.terminals.places import this_pc_allowed
    return term.place != THIS_PC or this_pc_allowed(request, native)[0]


def _signed_in(ctx: AuthContext) -> dict[str, Any]:
    return {'user_id': str(getattr(ctx.user, 'id', '') or ''), 'sid': ctx.sid}


ONLY_THE_APP = 'Only the Cognitrix app on this PC itself can use its terminals.'


@terminals_api.post('/{term_id}/ticket')
async def terminal_ticket(term_id: str, request: Request, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.terminals.places import native_app
    try:
        term = manager.get(_owner(ctx), term_id)
    except TerminalError as exc:
        raise _http(exc) from None
    if not _reachable(term, request):
        raise HTTPException(status_code=403, detail=ONLY_THE_APP)
    token = manager.issue(_owner(ctx), 'terminal', term.id, native=native_app(request), **_signed_in(ctx))
    return {'path': f'terminals/socket?ticket={token}'}


@terminals_api.delete('/{term_id}')
async def close_terminal(term_id: str, request: Request, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    try:
        term = manager.get(_owner(ctx), term_id)
    except TerminalError as exc:
        raise _http(exc) from None
    if not _reachable(term, request):
        raise HTTPException(status_code=403, detail=ONLY_THE_APP)
    try:
        await asyncio.to_thread(manager.close, _owner(ctx), term_id)
    except TerminalError as exc:
        raise _http(exc) from None
    return {'closed': term_id}


# ---------------------------------------------------------------------------
# The socket
# ---------------------------------------------------------------------------

# How often an open socket checks its sign-in is still good.
SIGN_IN_CHECK_S = 10.0


async def _still_signed_in(entry: Ticket) -> bool:
    """The device that asked for the socket is still signed in, and the
    account is still enabled and wasn't signed out everywhere since."""
    from cognitrix.models.user import User
    if not entry.user_id:
        return True  # an older ticket (tests); every ticket made here has one
    try:
        user = await User.get(entry.user_id)
    except Exception:
        logger.debug('Could not check a terminal sign-in', exc_info=True)
        return True  # a database hiccup never closes a terminal
    if user is None or getattr(user, 'disabled', None):
        return False
    cutoff = getattr(user, 'tokens_valid_after', None)
    try:
        # Signed out everywhere after the ticket was made (the same rule as for tokens).
        if cutoff and int(entry.issued) < int(cutoff):
            return False
    except (TypeError, ValueError):
        pass
    if entry.sid:
        from cognitrix import signins
        try:
            return await signins.is_live(entry.sid, entry.user_id)
        except Exception:
            logger.debug('Could not check a terminal sign-in', exc_info=True)
    return True


async def _watch_sign_in(websocket: WebSocket, entry: Ticket) -> None:
    """Ends when the socket's sign-in stops being good."""
    while True:
        await asyncio.sleep(SIGN_IN_CHECK_S)
        if not await _still_signed_in(entry):
            try:
                await _send(websocket, {'t': 'out', 'd': '\r\n[Signed out: this terminal is closed here.]\r\n'})
                await _send(websocket, {'t': 'closed'})
            except Exception:
                pass
            return


@terminals_api.websocket('/socket')
async def terminal_socket(websocket: WebSocket, ticket: str = '') -> None:
    entry = manager.redeem(ticket)
    if entry is None or not await _still_signed_in(entry):
        await websocket.close(code=4401)
        return
    await websocket.accept()
    work = asyncio.create_task(_terminal(websocket, entry) if entry.kind == 'terminal' else _job(websocket, entry))
    guard = asyncio.create_task(_watch_sign_in(websocket, entry))
    try:
        await asyncio.wait({work, guard}, return_when=asyncio.FIRST_COMPLETED)
        for task in (work, guard):
            if not task.done():
                task.cancel()
        for task in (work, guard):
            try:
                await task
            except (asyncio.CancelledError, WebSocketDisconnect):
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


async def _terminal(websocket: WebSocket, entry: Ticket) -> None:
    try:
        term = manager.get(entry.owner, entry.target)
    except TerminalError:
        await _send(websocket, {'t': 'closed'})
        return
    if not _reachable(term, websocket, entry.native):
        await _send(websocket, {'t': 'closed'})
        return
    view, seen = term.attach(asyncio.get_running_loop())
    try:
        await _send(websocket, {'t': 'hello', 'terminal': term.view(), 'd': seen})
        if term.exited:
            await _send(websocket, {'t': 'exit', 'code': term.exit_code})

        async def flush(parts: list[str], kind: str = 'out') -> None:
            text = ''.join(parts)
            if kind == 'reset':
                await _send(websocket, {'t': 'reset', 'd': text[:MAX_FRAME_CHARS]})
                text = text[MAX_FRAME_CHARS:]
            for at in range(0, len(text), MAX_FRAME_CHARS):
                await _send(websocket, {'t': 'out', 'd': text[at:at + MAX_FRAME_CHARS]})

        async def pump_out() -> None:
            while True:
                items, dropped = await view.take()
                if dropped:
                    # This browser fell behind: it starts over from the scrollback.
                    await flush([term.catch_up(view)], 'reset')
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
        try:
            done, _ = await asyncio.wait({out_task, in_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (out_task, in_task):
                task.cancel()
        for task in done:
            exc = task.exception()
            if exc is not None and not isinstance(exc, WebSocketDisconnect):
                raise exc
    finally:
        term.detach(view)


async def _job(websocket: WebSocket, entry: Ticket) -> None:
    from types import SimpleNamespace

    from cognitrix.sessions.base import Session
    from cognitrix.terminals import jobs

    session_id, key = json.loads(entry.target)
    user = SimpleNamespace(id=entry.owner)
    session: Any = SimpleNamespace(id=session_id)  # the ticket checked it is the person's chat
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
