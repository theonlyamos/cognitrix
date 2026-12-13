"""Agent tools that manage projects (cognitrix/tools/projects.py)."""
import asyncio
from types import SimpleNamespace

import pytest

from cognitrix.tools.utils import ToolExecutionContext, set_execution_context


@pytest.fixture
async def db(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'project_tools.db'))
    await _ensure_schema()
    yield
    set_execution_context(ToolExecutionContext())


BOSS = SimpleNamespace(id='a-boss', name='Boss', description='Leads', is_sub_agent=False)
CODER = SimpleNamespace(id='a-coder', name='Coder', description='Writes code', is_sub_agent=False)
AGENTS = {a.id: a for a in (BOSS, CODER)}


@pytest.fixture
def world(monkeypatch, tmp_path):
    import cognitrix.agents.access as access
    from cognitrix.sessions.base import Session

    async def find(user_key, *, agent_id=None, name=None):
        if agent_id in AGENTS:
            return AGENTS[agent_id]
        return next((a for a in AGENTS.values() if a.name == name), None)

    async def visible(user_key):
        return list(AGENTS.values())

    turns = []

    async def fake_call(self, text, agent, *args, **kwargs):
        turns.append((str(self.id), agent.name, text))
        self.chat = [*self.chat, {'role': 'user', 'content': text}, {'role': 'assistant', 'content': 'ok'}]
        await kwargs['output']({'type': 'generate', 'content': 'ok'})
        await Session.update_one({'id': str(self.id)}, {'chat': self.chat})

    monkeypatch.setattr(access, 'find_visible_agent', find)
    monkeypatch.setattr(access, 'visible_agents', visible)
    monkeypatch.setattr(Session, '__call__', fake_call)
    monkeypatch.setattr('cognitrix.sessions.agent_chats.REPORT_POLL_SECONDS', 0.01)
    monkeypatch.setenv('COGNITRIX_ALLOWED_FOLDERS', str(tmp_path))
    (tmp_path / 'repo').mkdir()
    (tmp_path / 'docs').mkdir()
    return turns


async def _me(user='u1'):
    from cognitrix.session_ownership import claim_new
    from cognitrix.sessions.base import Session

    session = Session(agent_id=BOSS.id, user_id=user)
    await session.save()
    await claim_new(str(session.id), user, BOSS.id)
    set_execution_context(ToolExecutionContext(user_id=user, session_id=str(session.id), agent_id=BOSS.id))
    return session


async def _call(tool, **params):
    if tool.name in ('Start Project Chat', 'Create Project', 'Update Project'):
        params.setdefault('parent', BOSS)
    return (await tool.run(**params)).outcome


async def _settle():
    from cognitrix.sessions import agent_chats

    for _ in range(300):
        if not agent_chats._TASKS:
            return
        await asyncio.sleep(0.01)


async def test_create_update_list_get_move_delete(db, world, tmp_path):
    from cognitrix.projects.store import project_of
    from cognitrix.tools.projects import (
        create_project,
        delete_project,
        get_project,
        list_projects,
        move_to_project,
        update_project,
    )

    me = await _me()
    out = await _call(create_project, name='Website', agents=['Boss'], folders=[str(tmp_path / 'repo')],
                      instructions='Use tabs.')
    assert out.status == 'success', out.text
    pid = out.entities[0].id
    row = await project_of('u1', pid)
    assert row.agents == [BOSS.id] and row.computer == 'sandbox'
    assert row.folders[0]['access'] == 'write' and row.folders[0]['primary']

    out = await _call(update_project, project='website', add_agents=['Coder'], default_agent='Coder',
                      add_folders=[str(tmp_path / 'docs')], folder_access='read', pinned=True,
                      remember='Deploys go out on Fridays.')
    assert out.status == 'success', out.text
    row = await project_of('u1', pid)
    assert row.agents == [CODER.id, BOSS.id] and row.pinned
    # folder_access is ignored: there is no read only setting any more.
    assert [f['access'] for f in row.folders] == ['write', 'write']
    assert 'Saved a project memory' in out.text

    await _call(update_project, project=pid, remove_agents=['Boss'], remove_folders=[str(tmp_path / 'docs')])
    row = await project_of('u1', pid)
    assert row.agents == [CODER.id] and len(row.folders) == 1

    out = await _call(move_to_project, project='Website', chat_id='this')
    assert out.status == 'success', out.text
    out = await _call(get_project, project='Website')
    assert 'Deploys go out on Fridays.' in out.text and 'Use tabs.' in out.text and 'Coder' in out.text

    await _call(update_project, project='Website', archived=True)
    assert 'no projects' in (await _call(list_projects)).text
    assert 'Website' in (await _call(list_projects, include_archived=True)).text

    out = await _call(delete_project, project='Website')
    assert out.status == 'success', out.text
    assert await project_of('u1', pid) is None
    from cognitrix.sessions.base import Session
    assert (await Session.get(str(me.id))).project_id is None  # the chat stays, out of the project


