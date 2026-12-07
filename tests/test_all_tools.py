"""Every tool, kept current, for the main assistant (cognitrix/agents/all_tools.py)."""
import pytest


@pytest.fixture
async def db(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'all_tools.db'))
    await _ensure_schema()
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    yield


def _llm():
    from cognitrix.providers.base import LLM

    return LLM(provider='openai', base_url='http://x', api_key='k', model='m')


def _names(agent):
    return {t.name for t in agent.tools}


def test_every_tool_is_everything_registered_but_publish_brief():
    from cognitrix.agents.all_tools import every_tool
    from cognitrix.tools.base import ToolManager

    names = [t.name for t in every_tool()]
    registered = {t.name for t in ToolManager.list_all_tools()}
    assert set(names) == registered - {'Publish Brief'}
    # Sorted, so the tool list only changes when a tool comes or goes.
    assert names == sorted(names, key=lambda n: n.lower().replace('_', ' '))


def test_an_all_tools_agent_gets_new_tools_without_a_migration(monkeypatch):
    from cognitrix.agents import Agent
    from cognitrix.tools.base import ToolManager

    registered = ToolManager.list_all_tools()
    stored = registered[:3]
    agent = Agent(name='Main', llm=_llm(), system_prompt='sys', tools=stored, all_tools=True)
    assert _names(agent) == {t.name for t in registered} - {'Publish Brief'}

    picked = Agent(name='Picked', llm=_llm(), system_prompt='sys', tools=stored)
    assert _names(picked) == {t.name for t in stored}


def test_connected_app_tools_are_kept_and_gone_tools_drop():
    from cognitrix.agents.all_tools import resolve_tools
    from cognitrix.models.agent import MCPTool
    from cognitrix.models.tool import Tool

    app_tool = MCPTool(name='Linear create issue', description='x', category='mcp_dynamic')
    gone = Tool(name='Tool removed long ago', description='x', category='system')
    names = {t.name for t in resolve_tools([app_tool, gone])}
    assert 'Linear create issue' in names
    assert 'Tool removed long ago' not in names


async def test_all_tools_agent_uses_every_server_its_owner_may_use(monkeypatch):
    from types import SimpleNamespace

    from cognitrix.mcp import registry
    from cognitrix.mcp.server_manager import MCPServerConfig, MCPTransportType

    mine = MCPServerConfig(name='Linear', transport=list(MCPTransportType)[0], id='s1', owner_id='u1')

    async def visible(owner):
        assert owner == 'u1'
        return [mine]

    monkeypatch.setattr(registry, 'visible_servers', visible)
    picked = SimpleNamespace(mcp_servers=[], owner_id='u1', all_tools=False)
    every = SimpleNamespace(mcp_servers=[], owner_id='u1', all_tools=True)
    assert await registry.agent_servers(picked) == []
    assert [c.name for c in await registry.agent_servers(every)] == ['Linear']


async def test_main_assistant_is_switched_on_once_and_a_later_choice_is_kept(db):
    from cognitrix.agents import Agent
    from cognitrix.agents.all_tools import upgrade_main_assistants

    agent = Agent(name='Assistant', llm=_llm(), system_prompt='sys', tools=[], owner_id='u1')
    await agent.save()
    other = Agent(name='Researcher', llm=_llm(), system_prompt='sys', tools=[], owner_id='u1')
    await other.save()

    assert await upgrade_main_assistants() == 1
    main = await Agent.get(agent.id)
    assert main.all_tools is True and len(main.tools) > 50
    # Not on the desktop app: no home folder, code where it ran before.
    assert main.folders is None and not main.code_on_my_computer
    assert (await Agent.get(other.id)).all_tools is None

    main.all_tools = False
    await main.save()
    assert await upgrade_main_assistants() == 0
    assert (await Agent.get(agent.id)).all_tools is False


async def test_desktop_main_assistant_gets_home_read_and_write(db, monkeypatch, tmp_path):
    from pathlib import Path

    from cognitrix.agents import Agent
    from cognitrix.agents.all_tools import upgrade_main_assistants

    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: home))

    agent = Agent(name='Assistant', llm=_llm(), system_prompt='sys', tools=[], owner_id='u1')
    await agent.save()
    picked = Agent(name='Other main', llm=_llm(), system_prompt='sys', tools=[], owner_id='u2', folders=[])
    await picked.save()

    assert await upgrade_main_assistants() == 2
    main = await Agent.get(agent.id)
    assert main.folders == [{'path': str(home.resolve()), 'access': 'write', 'name': 'Home', 'primary': True}]
    assert main.code_on_my_computer is True
    # A folder list the person picked (here: scratch) is kept.
    assert (await Agent.get(picked.id)).folders == []


def test_blocked_places_in_home_stay_blocked(monkeypatch, tmp_path):
    from pathlib import Path

    from cognitrix.common import folders

    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    (tmp_path / '.ssh').mkdir()
    assert not folders.is_blocked(tmp_path)
    assert folders.is_blocked(tmp_path / '.ssh')


def test_main_assistant_gets_the_project_tools():
    from cognitrix.agents.all_tools import every_tool
    from cognitrix.tools.projects import TOOL_NAMES

    names = {t.name.lower().replace(' ', '_') for t in every_tool()}
    assert set(TOOL_NAMES) <= names
