"""Lists and counts read a few columns, not every row whole.

A chat row holds its whole conversation and an agent row every tool it has, so
pages that only need names, counts or times must not build those rows. Opens a
database the way the app does (initialize_database), so it runs on each of them.
"""
import pytest

from cognitrix import config
from cognitrix.agents import Agent
from cognitrix.agents import access as agent_access
from cognitrix.sessions.base import Session


@pytest.fixture
async def database(tmp_path, monkeypatch):
    from odbms import DBMS

    monkeypatch.setattr(config.settings, 'get_database_config', lambda: {
        'type': 'sqlite', 'host': '', 'port': 0, 'user': '', 'password': '', 'name': str(tmp_path / 'light.db'),
    })
    await config.initialize_database()
    yield DBMS.Database
    await DBMS.disconnect_async()


def _no_whole_rows(monkeypatch, model):
    async def boom(*args, **kwargs):
        raise AssertionError(f'{model.__name__} rows were read whole')

    for name in ('find', 'find_many', 'all', 'get', 'find_one'):
        monkeypatch.setattr(model, name, boom)


async def _chat(user_id, **fields):
    session = Session(agent_id='agent-1', user_id=user_id, chat=[{'role': 'user', 'content': 'x' * 2000}], **fields)
    await session.save()
    return session


async def test_find_columns_gives_the_named_columns_of_matching_rows(database):
    mine = await _chat('user-1', project_id='p1')
    await _chat('user-2', project_id='p2')

    rows = await Session.find_columns({'user_id': 'user-1'}, ('project_id', 'archived'))
    assert [(r['id'], r['project_id']) for r in rows] == [(str(mine.id), 'p1')]
    assert set(rows[0]) == {'id', 'project_id', 'archived'}, 'no conversation comes along'
    assert await Session.find_columns({'user_id': 'nobody'}) == []
    assert [r['id'] for r in await Session.find_columns(limit=1, sort=[('created_at', -1)])] != []


async def test_the_dashboard_status_and_project_counts_do_not_read_conversations(database, monkeypatch):
    from cognitrix.assistant import signals
    from cognitrix.projects import store

    await _chat('user-1', project_id='p1')
    await _chat('user-1', project_id='p1')
    await _chat('user-1', project_id='p1', archived=True)
    await _chat('user-1', project_id='p2', incognito=True)
    await _chat('user-1')
    await _chat('user-2', project_id='p1')
    _no_whole_rows(monkeypatch, Session)

    before = await signals._activity('user-1')
    assert before.startswith('5:') and len(before) > 10, 'how many chats, and when one last changed'
    assert await signals._activity('nobody') == '0:'

    counts = await store.counts('user-1')
    assert set(counts) == {'p1'} and counts['p1']['chats'] == 2 and counts['p1']['last']


async def test_activity_changes_when_a_chat_does(database):
    from cognitrix.assistant import signals

    chat = await _chat('user-1')
    before = await signals._activity('user-1')
    chat.chat.append({'role': 'assistant', 'content': 'hello'})
    await chat.save()
    assert await signals._activity('user-1') != before


async def test_agent_names_follow_who_may_see_the_agent(database, monkeypatch):
    from cognitrix.agents.starter_team import SPECIALISTS, missing_specialists
    from cognitrix.providers import LLM

    def agent(name, owner, shared=None, **fields):
        return Agent(name=name, owner_id=owner, shared_with=shared or {}, system_prompt='x',
                     llm=LLM(provider='ollama'), **fields)

    mine = agent(SPECIALISTS[0].name, 'user-1')
    theirs = agent('Theirs', 'user-2')
    lent = agent('Lent to me', 'user-2', {'user-1': 'use'})
    for_all = agent('For everyone', 'user-2', {'*': 'edit'})
    unowned = agent('Built in', None)
    helper = agent(SPECIALISTS[1].name, 'user-1', is_sub_agent=True)
    for row in (mine, theirs, lent, for_all, unowned, helper):
        await row.save()

    whole = {str(a.id): a.name for a in await agent_access.visible_agents('user-1')}
    _no_whole_rows(monkeypatch, Agent)
    names = await agent_access.visible_agent_names('user-1')
    assert names == whole and str(theirs.id) not in names and len(names) == 5

    missing = {s.name for s in await missing_specialists('user-1')}
    assert SPECIALISTS[0].name not in missing, 'an agent of theirs with that name counts'
    assert SPECIALISTS[1].name in missing, 'a helper made during a chat does not'