async def test_only_the_persons_own_projects(db, world):
    from cognitrix.projects import store
    from cognitrix.tools.projects import get_project, update_project

    other = await store.create('u2', {'name': 'Secret'})
    await _me('u1')
    out = await _call(get_project, project=str(other.id))
    assert out.status == 'error'
    out = await _call(update_project, project='Secret', name='Mine now')
    assert out.status == 'error'
    assert (await store.project_of('u2', other.id)).name == 'Secret'


async def test_refused_for_api_keys_and_without_a_person(db, world):
    from cognitrix.tools.projects import create_project, list_projects

    set_execution_context(ToolExecutionContext(user_id='u1', api_key_id='k1'))
    out = await _call(create_project, name='X')
    assert out.status == 'error' and 'API key' in out.text
    set_execution_context(ToolExecutionContext())
    assert (await _call(list_projects)).status == 'error'


async def test_start_chat_with_one_agent(db, world, tmp_path):
    from cognitrix.projects import store
    from cognitrix.sessions.base import Session
    from cognitrix.tools.projects import start_project_chat

    project = await store.create('u1', {'name': 'Site', 'agents': [CODER.id, BOSS.id],
                                        'folders': [str(tmp_path / 'repo')], 'computer': 'sandbox'})
    await _me()
    out = await _call(start_project_chat, project='Site', message='fix the header')
    assert out.status == 'success', out.text
    await _settle()
    chat = await Session.get(out.entities[0].id)
    assert chat.agent_id == CODER.id  # the project's default agent
    assert chat.project_id == str(project.id) and chat.run_in_sandbox
    assert chat.folders[0]['path'] == str((tmp_path / 'repo').resolve())
    assert chat.project_team is None and not chat.started_by.get('project_team')  # no team: one agent
    assert world[0][1] == 'Coder' and 'fix the header' in world[0][2]


async def test_start_chat_with_several_agents_adds_them_and_leads(db, world):
    from cognitrix.projects import store
    from cognitrix.sessions.base import Session
    from cognitrix.tools.projects import start_project_chat

    project = await store.create('u1', {'name': 'Site', 'agents': [BOSS.id]})
    await _me()
    out = await _call(start_project_chat, project='Site', message='build the login page', agents=['Boss', 'Coder'])
    assert out.status == 'success', out.text
    assert 'Added to the project: Coder' in out.text
    await _settle()
    chat = await Session.get(out.entities[0].id)
    assert chat.agent_id == BOSS.id and chat.project_team is True
    assert chat.started_by.get('project_team') is True  # the lead gets the team note (sessions/base.py)
    assert (await store.project_of('u1', project.id)).agents == [BOSS.id, CODER.id]
    assert 'start straight away' in world[0][2]

    out = await _call(start_project_chat, project='Site', message='plan the docs', agents=['Boss', 'Coder'],
                      review_plan=True)
    await _settle()
    assert any('plan the docs' in t[2] and 'plan=true' in t[2] for t in world)


async def test_risk_folders_and_paired_computer_ask(db, world, tmp_path):
    from cognitrix.safety.destructive_ops import DestructiveOpDetector
    from cognitrix.tools.base import ToolManager

    await _me()
    detect = DestructiveOpDetector()
    assert detect.analyze('Update Project', {'project': 'x', 'name': 'y', 'archived': True}).risk_level.value == 'low'
    assert detect.analyze('Create Project', {'name': 'x'}).risk_level.value == 'low'
    asks = detect.analyze('Update Project', {'project': 'x', 'add_folders': [str(tmp_path)]})
    assert asks.risk_level.value == 'medium' and 'folder_access' in asks.categories
    assert detect.analyze('Create Project', {'name': 'x', 'computer': 'Home PC'}).risk_level.value == 'medium'
    assert detect.analyze('Start Project Chat', {'project': 'x', 'message': 'hi'}).risk_level.value == 'low'
    assert ToolManager.get_by_name('delete_project').approval_mode == 'always'
    # Bypass ("auto-approve") never answers a project call that asks, as for Request Folder.
    from cognitrix.safety.approval_gate import _NEVER_AUTO_APPROVED, _normal_name
    assert {_normal_name('Create Project'), _normal_name('Update Project')} <= _NEVER_AUTO_APPROVED


