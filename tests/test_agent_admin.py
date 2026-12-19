"""Create / Update / Delete Agent (tools/agent_admin.py): the main assistant builds its team."""
import pytest

from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context


@pytest.fixture
async def db(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'agent_admin.db'))
    await _ensure_schema()
    token = set_execution_context(ToolExecutionContext(user_id='u1'))
    yield
    reset_execution_context(token)


def _llm():
    from cognitrix.providers.base import LLM

    return LLM(provider='openai', base_url='http://x', api_key='k', model='m')


async def _creator(**kw):
    from cognitrix.agents import Agent
    from cognitrix.tools.base import ToolManager

    tools = [ToolManager.get_by_name(n) for n in ('Read', 'Search', 'Write', 'Bash', 'Create Agent')]
    kw = {'name': 'Main', 'llm': _llm(), **kw}
    agent = Agent(system_prompt='sys', tools=[t for t in tools if t], owner_id='u1', **kw)
    await agent.save()
    return agent


def _text(result):
    return getattr(result, 'content', None) or getattr(result, 'text', None) or str(result)


async def test_create_agent_makes_a_visible_agent_with_only_creator_tools(db):
    from cognitrix.agents import Agent
    from cognitrix.tools.agent_admin import create_agent

    main = await _creator(permission_level='ask')
    text = _text(await create_agent.run(name='Invoice Checker', description='Checks invoices against orders',
                                        tools=['read', 'computer'], permission_level='allow', parent=main))
    assert 'Created agent "Invoice Checker"' in text
    made = next(a for a in await Agent.all() if a.name == 'Invoice Checker')
    held = {t.name for t in main.tools}
    assert made.tools and {t.name for t in made.tools} <= held
    assert 'Bash' not in {t.name for t in made.tools}
    assert made.permission_level == 'ask'  # never looser than its creator
    assert made.owner_id == 'u1' and not made.is_sub_agent and made.parent_id == main.id
    assert made.llm.model == 'm'


async def test_create_agent_refuses_duplicates_and_missing_description(db):
    from cognitrix.tools.agent_admin import create_agent

    main = await _creator()
    assert 'one-line description' in _text(await create_agent.run(name='X', description=' ', parent=main))
    await create_agent.run(name='Helper', description='Helps', parent=main)
    assert 'already an agent' in _text(await create_agent.run(name='helper', description='Helps', parent=main))


async def test_create_agent_respects_the_agent_page_switch(db):
    from cognitrix.tools.agent_admin import create_agent

    main = await _creator(can_create_sub_agents=False)
    assert "isn't allowed" in _text(await create_agent.run(name='Y', description='d', parent=main))


async def test_update_agent_changes_own_agents_but_not_itself(db):
    from cognitrix.agents import Agent
    from cognitrix.tools.agent_admin import create_agent, update_agent

    main = await _creator()
    await create_agent.run(name='Writer', description='Writes', parent=main)
    text = _text(await update_agent.run(agent='Writer', description='Writes reports', instructions='Be brief.',
                                        parent=main))
    assert 'description' in text and 'instructions' in text
    writer = next(a for a in await Agent.all() if a.name == 'Writer')
    assert writer.description == 'Writes reports' and writer.system_prompt == 'Be brief.'
    assert "can't change itself" in _text(await update_agent.run(agent='Main', name='Boss', parent=main))


def test_delete_agent_always_asks_first():
    from cognitrix.tools.base import ToolManager

    tool = ToolManager.get_by_name('delete_agent')
    assert tool is not None and getattr(tool, 'approval_mode', None) == 'always'


async def test_create_task_can_make_and_assign_a_new_agent(db):
    from cognitrix.agents import Agent
    from cognitrix.tasks.base import Task
    from cognitrix.tools.management import create_task

    main = await _creator()
    result = await create_task.run(title='Check invoices', description='Check this month\'s invoices',
                                   new_agent={'name': 'Invoice Checker', 'description': 'Checks invoices',
                                              'tools': ['read']}, parent=main)
    assert 'Created agent "Invoice Checker"' in _text(result)
    made = next(a for a in await Agent.all() if a.name == 'Invoice Checker')
    task = next(t for t in await Task.all() if t.title == 'Check invoices')
    assert task.assigned_agents == [str(made.id)]
    clash = await create_task.run(title='T2', description='d', agent_refs=['Main'],
                                  new_agent={'name': 'Other', 'description': 'd'}, parent=main)
    assert 'not both' in _text(clash)


async def test_agents_are_not_made_from_turns_someone_else_started(db):
    from cognitrix.safety.approval_gate import web_turn_ctx
    from cognitrix.tools.agent_admin import create_agent

    main = await _creator()
    token = web_turn_ctx.set({'origin': 'channel:telegram'})
    try:
        assert 'chat app' in _text(await create_agent.run(name='Z', description='d', parent=main))
    finally:
        web_turn_ctx.reset(token)