@pytest.mark.sqlite_only
async def test_chat_look_ups_have_indexes_and_saves_do_not_wait_for_the_disk(database):
    names = {row['name'] for row in await database.query("SELECT name FROM sqlite_master WHERE type = 'index'")}
    wanted = {name for name, *_ in config._INDEXES if name.startswith(('ix_sessions_', 'ix_chat_indexes_', 'ix_usage_'))}
    assert len(wanted) >= 9 and wanted <= names

    plan = await database.query(
        'EXPLAIN QUERY PLAN SELECT "id", "updated_at" FROM "sessions" WHERE "user_id" = ?', ('user-1',))
    assert any('ix_sessions_user_updated' in str(row) for row in plan), plan
    assert (await database.query('PRAGMA synchronous'))[0]['synchronous'] == 1, 'NORMAL'
    assert (await database.query('PRAGMA journal_mode'))[0]['journal_mode'] == 'wal'


async def test_usage_reads_only_the_days_asked_for(database):
    from datetime import UTC, datetime, timedelta

    from cognitrix import usage
    from cognitrix.models.usage import UsageDay
    from cognitrix.usage import caps

    today = datetime.now(UTC).date()
    for back, calls in ((0, 1), (3, 2), (40, 4), (400, 8)):
        await UsageDay(user_id='user-1', day=(today - timedelta(days=back)).strftime('%Y-%m-%d'), agent_id='a',
                       provider='openai', model='gpt-x', calls=calls, prompt_tokens=10 * calls).save()
    await UsageDay(user_id='user-2', day=today.strftime('%Y-%m-%d'), provider='openai', model='gpt-x', calls=16).save()

    assert (await usage.summary('user-1', 7))['total']['calls'] == 3
    assert (await usage.summary('user-1', 60))['total']['calls'] == 7
    this_month = sum(c for back, c in ((0, 1), (3, 2)) if (today - timedelta(days=back)).month == today.month)
    assert (await caps.month_used('user-1'))['calls'] == this_month


async def test_light_agents_list_leaves_out_tools_and_prompt_only(database):
    from types import SimpleNamespace

    from cognitrix.api.routes import agents as agent_routes
    from cognitrix.common.security import AuthContext
    from cognitrix.providers import LLM
    from cognitrix.tools.base import ToolManager

    agent = Agent(name='Reader', llm=LLM(provider='ollama'), system_prompt='Be brief. ' * 50,
                  description='Reads things', owner_id='owner-1', tools=[ToolManager.get_by_name('Read')])
    await agent.save()
    await Agent(name='Someone else', llm=LLM(provider='ollama'), system_prompt='x', owner_id='owner-2').save()

    ctx = AuthContext(user=SimpleNamespace(id='owner-1', role='member', email='owner-1@x.test'), api_key=None)
    full = await agent_routes.list_agents(ctx)
    light = await agent_routes.list_agents(ctx, light=True)

    assert [row['name'] for row in full] == ['Reader'] == [row['name'] for row in light]
    assert full[0]['tools'] and full[0]['system_prompt']
    assert 'tools' not in light[0] and 'system_prompt' not in light[0]
    # Everything else is the same answer.
    rest = {key: value for key, value in full[0].items() if key not in ('tools', 'system_prompt')}
    assert light[0] == rest
    # The saved agent is untouched by the light read.
    again = await Agent.get(agent.id)
    assert len(again.tools) == 1 and again.system_prompt.startswith('Be brief.')


