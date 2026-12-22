"""Quick Ask & Instant Skydive HTTP/SSE endpoints.

- ``POST /agents/{agent_id}/quick-ask``: SSE stream for Fast Quick Ask triage,
  0-hop / natural Skydive computer actions, inline model upgrade, and decoupled
  background handoff on the same ``session_id``.
- ``GET /computer/quick-targets``: fast read-only list of open non-Cognitrix
  windows plus the foreground ``window_id`` for the Quick Ask target chip.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from dataclasses import replace
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from cognitrix.agents import access as agent_access
from cognitrix.api.routes.agents import (
    CHAT_TIMEOUT,
    _resolve_generate_session,
    _user_key,
    _visible_agent_or_404,
)
from cognitrix.common.security import AuthContext, get_auth_context, jwt_only, require
from cognitrix.sessions.quick_ask import (
    QuickAskInputSource,
    QuickAskMode,
    QuickAskTargetWindow,
    run_quick_ask_turn,
)

logger = logging.getLogger('cognitrix.log')

quick_ask_api = APIRouter()


class QuickAskRequest(BaseModel):
    message: str
    session_id: str | None = None
    mode: QuickAskMode = 'auto'
    input_source: QuickAskInputSource = 'keyboard'
    target_window: QuickAskTargetWindow | None = None
    retry_full: bool = False


@quick_ask_api.post('/agents/{agent_id}/quick-ask', dependencies=[Depends(require('chat'))])
async def quick_ask(
    agent_id: str,
    body: QuickAskRequest,
    request: Request,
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

    queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue(maxsize=512)
    detached = False

    def mark_detached() -> None:
        nonlocal detached
        detached = True

    async def emit(event_name: str, payload: dict[str, Any]) -> None:
        await queue.put((event_name, payload))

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
            )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            await queue.put(('error', {'detail': 'Generation timed out'}))
        except Exception:
            logger.exception('Quick Ask turn failed for agent %s', agent.id)
            await queue.put(('error', {'detail': 'Generation failed'}))
        finally:
            await queue.put(None)

    producer_task = asyncio.create_task(producer())

    async def event_stream():
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                event_name, payload = item
                yield {'event': event_name, 'data': json.dumps(payload)}
        finally:
            # SSE disconnect MUST NOT cancel handed-off or computer background runs,
            # nor overwrite session state owned by a detached background run.
            if not detached and not producer_task.done():
                producer_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await producer_task
                if not detached:
                    try:
                        await session.save()
                    except Exception:
                        logger.exception('Could not save session %s after Quick Ask disconnect', session.id)

    return EventSourceResponse(event_stream())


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
    excluded_ids: set[int] = set()
    for win in raw_windows:
        try:
            wid = int(getattr(win, 'id', 0))
        except (TypeError, ValueError):
            continue
        app = str(getattr(win, 'app', '') or '')
        title = str(getattr(win, 'title', '') or '')
        if getattr(win, 'own', False) or is_own_app(app):
            excluded_ids.add(wid)
            continue
        windows.append({
            'window_id': wid,
            'app': app,
            'title': title,
        })

    if fg_id is not None and fg_id in excluded_ids:
        fg_id = None

    return {
        'available': True,
        'foreground_window_id': fg_id,
        'windows': windows,
    }


@quick_ask_api.get('/computer/quick-targets')
async def computer_quick_targets(ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """List open non-Cognitrix windows and foreground window id for Quick Ask."""
    _ = ctx
    return await asyncio.to_thread(_read_quick_targets)