async def test_no_creator_means_no_tools(db):
    from cognitrix.agents import Agent
    from cognitrix.tools.agent_admin import create_agent

    await create_agent.run(name='Orphan', description='d', model='openai/m', tools=['all'])
    made = [a for a in await Agent.all() if a.name == 'Orphan']
    assert not made or not made[0].tools


async def test_creator_limits_carry_to_agents_it_makes_and_changes(db):
    from cognitrix.agents import Agent
    from cognitrix.tools.agent_admin import create_agent, update_agent

    main = await _creator(permission_level='ask', tool_permissions={'Write': 'deny', 'Bash': 'ask'})
    await create_agent.run(name='Maker', description='Makes things', tools=['read', 'edit', 'code'], parent=main)
    made = next(a for a in await Agent.all() if a.name == 'Maker')
    names = {t.name for t in made.tools}
    assert 'Write' not in names  # set to never for the creator: not its to give
    assert 'Bash' in names and made.tool_permissions.get('Bash') == 'ask'

    loose = Agent(name='Loose', llm=_llm(), system_prompt='sys', tools=[], owner_id='u1', permission_level='allow')
    await loose.save()
    await update_agent.run(agent='Loose', add_tools=['Bash', 'Write'], parent=main)
    loose = await Agent.get(loose.id)
    assert {t.name for t in loose.tools} == {'Bash'}
    assert loose.tool_permissions.get('Bash') == 'ask' and loose.permission_level == 'ask'


async def test_named_apps_come_with_their_connections(db, monkeypatch):
    from types import SimpleNamespace

    from cognitrix.mcp import registry
    from cognitrix.tools.agent_admin import _app_servers

    async def servers(_agent, **_kw):
        return [SimpleNamespace(id='s1', name='Outlook'), SimpleNamespace(id='s2', name='Linear')]

    monkeypatch.setattr(registry, 'agent_servers', servers)
    main = await _creator()
    assert await _app_servers(main, ['read', 'app:outlook']) == ['s1']
    assert await _app_servers(main, ['all']) == ['s1', 's2']
    assert await _app_servers(main, ['read']) == []
    assert await _app_servers(None, ['app:outlook']) == []


def test_parse_model_reads_coding_agent_cli_ids():
    from types import SimpleNamespace

    from cognitrix.swarms.service import parse_model

    llm = SimpleNamespace(provider='openai', model='m')
    assert parse_model('claude-code/claude-sonnet-5-5', llm, []) == {'provider': 'claude-code',
                                                                     'model': 'claude-sonnet-5-5'}
    assert parse_model('codex/gpt-5.5', llm, []) == {'provider': 'codex', 'model': 'gpt-5.5'}
    assert parse_model('antigravity-cli/gemini-4-neon-high', llm, []) == {'provider': 'antigravity-cli',
                                                                          'model': 'gemini-4-neon-high'}
    assert parse_model('antigravity/gemini-4-neon-high', llm, [])['provider'] == 'antigravity-cli'
    # OpenCode's own ids hold a slash: only the first one splits.
    assert parse_model('opencode/openai/gpt-6.2-sol', llm, []) == {'provider': 'opencode',
                                                                   'model': 'openai/gpt-6.2-sol'}
    # A bare name stays on the agent's provider, as before.
    assert parse_model('gpt-5.5', llm, []) == {'provider': 'openai', 'model': 'gpt-5.5'}


@pytest.fixture
def cli_installed(monkeypatch):
    from cognitrix.providers import harness

    found = {'codex', 'claude-code', 'antigravity-cli'}
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    monkeypatch.setattr(harness, 'find_program', lambda key: f'/usr/bin/{key}' if key in found else None)
    return found


async def test_update_agent_moves_an_agent_onto_a_coding_agent_cli(db, cli_installed):
    from cognitrix.agents import Agent
    from cognitrix.tools.agent_admin import create_agent, update_agent

    main = await _creator()
    await create_agent.run(name='Coder', description='Codes', parent=main)
    text = _text(await update_agent.run(agent='Coder', model='codex/gpt-5.5', parent=main))
    assert 'model codex/gpt-5.5' in text
    coder = next(a for a in await Agent.all() if a.name == 'Coder')
    assert coder.llm.provider == 'codex' and coder.llm.model == 'gpt-5.5'

    await update_agent.run(agent='Coder', model='antigravity-cli/gemini-4-neon-high', parent=main)
    coder = await Agent.get(coder.id)
    assert (coder.llm.provider, coder.llm.model) == ('antigravity-cli', 'gemini-4-neon-high')