async def test_main_assistant_gets_the_tools_once(monkeypatch, tmp_path):
    import cognitrix.assistant.setup as setup
    from cognitrix.agents import templates
    from cognitrix.models.agent import Agent
    from cognitrix.tools.base import ToolManager

    base = [ToolManager.get_by_name('read')]
    main = SimpleNamespace(id='m1', owner_id='u1', tools=list(base))
    other = SimpleNamespace(id='o1', owner_id='u1', tools=list(base))
    stored = {'m1': main, 'o1': other}
    saves = []

    async def all_agents():
        return [main, other]

    async def get(agent_id):
        agent = stored.get(agent_id)
        if agent is not None and not hasattr(agent, 'save'):
            async def save(a=agent):
                saves.append(a.id)
            agent.save = save
        return agent

    async def pick(owner):
        return main

    monkeypatch.setattr(Agent, 'all', staticmethod(all_agents))
    monkeypatch.setattr(Agent, 'get', staticmethod(get))
    monkeypatch.setattr(setup, 'marked_main_assistant', pick)
    monkeypatch.setattr(templates, '_grants_path', lambda: tmp_path / 'grants.json')

    assert await templates.grant_default_tools() == 1
    names = {t.name for t in main.tools}
    assert {'List Projects', 'Create Project', 'Start Project Chat', 'Delete Project'} <= names
    assert len(other.tools) == 1  # only the main assistant
    # Taken off later: not given back.
    main.tools = list(base)
    assert await templates.grant_default_tools() == 0
    assert len(main.tools) == 1


async def test_empty_strings_keep_things_and_delete_needs_the_full_name(db, world):
    from cognitrix.projects import store
    from cognitrix.tools.projects import delete_project, update_project

    project = await store.create('u1', {'name': 'Website redesign', 'computer': 'sandbox', 'agents': ['gone-agent']})
    await _me()
    # A model that fills every optional text argument with "" changes nothing by it.
    out = await _call(update_project, project='website', name='', computer='', pinned=True)
    assert out.status == 'success', out.text
    row = await store.project_of('u1', project.id)
    assert row.name == 'Website redesign' and row.computer == 'sandbox' and row.pinned
    await _call(update_project, project='website', computer='own')
    assert (await store.project_of('u1', project.id)).computer == ''
    # An agent that no longer exists can still be taken out, by its id.
    out = await _call(update_project, project='website', remove_agents=['gone-agent'])
    assert out.status == 'success' and (await store.project_of('u1', project.id)).agents == []
    # Part of a name finds a project to look at or change, never to delete.
    out = await _call(delete_project, project='website')
    assert out.status == 'error' and await store.project_of('u1', project.id) is not None
    assert (await _call(delete_project, project='website REDESIGN')).status == 'success'


async def test_folders_need_an_agent_that_may_ask_and_look_only_turns_change_nothing(db, world, tmp_path):
    from cognitrix.projects import store
    from cognitrix.tools.projects import create_project, list_projects, update_project

    project = await store.create('u1', {'name': 'Site', 'folders': [str(tmp_path / 'repo')]})
    me = await _me()
    locked = SimpleNamespace(id='a-locked', name='Locked', can_request_folders=False)
    out = await _call(update_project, project='Site', add_folders=[str(tmp_path / 'docs')], parent=locked)
    assert out.status == 'error' and out.error.code == 'folders_not_allowed'
    out = await _call(create_project, name='Other', folders=[str(tmp_path / 'docs')], parent=locked)
    assert out.status == 'error'
    assert (await _call(update_project, project='Site', description='ok', parent=locked)).status == 'success'
    out = await _call(update_project, project='Site', primary_folder=str(tmp_path / 'docs'))
    assert out.status == 'error' and out.error.code == 'folder_not_in_project'
    assert len((await store.project_of('u1', project.id)).folders) == 1

    set_execution_context(ToolExecutionContext(user_id='u1', session_id=str(me.id), agent_id=BOSS.id, read_only=True))
    assert (await _call(update_project, project='Site', name='Changed')).status == 'error'
    assert (await _call(list_projects)).status == 'success'


async def test_create_says_where_its_instructions_came_from(db, world, tmp_path):
    from cognitrix.tools.projects import create_project

    (tmp_path / 'repo' / 'AGENTS.md').write_text('Use 2-space indents.', encoding='utf-8')
    await _me()
    out = await _call(create_project, name='Site', folders=[str(tmp_path / 'repo')])
    assert 'Instructions: Use 2-space indents.' in out.text and 'read from the folder' in out.text


async def test_teams_by_part_of_their_name(db, world, monkeypatch):
    from cognitrix.projects import store
    from cognitrix.teams.base import Team
    from cognitrix.tools.projects import update_project

    monkeypatch.setattr('cognitrix.agents.access.can_view', lambda row, user: True)
    await Team(name='Docs team', description='', assigned_agents=[CODER.id, BOSS.id], leader_id=BOSS.id).save()
    project = await store.create('u1', {'name': 'Site'})
    await _me()
    out = await _call(update_project, project='Site', add_teams=['docs'])
    assert out.status == 'success', out.text
    assert (await store.project_of('u1', project.id)).agents == [BOSS.id, CODER.id]  # leader first
    out = await _call(update_project, project='Site', add_teams=['Marketing'])
    assert out.status == 'error' and 'Docs team' in out.text  # names the teams there are
