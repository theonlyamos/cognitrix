"""Quick Ask & Instant Skydive HTTP/SSE endpoints.

- ``POST /agents/{agent_id}/quick-ask``: SSE stream for Fast Quick Ask triage,
  0-hop / natural Skydive computer actions, inline model upgrade, and decoupled
  background handoff on the same ``session_id``.
- ``POST /agents/{agent_id}/quick-ask/warm``: non-blocking pre-warm for
  poolable RPC/ACP Quick Ask harnesses (throttled per user+agent, safe no-op
  when host CLIs are denied or non-poolable).
- ``GET /computer/quick-targets``: fast read-only list of open non-Cognitrix
  windows plus the foreground ``window_id`` for the Quick Ask target chip.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from dataclasses import replace
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError, field_validator
from sse_starlette.sse import EventSourceResponse

from cognitrix.agents import access as agent_access
from cognitrix.api.routes.agents import (
    CHAT_TIMEOUT,
    MAX_CHAT_PAYLOAD_BYTES,
    _body_limit_error,
    _install_bounded_receive,
    _parse_json_payload,
    _RequestBodyTooLarge,
    _resolve_generate_session,
    _user_key,
    _visible_agent_or_404,
)
from cognitrix.app_control.active_view import sanitize_active_view
from cognitrix.common.security import AuthContext, get_auth_context, jwt_only, require
from cognitrix.sessions.quick_ask import (
    MAX_QUICK_ASK_MESSAGE_CHARS,
    QuickAskInputSource,
    QuickAskMode,
    QuickAskTargetWindow,
    run_quick_ask_turn,
    trim_unmatched_trailing_tool_calls,
    warm_quick_ask_harness,
)

logger = logging.getLogger('cognitrix.log')

quick_ask_api = APIRouter()

# Strong references for detached producer tasks (e.g., background handoff /
# Skydive) so they are never orphaned or garbage-collected after SSE closes.
_DETACHED_TASKS: set[asyncio.Task[Any]] = set()


class QuickAskRequest(BaseModel):
    message: str = Field(max_length=MAX_QUICK_ASK_MESSAGE_CHARS)
    session_id: str | None = Field(default=None, max_length=128)
    mode: QuickAskMode = 'auto'
    input_source: QuickAskInputSource = 'keyboard'
    target_window: QuickAskTargetWindow | None = None
    retry_full: bool = False
    active_view: dict[str, Any] | None = None

    @field_validator('active_view', mode='before')
    @classmethod
    def _sanitize_active_view(cls, value: Any) -> dict[str, Any] | None:
        return sanitize_active_view(value)


def _is_desktop() -> bool:
    return os.environ.get('COGNITRIX_DESKTOP') == '1'


async def _parse_quick_ask_request(request: Request) -> QuickAskRequest:
    """Enforce ``MAX_CHAT_PAYLOAD_BYTES`` before parsing and validating the JSON body."""
    _install_bounded_receive(request, MAX_CHAT_PAYLOAD_BYTES)
    try:
        raw_body = await request.body()
    except _RequestBodyTooLarge as exc:
        raise _body_limit_error() from exc
    if len(raw_body) > MAX_CHAT_PAYLOAD_BYTES:
        raise _body_limit_error()
    data = _parse_json_payload(raw_body)
    try:
        return QuickAskRequest.model_validate(data)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=json.loads(exc.json())) from exc


@quick_ask_api.post('/agents/{agent_id}/quick-ask', dependencies=[Depends(require('chat'))])
async def quick_ask(
    agent_id: str,
    request: Request,
    body: QuickAskRequest = Depends(_parse_quick_ask_request),
    ctx: AuthContext = Depends(get_auth_context),
) -> EventSourceResponse:
    """Stream one Quick Ask turn (fast triage, 0-hop Skydive, inline upgrade, or background handoff)."""
    agent = await _visible_agent_or_404(agent_id, ctx)
    if not ctx.agent_allowed(agent.id):
        raise HTTPException(status_code=403, detail='API key not allowed for this agent')
    if not body.message.strip():
        raise HTTPException(status_code=400, detail='message is required')

    binding, session = await _resolve_generate_session(agent, body.session_id, ctx)
    tool_context = replace(
        ctx.tool_execution_context(),
        user_id=binding.user_id,
        session_id=binding.session_id,
        agent_id=binding.agent_id,
    )
    user_key = _user_key(ctx.user)
    owner_key = agent_access.owner_key(ctx.user)
    is_api_key = bool(ctx.api_key)

    queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue(maxsize=512)
    detached = False
    stream_closed = False
    stream_closed_event = asyncio.Event()

    def mark_detached() -> None:
        nonlocal detached
        detached = True

    async def _put_or_drop(item: tuple[str, dict[str, Any]] | None) -> None:
        if stream_closed:
            return
        try:
            queue.put_nowait(item)
            return
        except asyncio.QueueFull:
            pass
        put_task = asyncio.create_task(queue.put(item))
        close_task = asyncio.create_task(stream_closed_event.wait())
        try:
            done, _pending = await asyncio.wait(
                {put_task, close_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if put_task in done and not put_task.cancelled():
                with contextlib.suppress(Exception):
                    put_task.result()
        finally:
            for sub in (put_task, close_task):
                if not sub.done():
                    sub.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await sub

    async def emit(event_name: str, payload: dict[str, Any]) -> None:
        await _put_or_drop((event_name, payload))

    async def producer() -> None:
        try:
            await run_quick_ask_turn(
                session=session,
                agent=agent,
                message=body.message,
                user_key=user_key,
                owner_key=owner_key,
                tool_context=tool_context,
                emit=emit,
                mark_detached=mark_detached,
                mode=body.mode,
                input_source=body.input_source,
                target_window=body.target_window,
                retry_full=body.retry_full,
                timeout=CHAT_TIMEOUT,
                is_api_key=is_api_key,
                active_view=body.active_view,
            )
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            await _put_or_drop(('error', {'detail': 'Generation timed out'}))
        except Exception:
            logger.exception('Quick Ask turn failed for agent %s', agent.id)
            await _put_or_drop(('error', {'detail': 'Generation failed'}))
        finally:
            if not stream_closed:
                try:
                    queue.put_nowait(None)
                except asyncio.QueueFull:
                    if not stream_closed:
                        with contextlib.suppress(asyncio.QueueEmpty):
                            queue.get_nowait()
                        with contextlib.suppress(asyncio.QueueFull):
                            queue.put_nowait(None)

    async def event_stream():
        nonlocal stream_closed
        producer_task = asyncio.create_task(producer())
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                event_name, payload = item
                yield {'event': event_name, 'data': json.dumps(payload)}
        finally:
            stream_closed = True
            stream_closed_event.set()
            # SSE disconnect MUST NOT cancel handed-off or computer background runs,
            # nor overwrite session state owned by a detached background run.
            if detached:
                if not producer_task.done():
                    _DETACHED_TASKS.add(producer_task)
                    producer_task.add_done_callback(_DETACHED_TASKS.discard)
            elif not producer_task.done():
                producer_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await producer_task
                if detached:
                    if not producer_task.done():
                        _DETACHED_TASKS.add(producer_task)
                        producer_task.add_done_callback(_DETACHED_TASKS.discard)
                else:
                    try:
                        trim_unmatched_trailing_tool_calls(session)
                        await session.save()
                    except Exception:
                        logger.exception('Could not save session %s after Quick Ask disconnect', session.id)

    return EventSourceResponse(event_stream())


@quick_ask_api.post('/agents/{agent_id}/quick-ask/warm', dependencies=[Depends(require('chat'))])
async def quick_ask_warm(
    agent_id: str,
    request: Request,
    mode: QuickAskMode | None = None,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    """Pre-warm a poolable RPC/ACP Quick Ask harness for ``agent_id`` (non-blocking, safe to repeat)."""
    agent = await _visible_agent_or_404(agent_id, ctx)
    if not ctx.agent_allowed(agent.id):
        raise HTTPException(status_code=403, detail='API key not allowed for this agent')
    requested_mode: QuickAskMode = mode or 'auto'
    if mode is None:
        _install_bounded_receive(request, 4096)
        try:
            raw_body = await request.body()
        except _RequestBodyTooLarge as exc:
            raise _body_limit_error() from exc
        if raw_body and raw_body.strip():
            try:
                parsed = json.loads(raw_body)
            except Exception:
                parsed = None
            if isinstance(parsed, dict):
                body_mode = str(parsed.get('mode') or '').strip().lower()
                if body_mode in ('auto', 'fast', 'deep', 'computer', 'show'):
                    requested_mode = body_mode  # type: ignore[assignment]
    user_key = _user_key(ctx.user)
    owner_key = agent_access.owner_key(ctx.user)
    tool_context = replace(
        ctx.tool_execution_context(),
        user_id=user_key,
        agent_id=str(agent.id),
    )
    return await warm_quick_ask_harness(
        agent=agent,
        user_key=user_key,
        owner_key=owner_key,
        tool_context=tool_context,
        is_api_key=bool(ctx.api_key),
        mode=requested_mode,
    )


def _read_quick_targets() -> dict[str, Any]:
    try:
        from cognitrix.computer import get_driver, is_own_app

        driver = get_driver()
    except Exception:
        return {'available': False, 'foreground_window_id': None, 'windows': []}

    try:
        raw_windows = list(driver.list_windows() or [])
    except Exception:
        logger.debug('Could not list windows for /computer/quick-targets', exc_info=True)
        return {'available': False, 'foreground_window_id': None, 'windows': []}

    fg_id: int | None = None
    try:
        backend = getattr(driver, 'backend', None)
        fg_fn = getattr(backend, 'foreground', None) if backend is not None else getattr(driver, 'foreground', None)
        if callable(fg_fn):
            raw_fg = fg_fn()
            if raw_fg is not None and not isinstance(raw_fg, bool):
                parsed = int(raw_fg)
                if parsed > 0:
                    fg_id = parsed
    except Exception:
        fg_id = None

    windows: list[dict[str, Any]] = []
    returned_ids: set[int] = set()
    for win in raw_windows:
        try:
            wid = int(getattr(win, 'id', 0))
        except (TypeError, ValueError):
            continue
        if wid <= 0:
            continue
        app = str(getattr(win, 'app', '') or '')
        title = str(getattr(win, 'title', '') or '')
        if getattr(win, 'own', False) or is_own_app(app) or getattr(win, 'blocked', None):
            continue
        returned_ids.add(wid)
        windows.append({
            'window_id': wid,
            'app': app,
            'title': title,
        })

    if fg_id is not None and fg_id not in returned_ids:
        fg_id = None

    return {
        'available': True,
        'foreground_window_id': fg_id,
        'windows': windows,
    }


@quick_ask_api.get('/computer/quick-targets')
async def computer_quick_targets(ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """List open non-Cognitrix, non-blocked windows and foreground window id for Quick Ask."""
    if not (_is_desktop() or await agent_access.is_admin(ctx.user)):
        raise HTTPException(
            status_code=403,
            detail='Only admins can list host windows on a shared server.',
        )
    return await asyncio.to_thread(_read_quick_targets)