async def test_light_agents_never_look_up_every_tool_nor_build_others_agents(database, monkeypatch):
    from cognitrix.agents import all_tools
    from cognitrix.providers import LLM

    everything = Agent(name='Main', llm=LLM(provider='ollama'), system_prompt='x', owner_id='user-1', all_tools=True)
    await everything.save()
    assert everything.tools, 'saved whole, it has every tool'
    await Agent(name='Lent', llm=LLM(provider='ollama'), system_prompt='x', owner_id='user-2',
                shared_with={'user-1': 'use'}).save()
    await Agent(name='Private', llm=LLM(provider='ollama'), system_prompt='x', owner_id='user-2').save()

    def boom(*args, **kwargs):
        raise AssertionError('every tool was looked up for a light read')

    monkeypatch.setattr(all_tools, 'resolve_tools', boom)
    built = []
    original = Agent._from_db.__func__

    def counting(cls, row):
        built.append(row.get('name'))
        return original(cls, row)

    monkeypatch.setattr(Agent, '_from_db', classmethod(counting))

    agents = {a.name: a for a in await agent_access.visible_agents_light('user-1')}
    assert set(agents) == {'Main', 'Lent'} and sorted(built) == ['Lent', 'Main'], 'Private never built'
    assert agents['Main'].tools == [] and agents['Main'].all_tools is True
    assert agents['Lent'].all_tools is None


async def test_light_agents_list_route_has_no_tools_for_an_agent_with_every_tool(database, monkeypatch):
    from types import SimpleNamespace

    from cognitrix.agents import all_tools
    from cognitrix.api.routes import agents as agent_routes
    from cognitrix.common.security import AuthContext
    from cognitrix.providers import LLM

    await Agent(name='Main', llm=LLM(provider='ollama'), system_prompt='x', owner_id='owner-1', all_tools=True).save()
    monkeypatch.setattr(all_tools, 'resolve_tools', lambda *a, **k: (_ for _ in ()).throw(AssertionError('looked up')))
    ctx = AuthContext(user=SimpleNamespace(id='owner-1', role='member', email='owner-1@x.test'), api_key=None)
    light = await agent_routes.list_agents(ctx, light=True)
    assert [row['name'] for row in light] == ['Main'] and 'tools' not in light[0] and light[0]['all_tools'] is True


async def test_find_columns_on_mongodb_names_the_id_and_can_skip_sorting(monkeypatch):
    calls = []

    class FakeMongo:
        dbms = 'mongodb'

        async def find(self, table, conditions, **kwargs):
            calls.append(kwargs)
            return [{'_id': 'abc', 'title': 't'}]

    monkeypatch.setattr(Session, '_db', classmethod(lambda cls: FakeMongo()))
    assert await Session.find_columns({'user_id': 'u'}) == [{'id': 'abc'}]
    assert calls[-1]['projection'] == ['_id'], 'never an empty projection, which reads whole documents'
    assert await Session.find_columns(None, ('title',), sort=()) == [{'id': 'abc', 'title': 't'}]
    assert calls[-1]['projection'] == ['_id', 'title'] and calls[-1]['sort'] is None


async def test_find_columns_unsorted_on_sqlite(database):
    await _chat('user-1')
    assert len(await Session.find_columns({'user_id': 'user-1'}, sort=())) == 1


async def test_sqlite_tuning_is_only_for_sqlite():
    ran = []

    class Other:
        dbms = 'postgresql'

        async def query(self, statement):
            ran.append(statement)

    await config._tune_sqlite(Other())
    assert ran == []


async def test_sessions_by_agent_still_defaults_to_every_chat(database):
    import inspect
    from types import SimpleNamespace

    from cognitrix.api.routes import sessions as routes

    assert inspect.signature(routes.sessions_by_agent).parameters['exclude_tasks'].default is False
    ctx = SimpleNamespace(agent_allowed=lambda agent_id: False)
    with pytest.raises(Exception) as refused:
        await routes.sessions_by_agent('agent-1', ctx=ctx)
    assert getattr(refused.value, 'status_code', None) == 403


def test_route_names_and_operation_ids_are_unchanged():
    from fastapi import FastAPI

    from cognitrix.api.routes.agents import agents_api
    from cognitrix.api.routes.sessions import sessions_api

    app = FastAPI()
    app.include_router(agents_api)
    app.include_router(sessions_api)
    operations = {op['operationId'] for path in app.openapi()['paths'].values() for op in path.values()}
    # As on main, where the handlers themselves had these names.
    assert {'list_agents_agents_get', 'all_chats_sessions_chats_get',
            'sessions_by_agent_sessions_agents__agent_id__get'} <= operations
    assert app.url_path_for('sessions_by_agent', agent_id='a') == '/sessions/agents/a'