async def test_coding_agent_cli_must_be_installed(db, cli_installed):
    from cognitrix.agents import Agent
    from cognitrix.tools.agent_admin import create_agent, update_agent

    main = await _creator()
    await create_agent.run(name='Helper', description='Helps', parent=main)
    text = _text(await update_agent.run(agent='Helper', model='copilot-cli/gpt-6.2-sol', parent=main))
    assert 'GitHub Copilot CLI is not installed' in text
    helper = next(a for a in await Agent.all() if a.name == 'Helper')
    assert helper.llm.provider == 'openai' and helper.llm.model == 'm'

    assert 'not installed' in _text(await create_agent.run(name='Pilot', description='d',
                                                           model='copilot/gpt-6.2-sol', parent=main))
    assert not [a for a in await Agent.all() if a.name == 'Pilot']
    made = _text(await create_agent.run(name='Claude', description='d', model='claude-code/claude-sonnet-5-5',
                                        parent=main))
    assert 'on claude-code/claude-sonnet-5-5' in made


def _cli_llm(provider, model, mode):
    from cognitrix.providers.base import LLM

    return LLM(provider=provider, model=model, harness_mode=mode)


async def test_create_agent_on_a_cli_gets_no_more_than_its_creator(db, cli_installed):
    from cognitrix.agents import Agent
    from cognitrix.tools.agent_admin import create_agent

    def made(name):
        return next(a for a in Agent_all if a.name == name)

    # A creator that may edit, on auto: edit, as before.
    main = await _creator()
    await create_agent.run(name='Editor', description='d', model='codex/gpt-5.5', parent=main)
    # A creator on ask, or with no edit or code tools: read only.
    asker = await _creator(name='Asker', permission_level='ask')
    await create_agent.run(name='Peeker', description='d', model='codex/gpt-5.5', parent=asker)
    from cognitrix.tools.base import ToolManager
    reader = Agent(name='Reader', llm=_llm(), system_prompt='s', owner_id='u1',
                   tools=[ToolManager.get_by_name('Read'), ToolManager.get_by_name('Create Agent')])
    await reader.save()
    await create_agent.run(name='Looker', description='d', model='claude-code/claude-sonnet-5-5', parent=reader)
    # A creator on a CLI in read_only mode: never looser than that.
    cli_main = await _creator(name='CliMain', llm=_cli_llm('claude-code', 'claude-sonnet-5-5', 'read_only'))
    await create_agent.run(name='Quiet', description='d', model='codex/gpt-5.5', parent=cli_main)
    # On the creator's own CLI, a creator that may not edit hands on no more than read only.
    asking_cli = await _creator(name='AskingCli', permission_level='ask',
                                llm=_cli_llm('codex', 'gpt-5.5', 'full'))
    await create_agent.run(name='Twin', description='d', model='codex/gpt-5.5', parent=asking_cli)
    Agent_all = await Agent.all()
    assert made('Twin').llm.harness_mode == 'read_only'
    assert made('Editor').llm.harness_mode == 'edit'
    assert made('Peeker').llm.harness_mode == 'read_only'
    assert made('Looker').llm.harness_mode == 'read_only'
    assert made('Quiet').llm.harness_mode == 'read_only'


async def test_update_agent_keeps_the_mode_between_clis_capped_by_the_creator(db, cli_installed):
    from cognitrix.agents import Agent
    from cognitrix.tools.agent_admin import update_agent

    main = await _creator()
    careful = Agent(name='Careful', llm=_cli_llm('claude-code', 'claude-sonnet-5-5', 'read_only'),
                    system_prompt='s', tools=[], owner_id='u1')
    await careful.save()
    await update_agent.run(agent='Careful', model='codex/gpt-5.5', parent=main)
    careful = await Agent.get(careful.id)
    assert (careful.llm.provider, careful.llm.harness_mode) == ('codex', 'read_only')

    wild = Agent(name='Wild', llm=_cli_llm('claude-code', 'claude-sonnet-5-5', 'full'),
                 system_prompt='s', tools=[], owner_id='u1')
    await wild.save()
    await update_agent.run(agent='Wild', model='codex/gpt-5.5', parent=main)
    wild = await Agent.get(wild.id)
    assert (wild.llm.provider, wild.llm.harness_mode) == ('codex', 'edit')  # the creator's cap


async def test_no_agent_is_put_on_a_cli_on_a_shared_server(db, cli_installed, monkeypatch):
    from cognitrix.agents import Agent
    from cognitrix.tools.agent_admin import create_agent

    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    main = await _creator()
    text = _text(await create_agent.run(name='Remote', description='d', model='codex/gpt-5.5', parent=main))
    assert 'only in the desktop app' in text
    assert not [a for a in await Agent.all() if a.name == 'Remote']
