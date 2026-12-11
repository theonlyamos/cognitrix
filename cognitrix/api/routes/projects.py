"""Projects (cognitrix/projects): chats and tasks grouped with shared
instructions, agents, folders, knowledge, memories and a computer.

Browser sessions only.

    GET    /projects                         the person's projects (?archived=true for archived ones),
                                             each with chats, last_active, running and waiting counts
    POST   /projects                         create {name, description?, instructions?, color?, agents?,
                                             folders?, knowledge?, computer?, pc_folders?, use_account_memory?,
                                             watch_prs?}
    GET    /projects/{id}                    one project with its chats (each with a state) and tasks,
                                             plus waiting: approvals and questions its chats are waiting on
    PATCH  /projects/{id}                    change any of the fields above, pinned, archived
    DELETE /projects/{id}                    remove it (?delete_chats=true also deletes its chats)
    PUT    /projects/chats/{session_id}      move a chat {project_id | null}
    PUT    /projects/tasks/{task_id}         move a task {project_id | null}
    GET    /projects/chats/{session_id}/team Project team for a chat: {on, available, team}
    PUT    /projects/chats/{session_id}/team turn it on or off {on}
    GET    /projects/{id}/memories           the project's own memories
    POST   /projects/{id}/memories           add one {content}
    GET    /projects/{id}/changes            file changes across the project's chats
    GET    /projects/{id}/pull-requests      pull requests watched from the project's chats and tasks
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from cognitrix.common.security import AuthContext, jwt_only
from cognitrix.projects import store
from cognitrix.projects.store import ProjectError

logger = logging.getLogger('cognitrix.projects')

projects_api = APIRouter(prefix='/projects')

MAX_CHANGE_CHATS = 30


def _owner(ctx: AuthContext) -> str:
    from cognitrix.agents.access import owner_key

    return owner_key(ctx.user)


def _error(exc: ProjectError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail={'code': exc.code, 'message': exc.message})


async def _mine(ctx: AuthContext, project_id: str):
    row = await store.project_of(_owner(ctx), project_id)
    if row is None:
        raise HTTPException(status_code=404, detail='Project not found')
    return row


class ProjectBody(BaseModel):
    name: str | None = None
    description: str | None = None
    instructions: str | None = None
    color: str | None = None
    agents: list[str] | None = None
    folders: list[dict[str, Any]] | None = None
    knowledge: list[str] | None = None
    computer: str | None = None
    pc_folders: list[str] | None = None
    use_account_memory: bool | None = None
    watch_prs: bool | None = None
    pinned: bool | None = None
    archived: bool | None = None
    read_instructions: bool | None = None


class MoveBody(BaseModel):
    project_id: str | None = None


class MemoryBody(BaseModel):
    content: str


def _run_key(ctx: AuthContext) -> str:
    """The key chat runs, approvals and questions are kept under (as in routes/sessions.py)."""
    return str(getattr(ctx.user, 'id', None) or getattr(ctx.user, 'email', 'anon'))


def _running(run_key: str, session_id: str) -> bool:
    from cognitrix.sessions import runs as chat_runs

    run = chat_runs.get_run(run_key, session_id)
    return bool(run and run.running)


def _waiting(run_key: str, session_ids: set[str]) -> dict[str, list[dict[str, Any]]]:
    """Approvals and questions each of these chats is waiting on the person for.

    Only for chats the caller owns (the ids come from their own chat index)."""
    out: dict[str, list[dict[str, Any]]] = {}
    if not session_ids:
        return out
    try:
        from cognitrix.safety import approval_gate

        for request_id, entry in list(approval_gate._WEB_PENDING.items()):
            session_id = str(entry.get('session_id') or '')
            future = entry.get('future')
            if session_id not in session_ids or (future is not None and future.done()):
                continue
            out.setdefault(session_id, []).append({
                'id': request_id,
                'kind': 'approval',
                'session_id': session_id,
                'tool_name': str(entry.get('tool_name') or ''),
                'agent_name': str(entry.get('agent_name') or ''),
                'risk_level': str(entry.get('risk_level') or ''),
                'created_at': entry.get('created_at'),
            })
    except Exception:
        logger.debug('Could not read waiting approvals', exc_info=True)
    try:
        from cognitrix.questions import broker

        for session_id in session_ids:
            if broker.pending_question(run_key, session_id) is not None:
                out.setdefault(session_id, []).append({
                    'id': f'question-{session_id}', 'kind': 'question', 'session_id': session_id,
                    'tool_name': '', 'agent_name': '', 'risk_level': '', 'created_at': None,
                })
    except Exception:
        logger.debug('Could not read waiting questions', exc_info=True)
    return out


async def _chats_of(user_id: str, project_id: str) -> list[dict[str, Any]]:
    from cognitrix.sessions.index import KIND_AGENT, KIND_TEAM, ChatIndex

    rows = await ChatIndex.find({'user_id': str(user_id), 'project_id': str(project_id)}) or []
    chats = [{
        'id': row.session_id,
        'title': row.custom_title or row.title,
        'agent_id': row.agent_id or None,
        'team_id': row.team_id or None,
        'kind': row.kind,
        'pinned': row.pinned,
        'archived': row.archived,
        'message_count': row.message_count,
        'updated_at': row.changed,
    } for row in rows if row.kind in (KIND_AGENT, KIND_TEAM) and not row.incognito]
    chats.sort(key=lambda c: str(c['updated_at'] or ''), reverse=True)
    return chats


async def _tasks_of(user_id: str, project_id: str) -> list[dict[str, Any]]:
    try:
        from cognitrix.tasks.base import Task

        rows = await Task.find({'project_id': str(project_id)}) or []
    except Exception:
        return []
    return [{'id': str(t.id), 'title': getattr(t, 'title', '') or getattr(t, 'description', '')[:80],
             'status': str(getattr(getattr(t, 'status', ''), 'value', getattr(t, 'status', '')) or '')}
            for t in rows if str(getattr(t, 'owner_id', '') or '') == str(user_id)
            and not getattr(t, 'deleted_at', None)]


@projects_api.get('')
async def list_projects(archived: bool = False, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    owner = _owner(ctx)
    rows = await store.projects_of(owner, archived=archived)
    from cognitrix.sessions.index import ChatIndex

    run_key = _run_key(ctx)
    empty = {'chats': 0, 'last_active': '', 'running': 0, 'waiting': 0}
    counts: dict[str, dict[str, Any]] = {}
    project_of: dict[str, str] = {}
    titles: dict[str, str] = {}
    for row in await ChatIndex.find({'user_id': owner}) or []:
        if not row.project_id or row.incognito or row.archived:
            continue
        entry = counts.setdefault(row.project_id, dict(empty))
        entry['chats'] += 1
        entry['last_active'] = max(entry['last_active'], row.changed or '')
        if _running(run_key, row.session_id):
            entry['running'] += 1
        project_of[row.session_id] = row.project_id
        titles[row.session_id] = row.custom_title or row.title
    waiting = _waiting(run_key, set(project_of))
    shown = {str(p.id) for p in rows}
    items: list[dict[str, Any]] = []
    for session_id, found in waiting.items():
        counts[project_of[session_id]]['waiting'] += 1
        if project_of[session_id] in shown:
            items += [{**item, 'project_id': project_of[session_id], 'chat_title': titles.get(session_id, '')}
                      for item in found]
    items.sort(key=lambda i: str(i.get('created_at') or ''), reverse=True)
    return {'projects': [store.view(p, counts.get(str(p.id), dict(empty))) for p in rows], 'waiting': items}


@projects_api.post('')
async def create_project(body: ProjectBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    try:
        row = await store.create(_owner(ctx), body.model_dump(exclude_none=True))
    except ProjectError as exc:
        raise _error(exc) from None
    return store.view(row, {'chats': 0, 'last_active': ''})


@projects_api.get('/{project_id}')
async def get_project(project_id: str, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    row = await _mine(ctx, project_id)
    owner = _owner(ctx)
    chats = await _chats_of(owner, str(row.id))
    run_key = _run_key(ctx)
    waiting = _waiting(run_key, {c['id'] for c in chats})
    titles = {c['id']: c['title'] for c in chats}
    for chat in chats:
        chat['state'] = 'waiting' if chat['id'] in waiting else 'running' if _running(run_key, chat['id']) else ''
    items = [{**item, 'chat_title': titles.get(sid, '')} for sid, rows in waiting.items() for item in rows]
    return store.view(row, {'chats': chats, 'tasks': await _tasks_of(owner, str(row.id)), 'waiting': items})


@projects_api.patch('/{project_id}')
async def update_project(project_id: str, body: ProjectBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    row = await _mine(ctx, project_id)
    try:
        row = await store.update(row, body.model_dump(exclude_unset=True))
    except ProjectError as exc:
        raise _error(exc) from None
    return store.view(row)


@projects_api.delete('/{project_id}')
async def delete_project(project_id: str, delete_chats: bool = False,
                         ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    row = await _mine(ctx, project_id)
    touched = await store.delete(row, delete_chats=delete_chats)
    if touched:
        from cognitrix.sessions.index import ChatIndex, refresh

        for entry in await ChatIndex.find({'project_id': str(row.id)}) or []:
            await refresh(entry.session_id)
    return {'deleted': True, 'chats': touched}


@projects_api.put('/chats/{session_id}')
async def move_chat(session_id: str, body: MoveBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.sessions.index import refresh

    try:
        session = await store.move_chat(_owner(ctx), session_id, body.project_id)
    except ProjectError as exc:
        raise _error(exc) from None
    await refresh(session_id)
    return {'id': session_id, 'project_id': getattr(session, 'project_id', None)}


class TeamBody(BaseModel):
    on: bool


async def _team_view(session: Any, owner: str) -> dict[str, Any]:
    from cognitrix.projects.team import can_lead, team_agents, team_on

    project = await store.project_of(owner, session.project_id) if session.project_id else None
    agents = await team_agents(project, owner) if project is not None else []
    available = can_lead(project, agents)
    return {
        # The chat's project, also for chats the chat list leaves out (swarm workers).
        'project_id': str(project.id) if project is not None else None,
        'on': team_on(session) and available,
        'available': available,
        'team': [{'id': str(a.id), 'name': str(a.name or '')} for a in agents],
    }


@projects_api.get('/chats/{session_id}/team')
async def chat_team(session_id: str, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.api.routes.sessions import _load_authorized_session

    _, session = await _load_authorized_session(session_id, ctx)
    return await _team_view(session, _owner(ctx))


@projects_api.put('/chats/{session_id}/team')
async def set_chat_team(session_id: str, body: TeamBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """Project team: the chat's agent leads the project's agents from its next message."""
    from cognitrix.api.routes.sessions import _load_authorized_session
    from cognitrix.sessions.base import Session

    _, session = await _load_authorized_session(session_id, ctx)
    view = await _team_view(session, _owner(ctx))
    if body.on and not view['available']:
        raise HTTPException(status_code=400, detail='Project team needs a chat in a project with two or more agents.')
    await Session.update_one({'id': str(session.id)}, {'project_team': bool(body.on)})
    session.project_team = bool(body.on)
    return await _team_view(session, _owner(ctx))


@projects_api.put('/tasks/{task_id}')
async def move_task(task_id: str, body: MoveBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.tasks.base import Task

    owner = _owner(ctx)
    task = await Task.get(task_id)
    if task is None or str(getattr(task, 'owner_id', '') or '') != owner:
        raise HTTPException(status_code=404, detail='Task not found')
    if body.project_id and await store.project_of(owner, body.project_id) is None:
        raise HTTPException(status_code=404, detail='Project not found')
    await Task.update_one({'id': task.id}, {'project_id': body.project_id or None})
    return {'id': task_id, 'project_id': body.project_id or None}


@projects_api.get('/{project_id}/memories')
async def project_memories(project_id: str, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.memory import saved

    row = await _mine(ctx, project_id)
    rows = await saved.list_memories(_owner(ctx), project_id=str(row.id))
    return {'memories': [saved.project(m) for m in rows]}


@projects_api.post('/{project_id}/memories')
async def add_project_memory(project_id: str, body: MemoryBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.memory import saved

    row = await _mine(ctx, project_id)
    try:
        memory, _created = await saved.add(_owner(ctx), body.content, scope='project', project_id=str(row.id),
                                           source='user', by='person')
    except saved.MemoryError_ as exc:
        raise HTTPException(status_code=400, detail={'code': exc.code, 'message': exc.message}) from None
    return saved.project(memory)


@projects_api.get('/{project_id}/changes')
async def project_changes(project_id: str, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """File changes waiting for review in the project's chats, newest chat
    first. Each chat's changes are reviewed with the chat's own changes API
    (GET/POST /sessions/{id}/changes)."""
    from cognitrix.file_changes.service import chat_changes
    from cognitrix.sessions.base import Session

    row = await _mine(ctx, project_id)
    owner = _owner(ctx)
    chats = [c for c in await _chats_of(owner, str(row.id)) if c['kind'] == 'agent' and not c['archived']]

    async def one(chat: dict[str, Any]) -> dict[str, Any] | None:
        session = await Session.get(chat['id'])
        if session is None or str(session.user_id or '') != owner:
            return None
        try:
            changes = await chat_changes(session)
        except Exception:
            logger.debug('Could not read changes for %s', chat['id'], exc_info=True)
            return None
        sources = changes.get('sources') or []
        if not sources:
            return None
        return {'session_id': chat['id'], 'title': chat['title'], 'agent_id': chat['agent_id'],
                'updated_at': chat['updated_at'],
                'files': sum(len(s['files']) for s in sources),
                'added': sum(s['added'] for s in sources),
                'removed': sum(s['removed'] for s in sources),
                'pending': sum(s['pending'] for s in sources),
                'sources': sources}

    found = await asyncio.gather(*(one(c) for c in chats[:MAX_CHANGE_CHATS]))
    # With the shared project sandbox every chat sees the same sandbox copy:
    # show it once, under the newest chat. Otherwise each agent has its own
    # sandbox, so the same folder name is a different copy.
    shared = row.computer == 'sandbox'
    seen: set[str] = set()
    out = []
    for chat in (c for c in found if c):
        kept = []
        for src in chat['sources']:
            if shared and src.get('kind') == 'sandbox':
                if src['key'] in seen:
                    continue
                seen.add(src['key'])
            kept.append(src)
        if not kept:
            continue
        chat.update(sources=kept, files=sum(len(s['files']) for s in kept),
                    added=sum(s['added'] for s in kept), removed=sum(s['removed'] for s in kept),
                    pending=sum(s['pending'] for s in kept))
        out.append(chat)
    return {
        'chats': out,
        'files': sum(c['files'] for c in out),
        'added': sum(c['added'] for c in out),
        'removed': sum(c['removed'] for c in out),
        'pending': sum(c['pending'] for c in out),
    }


@projects_api.get('/{project_id}/pull-requests')
async def project_pull_requests(project_id: str, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """Pull requests watched from the project's chats and tasks, the ones
    still watched first. Stop or remove one with /github/watches/{id}."""
    from cognitrix.tasks import pr_watch

    row = await _mine(ctx, project_id)
    owner = _owner(ctx)
    watches = [w for w in await pr_watch.watches_for(owner) if str(w.project_id or '') == str(row.id)]
    return {'pull_requests': [await pr_watch.describe(w) for w in watches],
            'watch_prs': bool(getattr(row, 'watch_prs', True)),
            'github_connected': await pr_watch.github_connection(owner) is not None}
