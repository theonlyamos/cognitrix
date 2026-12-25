"""Projects (cognitrix/projects): chats and tasks grouped with shared
instructions, agents, folders, knowledge, memories and a computer.

Browser sessions only.

    GET    /projects                         the person's projects (?archived=true for archived ones),
                                             each with chats, last_active, running and waiting counts
    POST   /projects                         create {name, description?, instructions?, color?, agents?,
                                             folders?, repos?, knowledge?, computer?, pc_folders?,
                                             use_account_memory?, watch_prs?}
                                             repos: [{repo: 'owner/name' or a GitHub link, branch?}], checked
                                             with GitHub (projects/repos.py)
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
    GET    /projects/github/repos            the person's GitHub repositories for the picker (?q=)
                                             {connected, repos: [{repo, description, default_branch, private,
                                             can_push, pushed_at}]}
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
    repos: list[dict[str, Any] | str] | None = None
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


def _running_now(run_key: str) -> set[str]:
    """The caller's chats with a turn running now: one look at the run registry per request."""
    from cognitrix.sessions import runs as chat_runs

    try:
        return {run.session_id for run in chat_runs.active_runs(run_key)}
    except Exception:
        logger.debug('Could not read running chats', exc_info=True)
        return set()


def _prompt(kind: str, request_id: str, session_id: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    extra = extra or {}
    return {
        'id': request_id, 'kind': kind, 'session_id': session_id,
        'tool_name': str(extra.get('tool_name') or ''), 'agent_name': str(extra.get('agent_name') or ''),
        'risk_level': str(extra.get('risk_level') or ''), 'created_at': extra.get('created_at'),
    }


def _waiting(run_key: str, session_ids: set[str], running: set[str]) -> dict[str, list[dict[str, Any]]]:
    """Approvals and questions each of these chats is waiting on the person for.

    Only for chats the caller owns (the ids come from their own chat index).
    Covers what the Inbox shows: chat approvals, questions (found by their
    chat, not the page's stream id), and prompts a turn running on another
    of the person's devices asked (kept in its mirror run here)."""
    out: dict[str, list[dict[str, Any]]] = {}
    if not session_ids:
        return out
    seen: set[tuple[str, str]] = set()

    def add(item: dict[str, Any]) -> None:
        key = (item['kind'], item['id'])
        if key not in seen:
            seen.add(key)
            out.setdefault(item['session_id'], []).append(item)

    try:
        from cognitrix.safety import approval_gate

        for request_id, entry in list(approval_gate._WEB_PENDING.items()):
            session_id = str(entry.get('session_id') or '')
            future = entry.get('future')
            if session_id not in session_ids or (future is not None and future.done()):
                continue
            add(_prompt('approval', request_id, session_id, entry))
    except Exception:
        logger.debug('Could not read waiting approvals', exc_info=True)
    try:
        from cognitrix.questions import broker

        for pending in list(broker._PENDING.values()):
            session_id = str(pending.context.session_id or '')
            if (str(pending.context.user_key) != run_key or session_id not in session_ids
                    or pending.future.done()):
                continue
            add(_prompt('question', pending.request_id, session_id))
    except Exception:
        logger.debug('Could not read waiting questions', exc_info=True)
    try:
        from cognitrix.devices.turns import pending_remote
        from cognitrix.sessions import runs as chat_runs

        for session_id in running & session_ids:
            run = chat_runs.get_run(run_key, session_id)
            for event in list(run.events if run is not None else ()):
                kind = str(event.get('type') or '').removesuffix('_request')
                request_id = str(event.get('request_id') or '')
                if kind in ('approval', 'question') and request_id and pending_remote(run_key, kind, request_id):
                    add(_prompt(kind, request_id, session_id, event))
    except Exception:
        logger.debug('Could not read prompts from other devices', exc_info=True)
    return out


def _worker_of(row: Any) -> bool:
    """A swarm worker's or arena contender's chat: these open from their lead chat or match."""
    started = getattr(row, 'started_by', None) or {}
    return bool(started.get('swarm_id') or started.get('arena_id'))


def _lead_of(row: Any) -> str:
    """The chat a swarm worker reports to, where its card (and so its prompts) open."""
    started = getattr(row, 'started_by', None) or {}
    return str(started.get('session_id') or '') if started.get('swarm_id') else ''


def _chat_state(session_id: str, waiting: dict[str, list[dict[str, Any]]], running: set[str]) -> str:
    """One rule for the list and a project page: a chat waiting on the person isn't counted as running."""
    if session_id in waiting:
        return 'waiting'
    return 'running' if session_id in running else ''


def _fold_workers(waiting: dict[str, list[dict[str, Any]]], lead: dict[str, str]) -> None:
    """Move a swarm worker's prompts onto its lead chat, which is where the person can open them."""
    for worker, parent in lead.items():
        items = waiting.pop(worker, None)
        if items:
            waiting.setdefault(parent, []).extend({**item, 'session_id': parent, 'worker_session_id': worker}
                                                  for item in items)


async def _chats_of(user_id: str, project_id: str, leads: dict[str, str] | None = None) -> list[dict[str, Any]]:
    from cognitrix.sessions.groups import group_summary_fields, timestamp_sort_key
    from cognitrix.sessions.index import KIND_AGENT, KIND_TEAM, ChatIndex

    rows = await ChatIndex.find({'user_id': str(user_id), 'project_id': str(project_id)}) or []
    if leads is not None:
        leads.update({row.session_id: _lead_of(row) for row in rows if _lead_of(row)})
    rows = [row for row in rows if not _worker_of(row)]
    chats = [{
        'id': row.session_id,
        'title': row.custom_title or row.title,
        'agent_id': row.agent_id or None,
        'team_id': row.team_id or None,
        'kind': row.kind,
        **group_summary_fields(row),
        'message_count': row.message_count,
        'updated_at': row.changed,
    } for row in rows if row.kind in (KIND_AGENT, KIND_TEAM) and not row.incognito]
    chats.sort(key=lambda c: timestamp_sort_key(c.get('updated_at')), reverse=True)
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
    from cognitrix.sessions.groups import timestamp_sort_key
    from cognitrix.sessions.index import ChatIndex

    run_key = _run_key(ctx)
    running = _running_now(run_key)
    empty = {'chats': 0, 'last_active': '', 'running': 0, 'waiting': 0}
    counts: dict[str, dict[str, Any]] = {}
    project_of: dict[str, str] = {}
    titles: dict[str, str] = {}
    leads: dict[str, str] = {}
    for row in await ChatIndex.find({'user_id': owner}) or []:
        if not row.project_id or row.incognito or row.archived:
            continue
        if _worker_of(row):
            if _lead_of(row):
                leads[row.session_id] = _lead_of(row)
            continue
        entry = counts.setdefault(row.project_id, dict(empty))
        entry['chats'] += 1
        if row.changed and (
            not entry['last_active']
            or timestamp_sort_key(row.changed) > timestamp_sort_key(entry['last_active'])
        ):
            entry['last_active'] = row.changed
        project_of[row.session_id] = row.project_id
        titles[row.session_id] = row.custom_title or row.title
    leads = {worker: lead for worker, lead in leads.items() if lead in project_of}
    waiting = _waiting(run_key, set(project_of) | set(leads), running)
    _fold_workers(waiting, leads)
    for session_id, project_id in project_of.items():
        state = _chat_state(session_id, waiting, running)
        if state:
            counts[project_id][state] += 1
    shown = {str(p.id) for p in rows}
    items: list[dict[str, Any]] = []
    for session_id, found in waiting.items():
        if session_id in project_of and project_of[session_id] in shown:
            items += [{**item, 'project_id': project_of[session_id], 'chat_title': titles.get(session_id, '')}
                      for item in found]
    items.sort(key=lambda i: timestamp_sort_key(i.get('created_at')), reverse=True)
    return {'projects': [store.view(p, counts.get(str(p.id), dict(empty))) for p in rows], 'waiting': items}


@projects_api.post('')
async def create_project(body: ProjectBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    try:
        row = await store.create(_owner(ctx), body.model_dump(exclude_none=True))
    except ProjectError as exc:
        raise _error(exc) from None
    return store.view(row, {'chats': 0, 'last_active': ''})


@projects_api.get('/github/repos')
async def github_repos(q: str = '', ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.projects import repos

    try:
        return await repos.list_github_repos(_owner(ctx), q)
    except repos.RepoError as exc:
        raise HTTPException(status_code=exc.status, detail={'code': exc.code, 'message': exc.message}) from None


@projects_api.get('/{project_id}')
async def get_project(project_id: str, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    row = await _mine(ctx, project_id)
    owner = _owner(ctx)
    leads: dict[str, str] = {}
    chats = await _chats_of(owner, str(row.id), leads)
    run_key = _run_key(ctx)
    running = _running_now(run_key)
    ids = {c['id'] for c in chats}
    leads = {worker: lead for worker, lead in leads.items() if lead in ids}
    waiting = _waiting(run_key, ids | set(leads), running)
    _fold_workers(waiting, leads)
    titles = {c['id']: c['title'] for c in chats}
    for chat in chats:
        chat['state'] = _chat_state(chat['id'], waiting, running)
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
    report: dict[str, Any] = {}
    touched = await store.delete(row, delete_chats=delete_chats, report=report)
    if touched:
        from cognitrix.sessions.index import ChatIndex, refresh

        for entry in await ChatIndex.find({'project_id': str(row.id)}) or []:
            await refresh(entry.session_id, preserve_changed=True)
    return {'deleted': True, 'chats': touched, 'kept_repos': report.get('kept_repos', '')}


@projects_api.put('/chats/{session_id}')
async def move_chat(session_id: str, body: MoveBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.sessions.index import refresh

    try:
        session = await store.move_chat(_owner(ctx), session_id, body.project_id)
    except ProjectError as exc:
        raise _error(exc) from None
    await refresh(session_id, preserve_changed=True)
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
