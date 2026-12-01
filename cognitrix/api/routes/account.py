"""The signed-in person's own data in one file: agents, chats, tasks, teams and
saved memories. A backup they can keep, read or move elsewhere. Keys,
passwords and saved sign-ins are never part of it. Browser sessions only.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from cognitrix.agents import access as agent_access
from cognitrix.common.security import AuthContext, jwt_only, redact_secrets
from cognitrix.config import VERSION

logger = logging.getLogger('cognitrix.log')

account_api = APIRouter(prefix='/account')


def _messages(chat) -> list[dict]:
    """Text of a chat, without inline image data or tool plumbing."""
    out = []
    for message in chat or []:
        if not isinstance(message, dict) or not isinstance(message.get('content'), str):
            continue
        if message.get('type') not in (None, 'text'):
            continue
        entry = {'role': message.get('role'), 'content': message['content']}
        for key in ('name', 'timestamp'):
            if message.get(key):
                entry[key] = message[key]
        out.append(entry)
    return out


class AutoApproveBody(BaseModel):
    on: bool


@account_api.get('/auto-approve')
async def get_auto_approve(ctx: AuthContext = Depends(jwt_only)):
    """The person's "Auto-approve everything" setting."""
    from cognitrix.safety import auto_approve_all

    return {'on': await auto_approve_all.is_on(agent_access.owner_key(ctx.user))}


@account_api.put('/auto-approve')
async def put_auto_approve(body: AutoApproveBody, ctx: AuthContext = Depends(jwt_only)):
    """Turn "Auto-approve everything" on or off: every approval card meant
    for this person is answered Yes for them while it is on."""
    from cognitrix import audit
    from cognitrix.safety import auto_approve_all

    user_key = agent_access.owner_key(ctx.user)
    on = await auto_approve_all.set_on(user_key, body.on)
    audit.record('settings', f"Turned {'on' if on else 'off'} Auto-approve everything",
                 user_id=user_key, outcome='ok', risk='high' if on else '')
    return {'on': on}


@account_api.get('/export')
async def export_my_data(ctx: AuthContext = Depends(jwt_only)):
    from cognitrix.api.routes.sessions import _owned_sessions, _session_summary
    from cognitrix.memory import saved
    from cognitrix.tasks import Task
    from cognitrix.teams.base import Team

    owner = agent_access.owner_key(ctx.user)
    agents = [
        agent for agent in await agent_access.visible_agents(owner)
        if str(getattr(agent, 'owner_id', '') or '') == owner
    ]
    for agent in agents:
        # A key typed into one agent stays on this server.
        if agent.llm is not None:
            agent.llm.api_key = ''
            agent.llm.extra_headers = None

    chats = []
    for session in await _owned_sessions(ctx):
        if getattr(session, 'incognito', False):
            continue
        summary = _session_summary(session)
        chats.append({
            'id': str(session.id),
            'agent_id': str(session.agent_id or ''),
            'title': summary['title'],
            'started': session.datetime,
            'task_id': session.task_id,
            'messages': _messages(session.chat),
        })

    tasks = [
        task.json() for task in await Task.all()
        if not getattr(task, 'deleted_at', None) and str(getattr(task, 'owner_id', '') or '') == owner
    ]
    teams = [
        team.json() for team in await Team.all()
        if str(getattr(team, 'owner_id', '') or '') == owner
    ]
    names = {str(agent.id): agent.name for agent in agents}
    memories = [saved.project(row, names) for row in await saved.list_memories(owner)]

    meetings: list[dict] = []
    skills: list[dict] = []
    try:
        from cognitrix.meetings.notes import MeetingNote
        from cognitrix.skills import personal

        meetings = [
            {'id': str(m.id), 'title': m.title, 'filename': m.filename, 'transcript': m.transcript, 'notes': m.notes}
            for m in await MeetingNote.find({'user_id': owner}) or []
        ]
        skills = [
            {'name': row.name, 'description': row.description, 'body': row.body}
            for row in await personal.skills_of(owner)
        ]
    except Exception:
        logger.exception('Could not add meetings and skills to a data export')

    appearance: dict = {}
    try:
        from cognitrix import themes

        appearance = themes.project(await themes.get_settings(owner))
    except Exception:
        logger.exception('Could not add themes to a data export')

    stamp = datetime.now(UTC)
    payload = {
        'cognitrix_export': 1,
        'version': VERSION,
        'exported_at': stamp.strftime('%Y-%m-%d %H:%M:%S UTC'),
        'account': {'name': getattr(ctx.user, 'name', ''), 'email': getattr(ctx.user, 'email', '')},
        'agents': redact_secrets([agent.json() for agent in agents]),
        'chats': chats,
        'tasks': redact_secrets(tasks),
        'teams': redact_secrets(teams),
        'memories': memories,
        'meetings': meetings,
        'skills': skills,
        'appearance': appearance,
    }
    from fastapi.encoders import jsonable_encoder

    return JSONResponse(
        jsonable_encoder(payload),
        headers={'Content-Disposition': f'attachment; filename="cognitrix-export-{stamp:%Y-%m-%d}.json"'},
    )


@account_api.post('/import')
async def import_my_data(file: UploadFile = File(...), show: bool = Form(False),
                         ctx: AuthContext = Depends(jwt_only)):
    """Bring in chats from a ChatGPT, Claude or Gemini export, or put back a
    Cognitrix export (cognitrix/sessions/chat_import.py)."""
    from cognitrix import audit
    from cognitrix.assistant.setup import main_assistant
    from cognitrix.sessions import chat_import

    owner = agent_access.owner_key(ctx.user)
    raw = await file.read(chat_import.MAX_FILE_BYTES + 1)
    try:
        parsed = await asyncio.to_thread(chat_import.parse_export, raw)
    except chat_import.ImportFailed as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    restored = {'memories': 0, 'skills': 0, 'agents': 0}
    if parsed.source == 'cognitrix':
        restored = await chat_import.restore_extras(ctx.user, owner, parsed.extras)
    agents = {}
    if parsed.source == 'cognitrix':
        agents = await chat_import.agent_map(owner, parsed.extras.get('agents') or [])
    agent = await main_assistant(owner)
    if agent is None and parsed.chats:
        raise HTTPException(status_code=422, detail='Create an agent first: imported chats need one to belong to.')
    counts = {'chats': 0, 'already_here': 0, 'left_out': 0}
    if parsed.chats:
        counts = await chat_import.save_chats(owner, str(agent.id), parsed, agents=agents,
                                              show=show or parsed.source == 'cognitrix')
    audit.record('settings', f'Imported {counts["chats"]} chats from {chat_import.SOURCES[parsed.source]}',
                 user_id=owner, outcome='ok')
    return {'source': parsed.source, 'source_name': chat_import.SOURCES[parsed.source], **counts, **restored,
            'archived': not (show or parsed.source == 'cognitrix')}
