"""The browser companion (cognitrix/browser): what the Cognitrix extension calls.

The extension signs in with a sign-in code (``POST /code-sign-in``), so every
call here carries an ordinary sign-in, shown in Settings, Sign-ins.

    GET    /browser/status   is the companion on, and is this sign-in a linked browser
    POST   /browser/link     {name, platform, version, powers} -> {device_id, token}
    POST   /browser/session  (the device token) -> a fresh sign-in token
    POST   /browser/ask      {agent_id, message, page?, session_id?, project_id?} -> the reply, streamed
    POST   /browser/send     {kind, page, note?, ...}: hand a page to an agent, chat, project, task or knowledge
    GET    /browser/shots/{id}  the picture of a page this person sent

Everything else the extension shows (agents, chats, projects, knowledge
collections) comes from the same routes the web app uses.
"""
from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from cognitrix import browser
from cognitrix.common.security import AuthContext, jwt_only

logger = logging.getLogger('cognitrix.browser')

browser_api = APIRouter(prefix='/browser')

def _user_id(ctx: AuthContext) -> str:
    return str(getattr(ctx.user, 'id', '') or '')


def _on() -> None:
    if not browser.companion_on():
        raise HTTPException(status_code=403, detail={
            'code': 'companion_off', 'message': 'Linking browsers is switched off on this server.'})


async def _linked(ctx: AuthContext, *, page: bool = True):
    """This sign-in's linked browser. ``page``: it has to be allowed to send pages
    (not needed for a message that carries none, like asking an agent to work in a tab)."""
    from cognitrix.computer.paired import PAGE
    from cognitrix.computer.paired.store import browser_of, powers_of

    _on()
    device = await browser_of(_user_id(ctx), ctx.sid)
    if device is None:
        raise HTTPException(status_code=403, detail={
            'code': 'not_linked', 'message': 'This browser is not linked to your account. Link it again in the extension.'})
    if device.paused:
        raise HTTPException(status_code=409, detail={'code': 'paused', 'message': 'This browser is paused.'})
    if page and PAGE not in powers_of(device):
        raise HTTPException(status_code=403, detail={
            'code': 'no_page', 'message': '"Ask about pages" is switched off in the extension.'})
    return device


class LinkBody(BaseModel):
    name: str = Field(default='', max_length=80)
    platform: str = Field(default='', max_length=80)
    version: str = Field(default='', max_length=40)
    powers: list[str] = Field(default_factory=list, max_length=5)


