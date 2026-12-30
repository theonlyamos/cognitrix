"""Live voice mode in chats on a realtime model (OpenAI Realtime, Gemini Live).

``POST /audio/live`` checks the person, picks the live service, voice and
model, writes the model's instructions (with the chat so far) and returns a
one-use ticket; ``/audio/live/socket?ticket=...`` then carries the
conversation (browsers can't put a session header on a websocket). See
:mod:`cognitrix.sessions.live_voice`.
"""
from __future__ import annotations

import time
from collections import defaultdict, deque
from types import SimpleNamespace
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, WebSocket
from pydantic import BaseModel, Field

from cognitrix.agents import access as agent_access
from cognitrix.common.security import AuthContext, get_auth_context, jwt_only
from cognitrix.sessions import live_voice

live_voice_api = APIRouter(prefix='/audio/live')

STARTS_PER_MINUTE = 10
_starts: dict[str, deque[float]] = defaultdict(deque)


class LiveStart(BaseModel):
    session_id: str | None = Field(default=None, max_length=100)
    agent_id: str | None = Field(default=None, max_length=100)
    provider: str = Field(default='', max_length=20)
    """'' picks the first live service with a key."""
    voice: str = Field(default='', max_length=80)
    model: str = Field(default='', max_length=80)
    desktop_mode: bool = False


def _rate(user_key: str) -> None:
    now = time.monotonic()
    recent = _starts[user_key]
    while recent and now - recent[0] > 60:
        recent.popleft()
    if len(recent) >= STARTS_PER_MINUTE:
        raise HTTPException(status_code=429, detail='Voice mode was started too often. Wait a minute.')
    recent.append(now)


@live_voice_api.post('', dependencies=[Depends(jwt_only)])
async def start_live_voice(body: LiveStart, ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    from cognitrix.meetings import voice
    from cognitrix.sessions.side_questions import history_text

    user_key = agent_access.owner_key(ctx.user)
    _rate(user_key)
    reader, talker = await voice.voices_for(user_key, SimpleNamespace(
        speech_provider='', speech_voice='', realtime_provider=body.provider.strip(),
        realtime_voice=body.voice.strip(), realtime_model=body.model.strip()))
    agent = None
    history = ''
    if body.session_id:
        from cognitrix.api.routes.sessions import _load_authorized_session

        _, session = await _load_authorized_session(body.session_id, ctx)
        agent = await session.agent
        history = history_text(list(session.chat or []))
    elif body.agent_id:
        agent = await agent_access.find_visible_agent(user_key, agent_id=body.agent_id)
    if not talker:
        capabilities = await live_voice.classic_capabilities(user_key, reader=reader)
        return live_voice.classic_start_payload(capabilities, desktop_mode=body.desktop_mode)
    name = str(getattr(agent, 'name', '') or 'the agent')
    description = str(getattr(agent, 'description', '') or '')[:400]
    resolved_agent_id = str(getattr(agent, 'id', '') or '')
    resolved_agent_name = str(getattr(agent, 'name', '') or '')
    ticket = live_voice.issue(live_voice.Ticket(
        user_key=user_key, provider=talker.provider, api_key=talker.api_key, model=talker.model,
        voice=talker.voice,
        instructions=live_voice.instructions(name, history, description, desktop_mode=body.desktop_mode),
        tools=live_voice.live_tools(name),
        desktop_mode=body.desktop_mode,
        session_id=str(body.session_id or ''),
        agent_id=resolved_agent_id,
        agent_name=resolved_agent_name))
    return {
        'mode': live_voice.REALTIME_MODE,
        'path': f'audio/live/socket?ticket={ticket}',
        'provider': talker.provider,
        'model': talker.model,
        'voice': talker.voice,
        'input_rate': live_voice.INPUT_RATES[talker.provider],
        'output_rate': live_voice.OUTPUT_RATE,
        'desktop_mode': body.desktop_mode,
    }


@live_voice_api.websocket('/socket')
async def live_voice_socket(websocket: WebSocket, ticket: str = '') -> None:
    entry = live_voice.redeem(ticket)
    if entry is None:
        await websocket.close(code=4401)
        return
    await websocket.accept()
    await live_voice.relay(websocket, entry)