@browser_api.get('/status')
async def status(ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.computer.paired.store import browser_of, view

    device = await browser_of(_user_id(ctx), ctx.sid) if browser.companion_on() else None
    return {
        'on': browser.companion_on(),
        'linked': device is not None,
        'device': view(device) if device is not None else None,
        'account': str(getattr(ctx.user, 'name', '') or getattr(ctx.user, 'email', '') or ''),
    }


@browser_api.post('/link')
async def link(body: LinkBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """Register the signed-in extension's browser as a paired device."""
    from cognitrix.computer.paired.store import PairingError, link_browser, view

    _on()
    try:
        device, token = await link_browser(_user_id(ctx), ctx.sid, name=body.name, platform=body.platform,
                                           version=body.version, powers=body.powers)
    except PairingError as exc:
        raise HTTPException(status_code=exc.status, detail={'code': exc.code, 'message': exc.message}) from None
    from cognitrix import audit
    audit.record('settings', f'Linked the browser {device.name}', user_id=_user_id(ctx),
                 actor=str(getattr(ctx.user, 'email', '') or ''), outcome='ok')
    return {'device_id': str(device.id), 'token': token, 'device': view(device)}


@browser_api.post('/session')
async def session_token(request: Request) -> dict[str, Any]:
    """A fresh sign-in token for a linked browser, proved by its device token.

    Sign-in tokens are short-lived and a browser can stay closed for days, so
    the extension swaps its device token (the one a paired PC connects with)
    for a new sign-in token. It works only while the browser is still linked
    and its sign-in hasn't been ended in Settings, Sign-ins."""
    from cognitrix import signins
    from cognitrix.computer.paired import is_browser
    from cognitrix.computer.paired.store import device_for_token
    from cognitrix.models.user import User

    _on()
    auth = request.headers.get('authorization', '')
    token = auth[7:].strip() if auth.lower().startswith('bearer ') else ''
    device = await device_for_token(token)
    gone = HTTPException(status_code=401, detail={
        'code': 'not_linked', 'message': 'This browser is not linked to this server any more.'})
    if device is None or not is_browser(device) or not device.sign_in_sid:
        raise gone
    user = await User.get(device.user_id)
    if user is None or getattr(user, 'disabled', False):
        raise gone
    if not await signins.is_live(str(device.sign_in_sid), str(user.id)):
        raise gone
    if await _signed_in_before_cutoff(user, str(device.sign_in_sid)):
        # The password was reset (or every device signed out) after this
        # browser linked: its link ends with the rest.
        await signins.end(str(user.id), str(device.sign_in_sid))
        raise gone
    return {'access_token': signins.make_token(user, str(device.sign_in_sid)), 'token_type': 'bearer'}


async def _signed_in_before_cutoff(user, sid: str) -> bool:
    """True when the account's tokens were cut off after this sign-in was made."""
    from cognitrix import signins
    from cognitrix.models.sign_in import SignIn

    cutoff = int(getattr(user, 'tokens_valid_after', None) or 0)
    if not cutoff:
        return False
    row = await SignIn.find_one({'sid': sid})
    made = signins._parse(getattr(row, 'created_at', '')) if row is not None else None
    return made is None or int(made.timestamp()) < cutoff


class Page(BaseModel):
    url: str = Field(default='', max_length=2000)
    title: str = Field(default='', max_length=300)
    text: str = Field(default='', max_length=400_000)
    selection: str = Field(default='', max_length=40_000)
    # A small picture of the tab, as a data URL (cognitrix/browser/shots.py).
    shot: str = Field(default='', max_length=600_000)


class AskBody(BaseModel):
    agent_id: str = Field(min_length=1, max_length=80)
    message: str = Field(default='', max_length=20_000)
    page: Page | None = None
    session_id: str | None = Field(default=None, max_length=80)
    project_id: str | None = Field(default=None, max_length=80)
    # "Let the agent work in this tab": the address of the tab the person
    # shared. The chat then works in this browser, and may act on that site.
    act_on: str | None = Field(default=None, max_length=2000)


# Chats an Ask is being set up for, from the first check until its turn has
# started (or it failed): a second Ask for the same chat is turned away before
# it loads or writes anything, so it can't put an old copy of the chat back.
_asking: set[tuple[str, str]] = set()


async def _let_agent_act(device, session, address: str) -> bool:
    """The person shared a tab with the agent, in the extension: this chat
    works in this browser from now on, and that tab's site is allowed in it.
    True when the chat was working somewhere else until now. Only the two
    fields involved are written, never the chat's messages."""
    from cognitrix.browser import act
    from cognitrix.computer.paired import ACT
    from cognitrix.computer.paired.store import powers_of
    from cognitrix.tools.access import merge_grant

    if ACT not in powers_of(device):
        raise HTTPException(status_code=403, detail={
            'code': 'no_act', 'message': 'This version of the extension cannot let agents work in tabs. Update it.'})
    host = act.clean_host(address)
    if not host:
        raise HTTPException(status_code=400, detail='Agents can only work on web pages (http or https).')
    if getattr(session, 'run_id', None):
        raise HTTPException(status_code=400, detail="A task run can't work in your browser.")
    from cognitrix.sessions.base import Session
    granted = getattr(session, 'granted_access', None)
    before = str(getattr(session, 'computer', '') or '')
    if before != str(device.id):
        # Sites allowed for another browser (a work profile, say) don't come along.
        granted = act.without_sites(granted)
    session.computer = str(device.id)
    session.granted_access = merge_grant(granted, 'site', host)
    await Session.update_one({'id': session.id}, {
        'computer': session.computer, 'granted_access': session.granted_access})
    return bool(before) and before != str(device.id)


async def _chat_for(ctx: AuthContext, agent_id: str, session_id: str | None, project_id: str | None,
                    reserved: list | None = None):
    """(agent, session, tool context) for a turn: an existing chat of the person's, or a new one."""
    from cognitrix.api.routes.agents import _resolve_generate_session, _visible_agent_or_404
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.sessions.base import Session

    agent = await _visible_agent_or_404(agent_id, ctx)
    if session_id:
        # Checked and reserved with nothing awaited in between, and before the chat is
        # loaded: the copy loaded below can't be older than a turn that ran meanwhile.
        key = (_user_id(ctx), str(session_id))
        running = chat_runs.get_run(_user_id(ctx), session_id)
        if (running is not None and running.running) or key in _asking:
            raise HTTPException(status_code=409, detail='This conversation is still working on its last message')
        if reserved is not None:
            _asking.add(key)
            reserved.append(key)
    project = None
    if project_id and not session_id:
        from cognitrix.projects.store import project_of
        project = await project_of(_user_id(ctx), project_id)
        if project is None:
            raise HTTPException(status_code=404, detail='Project not found')
    binding, session = await _resolve_generate_session(agent, session_id, ctx)
    if project is not None:
        from cognitrix.projects.store import ProjectError, move_chat
        try:
            await move_chat(_user_id(ctx), str(session.id), str(project.id))
        except ProjectError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.message) from None
        session = await Session.get(session.id) or session
    tool_context = replace(ctx.tool_execution_context(), user_id=binding.user_id,
                           session_id=binding.session_id, agent_id=binding.agent_id)
    return agent, session, tool_context


def _start_turn(ctx: AuthContext, session, agent, message: str, tool_context):
    """Start the turn as a chat run: the one path the web app, chat apps and
    the extension share, so a chat never has two turns at once, the web app
    can follow the reply, and an approval the turn needs has somewhere to go
    (the Inbox and a notification). Nothing is awaited between the check and
    the start, so two requests can't both pass."""
    from cognitrix.api.routes.agents import _user_key
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions import runs as chat_runs

    key = _user_key(ctx.user)
    running = chat_runs.get_run(key, str(session.id))
    if running is not None and running.running:
        raise HTTPException(status_code=409, detail='This conversation is still working on its last message')
    run = agent_chats.run_in_background(key, agent, session, message, tool_context=tool_context)
    run.started_by_agent = False  # the person sent it, from their browser
    return run


@browser_api.post('/ask')
async def ask(body: AskBody, request: Request, ctx: AuthContext = Depends(jwt_only)):
    """One agent turn about the page the person is on, streamed: ``start``
    with the chat's id, ``chunk`` events, ``waiting`` while the turn needs
    the person (an approval or a question, answered in Cognitrix), then
    ``done``, ``stopped`` or ``error``. Closing the stream does not stop the
    turn; ``POST /agents/stop`` does."""
    import json

    from sse_starlette.sse import EventSourceResponse

    from cognitrix.sessions import runs as chat_runs

    device = await _linked(ctx, page=body.page is not None)
    page = body.page.model_dump() if body.page is not None else None
    if not body.message.strip() and not page:
        raise HTTPException(status_code=400, detail='message is required')
    reserved: list[tuple[str, str]] = []
    moved = False
    try:
        agent, session, tool_context = await _chat_for(ctx, body.agent_id, body.session_id, body.project_id, reserved)
        if body.act_on:
            moved = await _let_agent_act(device, session, body.act_on)
        sid = str(session.id)
        run = _start_turn(ctx, session, agent, browser.page_message(body.message, page, _keep_shot(ctx, page)),
                          tool_context)
    finally:
        for key in reserved:
            _asking.discard(key)

    def event(name: str, **data: Any) -> dict[str, str]:
        return {'event': name, 'data': json.dumps({'session_id': sid, **data})}

    async def events():
        # moved: the chat was working on another computer and now works in this browser.
        yield event('start', **({'moved': True} if moved else {}))
        async for item in run.follow():
            if await request.is_disconnected():
                return
            if item is chat_runs.IDLE:
                yield {'event': 'ping', 'data': ''}
                continue
            kind = item.get('type')
            if kind == 'generate' and isinstance(item.get('content'), str):
                if item['content'] and 'Streaming error:' not in item['content']:
                    yield event('chunk', content=item['content'])
            elif kind in ('approval_request', 'question_request'):
                yield event('waiting', on='approval' if kind == 'approval_request' else 'question')
            elif kind in ('approval_resolved', 'question_resolved', 'question_answered'):
                yield event('waiting', on='')
            elif kind == 'turn_stopped':
                yield event('stopped')
            elif kind == 'error':
                yield event('error', detail='The agent could not finish this turn.')
            elif kind in chat_runs.TERMINAL_TYPES:
                yield event('done')

    return EventSourceResponse(events())


def _keep_shot(ctx: AuthContext, page: dict[str, Any] | None) -> str:
    """Keep the picture that came with a page; its id goes on the page's card."""
    from cognitrix.browser import shots
    return shots.save(_user_id(ctx), page.pop('shot', '')) if page else ''


@browser_api.get('/shots/{shot_id}')
async def shot(shot_id: str, ctx: AuthContext = Depends(jwt_only)):
    from fastapi.responses import FileResponse

    from cognitrix.browser import shots
    found = shots.find(_user_id(ctx), shot_id)
    if found is None:
        raise HTTPException(status_code=404, detail='Picture not found')
    path, media = found
    # Never kept by the browser: another person signing in on a shared profile must not be handed it.
    return FileResponse(path, media_type=media, headers={
        'Cache-Control': 'private, no-store', 'Vary': 'Authorization', 'X-Content-Type-Options': 'nosniff'})


class SendBody(BaseModel):
    kind: Literal['agent', 'chat', 'project', 'task', 'knowledge']
    page: Page
    note: str = Field(default='', max_length=20_000)
    agent_id: str | None = Field(default=None, max_length=80)
    session_id: str | None = Field(default=None, max_length=80)
    project_id: str | None = Field(default=None, max_length=80)
    collection_id: str | None = Field(default=None, max_length=80)


@browser_api.post('/send')
async def send(body: SendBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """Hand the page to an agent (new chat), an open chat, a project (new chat
    in it), a new task, or a knowledge collection (which reads the address itself)."""
    device = await _linked(ctx)
    page = body.page.model_dump()
    from cognitrix import audit

    def note_it(where: str) -> None:
        audit.record('settings', f'{device.name} sent a page to {where}', user_id=_user_id(ctx),
                     actor=f'browser:{device.name}', outcome='ok')

    if body.kind == 'knowledge':
        from cognitrix import knowledge
        from cognitrix.api.routes.knowledge import _collection
        url = browser.clean_url(page.get('url'))
        if not url:
            raise HTTPException(status_code=400, detail='Only web pages (http or https) can be added to knowledge.')
        row = await _collection(str(body.collection_id or ''), ctx)
        try:
            document = await knowledge.add_url(row, url)
        except knowledge.KnowledgeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        note_it(f'the knowledge collection {row.name}')
        return {'kind': 'knowledge', 'collection_id': str(row.id), 'document_id': str(document.id)}

    if not body.agent_id:
        raise HTTPException(status_code=400, detail='agent_id is required')
    # The picture is kept only once the destination is known to be good.
    if body.kind == 'task':
        from cognitrix.api.routes.agents import _visible_agent_or_404
        from cognitrix.api.routes.tasks import _check_task_references, start_task_run
        from cognitrix.tasks.base import Task
        agent = await _visible_agent_or_404(body.agent_id, ctx)
        title = (body.note.strip().splitlines() or [''])[0][:200] or f"Read: {page.get('title') or page.get('url') or 'a page'}"[:200]
        task = Task(title=title, description=browser.page_message(body.note, page),
                    assigned_agents=[str(agent.id)], owner_id=_user_id(ctx))
        await _check_task_references(ctx, task)
        task.description = browser.page_message(body.note, page, _keep_shot(ctx, page))
        await task.save()
        run = await start_task_run(str(task.id), None, ctx)
        note_it(f'a new task for {agent.name}')
        return {'kind': 'task', 'task_id': str(task.id), 'run_id': run.get('run_id')}

    if body.kind == 'chat' and not body.session_id:
        raise HTTPException(status_code=400, detail='session_id is required')
    if body.kind == 'project' and not body.project_id:
        raise HTTPException(status_code=400, detail='project_id is required')
    agent, session, tool_context = await _chat_for(
        ctx, body.agent_id,
        body.session_id if body.kind == 'chat' else None,
        body.project_id if body.kind == 'project' else None)
    _start_turn(ctx, session, agent, browser.page_message(body.note, page, _keep_shot(ctx, page)), tool_context)
    note_it(f'a chat with {agent.name}')
    return {'kind': body.kind, 'session_id': str(session.id), 'agent_id': str(agent.id)}


class TeachBody(BaseModel):
    steps: list[dict[str, Any]] = Field(default_factory=list, max_length=400)
    title: str = Field(default='', max_length=200)
    note: str = Field(default='', max_length=2000)
    agent_id: str | None = Field(default=None, max_length=80)


@browser_api.post('/teach/draft')
async def teach_draft(body: TeachBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """Write a skill from a task the person showed in a tab. Nothing is saved:
    they read it in the side panel, then save it with POST /skills/mine."""
    import secrets

    from cognitrix.agents import access as agent_access
    from cognitrix.api.routes.computer_sandbox import _teaching_agent
    from cognitrix.browser import teach
    from cognitrix.skills import personal
    from cognitrix.skills.drafts import DraftError, slug
    from cognitrix.skills.teach import NothingRecorded, draft_from_steps

    await _linked(ctx, page=False)
    agent = await _teaching_agent(ctx, body.agent_id, None)
    try:
        # The model is told it was a browser, and which tools work in one: the desktop
        # instructions would have it write about saved sign-ins and a desktop of its own.
        name, description, text = await draft_from_steps(
            getattr(agent, 'llm', None), teach.clean_steps(body.steps), body.title, body.note.strip(),
            fallback=teach.fallback_skill, system=teach.SYSTEM_PROMPT)
    except NothingRecorded:
        raise HTTPException(status_code=422, detail='Nothing was recorded. Press the record button, then do the '
                                                    'task in the tab.') from None
    except DraftError as exc:
        # What is actually wrong (a name that cannot be used, say), not "nothing was recorded".
        raise HTTPException(status_code=422, detail=f"The skill could not be written: {exc}") from None
    me = agent_access.owner_key(ctx.user)
    if await personal.name_taken(me, name):
        name = slug(f'{name}-{secrets.token_hex(2)}')
    return {'name': name, 'description': description, 'body': text, 'agent': str(getattr(agent, 'name', '') or '')}


class SiteBody(BaseModel):
    host: str = Field(min_length=1, max_length=300)


@browser_api.post('/devices/{device_id}/sites/remove')
async def remove_site(device_id: str, body: SiteBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """Stop always allowing agents on a site in one of the person's linked
    browsers (Settings, Computers). The browser keeps the list, so it has to
    be online to be told."""
    from cognitrix.browser import act
    from cognitrix.computer.paired import is_browser
    from cognitrix.computer.paired.store import device_of, view

    device = await device_of(_user_id(ctx), device_id)
    if device is None or not is_browser(device):
        raise HTTPException(status_code=404, detail='No such browser')
    host = act.clean_host(body.host)
    if not host or not await act.forget_site(device.id, host):
        raise HTTPException(status_code=409, detail={
            'code': 'offline', 'message': f'{device.name} is not online. Open that browser, or remove the site in '
                                          "the extension's settings there."})
    # The browser reports its new list in a moment; show it without the site meanwhile.
    out = view(device)
    out['sites'] = [site for site in out.get('sites') or [] if site != host]
    return {'device': out}
