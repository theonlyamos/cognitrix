"""Per-user MCP servers: who may add, see, change and use them.

- People add http/sse servers for themselves; only admins add stdio servers,
  shared servers, or servers on private addresses (except in the desktop app).
- One person's servers (and the tokens in their headers) are invisible and
  unusable for everyone else, including through a shared agent.
- Header values never come back from the API; "***" keeps the stored value.
- MCP tools ask before running unless the server marks them read-only.
"""
import asyncio
import ipaddress
import sys
import textwrap

import pytest
from fastapi import HTTPException


@pytest.fixture
async def db(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema, _patch_odbms_sqlite

    db_file = str(tmp_path / 'mcp.db')
    if hasattr(DBMS, 'initialize_async'):
        await DBMS.initialize_async('sqlite', database=db_file)
    else:
        DBMS.initialize('sqlite', database=db_file)
    _patch_odbms_sqlite()
    await _ensure_schema()

    monkeypatch.delenv('COGNITRIX_ADMIN_EMAILS', raising=False)
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    # Keep the developer's own ~/.cognitrix/mcp.json out of these tests.
    from cognitrix.mcp import registry
    monkeypatch.setattr(registry, '_file_servers', lambda: [])

    # Pretend every hostname resolves to a public address unless a test says otherwise.
    from cognitrix.api.routes import mcp as mcp_routes

    async def public(host, port):
        if host in ('localhost',):
            return [ipaddress.ip_address('127.0.0.1')]
        try:
            return [ipaddress.ip_address(host)]
        except ValueError:
            return [ipaddress.ip_address('93.184.216.34')]

    monkeypatch.setattr(mcp_routes, '_resolve_host', public)
    yield

    from cognitrix.mcp.client import get_dynamic_client
    client = await get_dynamic_client()
    await client.disconnect_all()


async def _user(name, email):
    from cognitrix.models import User

    user = User(name=name, email=email, password='x' * 20)
    await user.save()
    return await User.find_one({'email': email})


def _agent(name, **kwargs):
    from cognitrix.agents import Agent
    from cognitrix.providers import LLM

    return Agent(name=name, system_prompt='x',
                 llm=LLM(provider='openai', api_key='k-1234567890', model='m'), **kwargs)


def _ctx(user):
    from cognitrix.common.security import AuthContext

    return AuthContext(user=user)


async def _admin_and_member():
    admin = await _user('Ada', 'ada@example.com')  # first account is the admin
    member = await _user('Bob', 'bob@example.com')
    return admin, member


async def test_member_adds_https_server_and_headers_stay_secret(db):
    from cognitrix.api.routes import mcp

    _, member = await _admin_and_member()
    created = await mcp.add_server(
        mcp.ServerBody(name='notion', url='https://mcp.example.com/mcp',
                       headers={'Authorization': 'Bearer secret-token-123'}),
        _ctx(member),
    )
    assert created['header_names'] == ['Authorization']
    assert 'secret-token-123' not in repr(created)
    assert created['shared'] is False

    listed = await mcp.list_servers(_ctx(member))
    assert [s['name'] for s in listed['servers']] == ['notion']
    assert 'secret-token-123' not in repr(listed)
    assert listed['can_add_local'] is False

    # "***" keeps the stored value; a new value replaces it.
    await mcp.update_server(created['id'], mcp.ServerUpdate(
        description='Docs', headers={'Authorization': '***', 'X-Extra': '1'}), _ctx(member))
    from cognitrix.mcp import registry
    config = await registry.resolve(created['id'], member.id)
    assert config.headers == {'Authorization': 'Bearer secret-token-123', 'X-Extra': '1'}
    assert config.description == 'Docs'


async def test_member_cannot_add_stdio_shared_or_private_servers(db, monkeypatch):
    from cognitrix.api.routes import mcp

    _, member = await _admin_and_member()
    ctx = _ctx(member)
    with pytest.raises(HTTPException) as e:
        await mcp.add_server(mcp.ServerBody(name='shell', transport='stdio', command='python'), ctx)
    assert e.value.status_code == 403
    with pytest.raises(HTTPException) as e:
        await mcp.add_server(mcp.ServerBody(name='team', url='https://mcp.example.com', shared=True), ctx)
    assert e.value.status_code == 403
    for url in ('http://mcp.example.com', 'https://localhost:8000/mcp',
                'https://169.254.169.254/latest', 'https://10.0.0.5/mcp'):
        with pytest.raises(HTTPException) as e:
            await mcp.add_server(mcp.ServerBody(name='x', url=url), ctx)
        assert e.value.status_code == 400, url

    # The desktop app runs on the person's own machine: local servers are fine.
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    created = await mcp.add_server(mcp.ServerBody(name='local', url='http://127.0.0.1:8000/mcp'), ctx)
    assert created['url'] == 'http://127.0.0.1:8000/mcp'


async def test_bad_and_duplicate_names_are_refused(db):
    from cognitrix.api.routes import mcp

    _, member = await _admin_and_member()
    with pytest.raises(HTTPException) as e:
        await mcp.add_server(mcp.ServerBody(name='has space', url='https://a.example.com'), _ctx(member))
    assert e.value.status_code == 400
    await mcp.add_server(mcp.ServerBody(name='github', url='https://a.example.com'), _ctx(member))
    with pytest.raises(HTTPException) as e:
        await mcp.add_server(mcp.ServerBody(name='github', url='https://b.example.com'), _ctx(member))
    assert e.value.status_code == 409


async def test_one_persons_server_is_invisible_to_others(db):
    from cognitrix.api.routes import mcp
    from cognitrix.api.routes.agents import _check_mcp_servers
    from cognitrix.mcp import registry

    admin, member = await _admin_and_member()
    mine = await mcp.add_server(
        mcp.ServerBody(name='private', url='https://mcp.example.com', headers={'Authorization': 't'}),
        _ctx(member),
    )

    listed = await mcp.list_servers(_ctx(admin))
    assert listed['servers'] == []
    assert await registry.resolve(mine['id'], admin.id) is None
    assert await registry.resolve('private', admin.id) is None
    for call in (
        mcp.update_server(mine['id'], mcp.ServerUpdate(description='x'), _ctx(admin)),
        mcp.delete_server(mine['id'], _ctx(admin)),
        mcp.test_server(mine['id'], _ctx(admin)),
    ):
        with pytest.raises(HTTPException) as e:
            await call
        assert e.value.status_code == 404

    # Someone else's agent, and a shared agent, can't name it.
    for owner in (admin.id, None):
        agent = _agent('a', owner_id=owner, mcp_servers=[mine['id']])
        with pytest.raises(HTTPException) as e:
            await _check_mcp_servers(agent)
        assert e.value.status_code == 400
        assert await registry.agent_servers(agent) == []

    # The owner's agent can, and gets the two MCP tools.
    agent = _agent('b', owner_id=member.id, mcp_servers=[mine['id'], mine['id']])
    await _check_mcp_servers(agent)
    assert agent.mcp_servers == [mine['id']]
    assert {'List Mcp Tools', 'Run Mcp Tool'} <= {t.name for t in agent.tools}
    assert [c.name for c in await registry.agent_servers(agent)] == ['private']


async def test_shared_servers_need_an_admin_and_are_read_only_to_members(db):
    from cognitrix.api.routes import mcp

    admin, member = await _admin_and_member()
    shared = await mcp.add_server(
        mcp.ServerBody(name='team', url='https://mcp.example.com', shared=True,
                       headers={'Authorization': 'Bearer admin-token'}),
        _ctx(admin),
    )
    listed = await mcp.list_servers(_ctx(member))
    row = listed['servers'][0]
    assert row['shared'] is True and row['can_edit'] is False
    assert row['url'] is None and row['header_names'] == []
    with pytest.raises(HTTPException) as e:
        await mcp.update_server(shared['id'], mcp.ServerUpdate(description='x'), _ctx(member))
    assert e.value.status_code == 403


SERVER_SCRIPT = textwrap.dedent('''
    from mcp.server.mcpserver import MCPServer
    from mcp.types import ToolAnnotations

    server = MCPServer("notes")

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def read_note(title: str) -> str:
        """Read a note."""
        return f"note {title}"

    @server.tool()
    def delete_note(title: str) -> str:
        """Delete a note."""
        return f"deleted {title}"

    server.run()
''')


async def test_admin_stdio_server_lists_tools_and_writes_need_approval(db, tmp_path):
    from cognitrix.agents.base import AgentManager
    from cognitrix.api.routes import mcp
    from cognitrix.api.routes.agents import _check_mcp_servers
    from cognitrix.mcp.tools import create_mcp_tool_wrapper
    from cognitrix.tools.base import ToolManager
    from cognitrix.tools.mcp import list_mcp_tools, run_mcp_tool

    admin, _ = await _admin_and_member()
    script = tmp_path / 'notes_server.py'
    script.write_text(SERVER_SCRIPT)
    created = await mcp.add_server(
        mcp.ServerBody(name='notes', transport='stdio', command=sys.executable, args=[str(script)]),
        _ctx(admin),
    )

    result = await mcp.test_server(created['id'], _ctx(admin))
    assert result['connected'] is True, result
    flags = {t['name']: t['read_only'] for t in result['tools']}
    assert flags == {'read_note': True, 'delete_note': False}
    asks = {t['name']: t['asks_first'] for t in result['tools']}
    assert asks == {'read_note': False, 'delete_note': True}

    agent = _agent('n', owner_id=admin.id, mcp_servers=[created['id']])
    await _check_mcp_servers(agent)
    assert 'read_note' in (await list_mcp_tools.run(parent=agent)).content
    assert 'note hi' in (await run_mcp_tool.run(
        server='notes', tool_name='read_note', arguments={'title': 'hi'}, parent=agent)).content

    manager = AgentManager.__new__(AgentManager)
    manager.agent = agent
    run_tool = ToolManager.get_by_name('Run Mcp Tool')
    assert await manager._mcp_write_risk(run_tool, {'server': 'notes', 'tool_name': 'read_note'}) is None
    risk = await manager._mcp_write_risk(run_tool, {'server': 'notes', 'tool_name': 'delete_note'})
    assert risk is not None and risk.risk_level.value == 'high'

    tools = {t['name']: t for t in result['tools']}
    wrapper = create_mcp_tool_wrapper('notes', {'name': 'delete_note', 'annotations': {}}, created['id'])
    assert wrapper.approval_mode == 'always'
    wrapper = create_mcp_tool_wrapper('notes', {'name': 'read_note', 'annotations': {'readOnlyHint': True}}, created['id'])
    assert wrapper.approval_mode == 'risk_based'
    # Undoable changes run unattended; actions we can't classify still ask.
    wrapper = create_mcp_tool_wrapper('notes', {'name': 'create_note', 'annotations': {}}, created['id'])
    assert wrapper.approval_mode == 'risk_based'
    wrapper = create_mcp_tool_wrapper('notes', {'name': 'execute_sql', 'annotations': {}}, created['id'])
    assert wrapper.approval_mode == 'always'
    assert tools


# ---------------------------------------------------------------- advanced settings

STOPPING_SCRIPT = textwrap.dedent('''
    import os
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("flaky")

    @server.tool()
    def where() -> str:
        """Say which folder this runs in."""
        return os.getcwd()

    @server.tool()
    def stop() -> str:
        """Stop the server without answering."""
        os._exit(1)

    server.run()
''')


async def test_check_tries_a_server_before_it_is_saved(db, tmp_path):
    from cognitrix.api.routes import mcp
    from cognitrix.models.mcp_server import MCPServer

    admin, member = await _admin_and_member()
    script = tmp_path / 'notes_server.py'
    script.write_text(SERVER_SCRIPT)
    result = await mcp.check_server(
        mcp.CheckBody(transport='stdio', command=sys.executable, args=[str(script)]), _ctx(admin))
    assert result['connected'] is True, result
    assert {t['name'] for t in result['tools']} == {'read_note', 'delete_note'}
    assert isinstance(result['ms'], int)
    assert not await MCPServer.all()  # nothing was saved

    bad = await mcp.check_server(
        mcp.CheckBody(transport='stdio', command=sys.executable, args=[str(tmp_path / 'missing.py')]), _ctx(admin))
    assert bad['connected'] is False and bad['error']

    with pytest.raises(HTTPException) as denied:
        await mcp.check_server(mcp.CheckBody(transport='stdio', command=sys.executable), _ctx(member))
    assert denied.value.status_code == 403


async def test_check_says_when_a_web_server_wants_a_sign_in(db, monkeypatch):
    from cognitrix.api.routes import mcp
    from cognitrix.mcp import oauth

    _, member = await _admin_and_member()

    async def wants_sign_in(url, *, allow_private=False, transport=None, headers=None):
        return True

    monkeypatch.setattr(oauth, 'needs_sign_in', wants_sign_in)
    result = await mcp.check_server(mcp.CheckBody(transport='auto', url='https://mcp.example.com/mcp'), _ctx(member))
    assert result == {'connected': False, 'tools': [], 'error': None, 'needs_sign_in': True, 'ms': None}


async def test_working_folder_tool_time_limit_and_restart_are_saved(db, tmp_path):
    from cognitrix.api.routes import mcp
    from cognitrix.mcp import registry

    admin, _ = await _admin_and_member()
    script = tmp_path / 'flaky.py'
    script.write_text(STOPPING_SCRIPT)
    folder = tmp_path / 'work'
    folder.mkdir()

    with pytest.raises(HTTPException) as missing:
        await mcp.add_server(mcp.ServerBody(
            name='flaky', transport='stdio', command=sys.executable, args=[str(script)],
            cwd=str(tmp_path / 'nowhere')), _ctx(admin))
    assert missing.value.status_code == 400

    created = await mcp.add_server(mcp.ServerBody(
        name='flaky', transport='stdio', command=sys.executable, args=[str(script)],
        cwd=str(folder), tool_timeout=120, timeout=45), _ctx(admin))
    assert created['cwd'] == str(folder)
    assert created['tool_timeout'] == 120 and created['timeout'] == 45 and created['restart'] is True

    config = await registry.resolve(created['id'], admin.id)
    assert config.working_directory == str(folder) and config.tool_timeout == 120 and config.restart is True

    from cognitrix.mcp.client import get_dynamic_client
    client = await get_dynamic_client()
    assert await registry.prepare(client, config) is None
    where = await client.call_tool(config.key, 'where', {})
    assert str(folder) in str(where)

    # The server dies mid-call: it is started again, and the call is not repeated.
    stopped = await client.call_tool(config.key, 'stop', {})
    assert 'started again' in str(stopped)
    assert client.is_connected(config.key)

    # With restart off it stays stopped until someone tests it by hand.
    updated = await mcp.update_server(created['id'], mcp.ServerUpdate(restart=False, tool_timeout=0), _ctx(admin))
    assert updated['restart'] is False and updated['tool_timeout'] is None
    config = await registry.resolve(created['id'], admin.id)
    assert await registry.prepare(client, config) is None
    assert 'not to start again' in str(await client.call_tool(config.key, 'stop', {}))
    assert not client.is_connected(config.key)
    assert 'set not to start again' in (await registry.prepare(client, config) or '')
    tested = await mcp.test_server(created['id'], _ctx(admin))
    assert tested['connected'] is True


async def test_auto_connection_type_falls_back_to_sse(db, monkeypatch):
    from cognitrix.api.routes import mcp
    from cognitrix.mcp import oauth

    _, member = await _admin_and_member()

    class Reply:
        def __init__(self, status):
            self.status_code = status

    async def old_server(url, token=None, *, allow_private=False):
        return Reply(405)

    monkeypatch.setattr(oauth, 'probe', old_server)
    created = await mcp.add_server(mcp.ServerBody(name='old', transport='auto', url='https://old.example.com/sse'),
                                   _ctx(member))
    assert created['transport'] == 'sse'

    async def new_server(url, token=None, *, allow_private=False):
        return Reply(200)

    monkeypatch.setattr(oauth, 'probe', new_server)
    created = await mcp.add_server(mcp.ServerBody(name='new', transport='auto', url='https://new.example.com/mcp'),
                                   _ctx(member))
    assert created['transport'] == 'http'


async def test_listing_tools_reconnects_when_the_connection_died_while_idle(db, tmp_path):
    from cognitrix.api.routes import mcp
    from cognitrix.mcp import registry
    from cognitrix.mcp.client import get_dynamic_client

    admin, _ = await _admin_and_member()
    script = tmp_path / 'notes_server.py'
    script.write_text(SERVER_SCRIPT)
    created = await mcp.add_server(
        mcp.ServerBody(name='notes', transport='stdio', command=sys.executable, args=[str(script)]), _ctx(admin))
    config = await registry.resolve(created['id'], admin.id)
    client = await get_dynamic_client()
    assert await registry.prepare(client, config) is None
    await client.connections[config.key]['streams'][1].aclose()  # the pipe to the server goes away

    tools = await mcp.server_tools(created['id'], _ctx(admin))
    assert tools['connected'] is True
    assert {t['name'] for t in tools['tools']} == {'read_note', 'delete_note'}


async def test_listing_tools_leaves_a_stopped_server_alone_when_restart_is_off(db, tmp_path):
    from cognitrix.api.routes import mcp
    from cognitrix.mcp import registry
    from cognitrix.mcp.client import get_dynamic_client

    admin, _ = await _admin_and_member()
    script = tmp_path / 'notes_server.py'
    script.write_text(SERVER_SCRIPT)
    created = await mcp.add_server(
        mcp.ServerBody(name='notes', transport='stdio', command=sys.executable, args=[str(script)], restart=False),
        _ctx(admin))
    config = await registry.resolve(created['id'], admin.id)
    client = await get_dynamic_client()
    assert await registry.prepare(client, config) is None
    await client.connections[config.key]['streams'][1].aclose()

    assert await client.list_tools(config.key) is None
    assert not client.is_connected(config.key)
    assert 'set not to start again' in (await registry.prepare(client, config) or '')


async def test_check_tries_the_headers_before_asking_for_a_sign_in(db, monkeypatch):
    from cognitrix.api.routes import mcp
    from cognitrix.mcp import oauth
    from cognitrix.mcp.client import DynamicMCPClient

    _, member = await _admin_and_member()
    seen = {}

    async def wants_sign_in(url, *, allow_private=False, transport=None, headers=None):
        return True  # what the server says to a request without the key

    async def connect(self, config):
        seen['headers'] = config.headers
        return seen.get('works', True)

    async def no_tools(self, name, **_):
        return []

    monkeypatch.setattr(oauth, 'needs_sign_in', wants_sign_in)
    monkeypatch.setattr(DynamicMCPClient, 'connect_to_server', connect)
    monkeypatch.setattr(DynamicMCPClient, 'list_tools', no_tools)
    body = mcp.CheckBody(transport='http', url='https://mcp.example.com/mcp', headers={'X-API-Key': 'k'})
    result = await mcp.check_server(body, _ctx(member))
    assert result['connected'] is True and result['needs_sign_in'] is False
    assert seen['headers'] == {'X-API-Key': 'k'}

    # The key didn't get in and the server asks for a sign-in: say so.
    seen['works'] = False
    result = await mcp.check_server(body, _ctx(member))
    assert result['connected'] is False and result['needs_sign_in'] is True


async def test_a_servers_own_tool_time_limit_also_moves_the_outer_limit(db, tmp_path):
    from cognitrix.agents.base import _limit_for
    from cognitrix.api.routes import mcp
    from cognitrix.mcp.tools import create_mcp_tool_wrapper
    from cognitrix.tasks.runtime import _SnapshotBoundTool
    from cognitrix.tools.base import ToolManager

    admin, _ = await _admin_and_member()
    created = await mcp.add_server(
        mcp.ServerBody(name='slow', transport='stdio', command=sys.executable, tool_timeout=1800), _ctx(admin))
    agent = _agent('n', owner_id=admin.id, mcp_servers=[created['id']])
    wrapper = create_mcp_tool_wrapper('slow', {'name': 'build', 'annotations': {}}, created['id'], 1800)
    run_tool = ToolManager.get_by_name('Run Mcp Tool')

    class Plain:
        name = 'Plain'

    assert await _limit_for(Plain(), {}, agent, 900) == 900
    assert await _limit_for(wrapper, {}, agent, 900) == 1840
    assert await _limit_for(wrapper, {}, agent, None) == 1840
    # The same tool wrapped for a task run, and Run Mcp Tool naming the server.
    assert await _limit_for(_SnapshotBoundTool(wrapper, wrapper.to_dict_format()), {}, agent, 900) == 1840
    assert await _limit_for(run_tool, {'server': 'slow', 'tool_name': 'build'}, agent, 900) == 1840
    assert await _limit_for(run_tool, {'server': 'other', 'tool_name': 'build'}, agent, 900) == 900

    # Clearing the limit applies at once, even to a wrapper made before.
    await mcp.update_server(created['id'], mcp.ServerUpdate(tool_timeout=0), _ctx(admin))
    # Without a limit of its own the app's applies, after the time it may take to connect.
    assert await _limit_for(wrapper, {}, agent, 900) == 930


async def test_kept_secrets_do_not_follow_a_server_to_a_new_place(db, monkeypatch):
    from cognitrix.api.routes import mcp

    admin, member = await _admin_and_member()
    web = await mcp.add_server(
        mcp.ServerBody(name='tracker', url='https://mcp.example.com/mcp', headers={'X-API-Key': 'k'}), _ctx(member))
    moved = dict(transport='http', url='https://other.example.net/mcp', headers={'X-API-Key': mcp.KEEP})
    with pytest.raises(HTTPException) as test:
        await mcp.check_server(mcp.CheckBody(id=web['id'], **moved), _ctx(member))
    assert test.value.status_code == 400 and 'Enter them again' in test.value.detail
    with pytest.raises(HTTPException) as saved:
        await mcp.update_server(web['id'], mcp.ServerUpdate(**moved), _ctx(member))
    assert saved.value.status_code == 400
    with pytest.raises(HTTPException):  # headers left out of the update means "as saved"
        await mcp.update_server(web['id'], mcp.ServerUpdate(url='https://other.example.net/mcp'), _ctx(member))
    # A new value, or the same host on another path, is fine.
    fresh = await mcp.update_server(
        web['id'], mcp.ServerUpdate(url='https://mcp.example.com/v2', headers={'X-API-Key': mcp.KEEP}), _ctx(member))
    assert fresh['url'] == 'https://mcp.example.com/v2'
    fresh = await mcp.update_server(
        web['id'], mcp.ServerUpdate(url='https://other.example.net/mcp', headers={'X-API-Key': 'new'}), _ctx(member))
    assert fresh['url'] == 'https://other.example.net/mcp'

    local = await mcp.add_server(
        mcp.ServerBody(name='db', transport='stdio', command='npx', args=['pkg-a'], env={'TOKEN': 't'}), _ctx(admin))
    with pytest.raises(HTTPException) as swapped:
        await mcp.check_server(
            mcp.CheckBody(id=local['id'], transport='stdio', command='npx', args=['pkg-b'], env={'TOKEN': mcp.KEEP}),
            _ctx(admin))
    assert swapped.value.status_code == 400
    with pytest.raises(HTTPException):
        await mcp.update_server(local['id'], mcp.ServerUpdate(args=['pkg-b']), _ctx(admin))
    kept = await mcp.update_server(local['id'], mcp.ServerUpdate(description='notes'), _ctx(admin))
    assert kept['env_names'] == ['TOKEN']


WAITING_SCRIPT = textwrap.dedent('''
    import asyncio
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("waiting")

    @server.tool()
    async def wait() -> str:
        """Take a long time."""
        await asyncio.sleep(60)
        return "done"

    server.run()
''')


async def test_disconnecting_on_purpose_does_not_start_the_command_again(db, tmp_path):
    from cognitrix.api.routes import mcp
    from cognitrix.mcp import registry
    from cognitrix.mcp.client import get_dynamic_client

    admin, _ = await _admin_and_member()
    script = tmp_path / 'waiting_server.py'
    script.write_text(WAITING_SCRIPT)
    created = await mcp.add_server(
        mcp.ServerBody(name='waiting', transport='stdio', command=sys.executable, args=[str(script)]), _ctx(admin))
    config = await registry.resolve(created['id'], admin.id)
    client = await get_dynamic_client()
    assert await registry.prepare(client, config) is None

    pending = asyncio.create_task(client.call_tool(config.key, 'wait', {}))
    await asyncio.sleep(0.5)
    await mcp._disconnect(config.key)  # what editing, turning off and removing do
    answer = await asyncio.wait_for(pending, timeout=10)
    assert 'was disconnected' in str(answer)
    assert not client.is_connected(config.key)


async def test_two_calls_that_find_a_dead_server_start_it_once(db, tmp_path):
    from cognitrix.api.routes import mcp
    from cognitrix.mcp import registry
    from cognitrix.mcp.client import get_dynamic_client

    admin, _ = await _admin_and_member()
    script = tmp_path / 'notes_server.py'
    script.write_text(SERVER_SCRIPT)
    created = await mcp.add_server(
        mcp.ServerBody(name='notes', transport='stdio', command=sys.executable, args=[str(script)]), _ctx(admin))
    config = await registry.resolve(created['id'], admin.id)
    client = await get_dynamic_client()
    assert await registry.prepare(client, config) is None
    await client.connections[config.key]['streams'][1].aclose()

    starts = []
    connect = client.connect_to_server

    async def counted(cfg):
        starts.append(cfg.key)
        return await connect(cfg)

    client.connect_to_server = counted
    try:
        first, second = await asyncio.gather(client.list_tools(config.key), client.list_tools(config.key))
    finally:
        del client.connect_to_server
    assert len(first) == 2 and len(second) == 2
    assert starts == [config.key]
    assert len(await client.list_tools(config.key)) == 2


async def test_check_reports_a_failed_tool_listing_and_reads_shared_headers_as_nobody(db, monkeypatch):
    from cognitrix.api.routes import mcp
    from cognitrix.mcp import registry
    from cognitrix.mcp.client import DynamicMCPClient

    admin, member = await _admin_and_member()
    seen = {}

    async def connect(self, config):
        self.sessions[config.key] = object()
        return True

    async def broken(self, name, **_):
        return None

    async def secrets(config):
        seen['owner'] = config.owner_id
        return config

    monkeypatch.setattr(DynamicMCPClient, 'connect_to_server', connect)
    monkeypatch.setattr(DynamicMCPClient, 'list_tools', broken)
    monkeypatch.setattr(DynamicMCPClient, 'disconnect_all', lambda self: asyncio.sleep(0))
    monkeypatch.setattr(registry, '_with_saved_secrets', secrets)
    body = dict(transport='http', url='https://mcp.example.com/mcp', headers={'Authorization': 'Bearer t'})
    result = await mcp.check_server(mcp.CheckBody(shared=True, **body), _ctx(admin))
    assert result['connected'] is False and 'listing its tools failed' in result['error']
    assert seen['owner'] is None
    await mcp.check_server(mcp.CheckBody(**body), _ctx(admin))
    assert seen['owner'] == admin.id
    with pytest.raises(HTTPException) as denied:
        await mcp.check_server(mcp.CheckBody(shared=True, **body), _ctx(member))
    assert denied.value.status_code == 403


async def test_auto_connection_type_uses_the_headers_to_find_sse(db, monkeypatch):
    from cognitrix.api.routes import mcp
    from cognitrix.mcp import oauth
    from cognitrix.mcp.client import DynamicMCPClient

    _, member = await _admin_and_member()

    class Reply:
        status_code = 401  # what any server says to a request without its key

    async def unauthenticated(url, token=None, *, allow_private=False):
        return Reply()

    async def connect(self, config):
        return config.transport.value == 'sse' and config.headers == {'X-API-Key': 'k'}

    monkeypatch.setattr(oauth, 'probe', unauthenticated)
    monkeypatch.setattr(DynamicMCPClient, 'connect_to_server', connect)
    created = await mcp.add_server(
        mcp.ServerBody(name='old', transport='auto', url='https://old.example.com/events', headers={'X-API-Key': 'k'}),
        _ctx(member))
    assert created['transport'] == 'sse'


async def test_an_unreachable_web_server_fails_to_connect_without_cancelling_the_caller():
    from cognitrix.mcp.client import DynamicMCPClient
    from cognitrix.mcp.server_manager import MCPServerConfig, MCPTransportType

    client = DynamicMCPClient()
    for kind in (MCPTransportType.HTTP, MCPTransportType.SSE):
        config = MCPServerConfig(name='gone', transport=kind, url='http://127.0.0.1:9/mcp', timeout=5)
        # The SDK cancels the connecting task when the server can't be reached;
        # that must come back as "not connected", not as a cancelled request.
        assert await client.connect_to_server(config) is False
        await asyncio.sleep(0)  # a cancellation left pending would land here
        assert not client.is_connected(config.key)


async def test_a_connection_belongs_to_its_own_task_not_to_whoever_asked_first(db, tmp_path):
    from cognitrix.api.routes import mcp
    from cognitrix.mcp import registry
    from cognitrix.mcp.client import get_dynamic_client

    admin, _ = await _admin_and_member()
    script = tmp_path / 'notes_server.py'
    script.write_text(SERVER_SCRIPT)
    created = await mcp.add_server(
        mcp.ServerBody(name='notes', transport='stdio', command=sys.executable, args=[str(script)]), _ctx(admin))
    config = await registry.resolve(created['id'], admin.id)
    client = await get_dynamic_client()

    # A request opens it and ends: nothing of the connection is left tied to that task.
    opener = asyncio.create_task(registry.prepare(client, config))
    assert await opener is None
    assert opener.exception() is None
    assert len(await client.list_tools(config.key)) == 2

    # Two callers at once share one start.
    await client.disconnect_from_server(config.key)
    first, second = await asyncio.gather(client.connect_to_server(config), client.connect_to_server(config))
    assert first is True and second is True and len(client._owners) == 1

    # Closing from another task neither fails nor cancels this one, which is still running.
    assert await asyncio.create_task(client.disconnect_from_server(config.key)) is True
    await asyncio.sleep(0)
    assert not client.is_connected(config.key) and not client._owners and not client.exit_stacks

    # A caller that gives up while it is still connecting takes its attempt with it.
    slow = registry.config_from_row(await _slow_row(admin))
    waiting = asyncio.create_task(client.connect_to_server(slow))
    await asyncio.sleep(0.3)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    for _ in range(100):  # stopping the command can take a few seconds
        if not client._owners:
            break
        await asyncio.sleep(0.1)
    assert not client._owners and not client.is_connected(slow.key)


async def _slow_row(admin):
    """A command that never answers the handshake."""
    from cognitrix.models.mcp_server import MCPServer

    row = MCPServer(name='silent', owner_id=None, transport='stdio', command=sys.executable,
                    args=['-c', 'import time; time.sleep(30)'], timeout=20, enabled=True)
    await row.save()
    return await MCPServer.find_one({'name': 'silent'})


SLOW_START_SCRIPT = textwrap.dedent('''
    import time
    time.sleep(1.5)  # still starting when the server is turned off
''') + SERVER_SCRIPT


async def test_turning_a_server_off_stops_one_that_is_still_starting(db, tmp_path):
    from cognitrix.api.routes import mcp
    from cognitrix.mcp import registry
    from cognitrix.mcp.client import get_dynamic_client

    admin, _ = await _admin_and_member()
    script = tmp_path / 'slow_notes.py'
    script.write_text(SLOW_START_SCRIPT)
    created = await mcp.add_server(
        mcp.ServerBody(name='notes', transport='stdio', command=sys.executable, args=[str(script)]), _ctx(admin))
    key = created['id']
    client = await get_dynamic_client()

    # An agent's call starts the command; Settings turns the server off before it has answered.
    starting = asyncio.create_task(registry.prepare_key(key))
    await asyncio.sleep(0.4)
    assert key in client._owners and not client.is_connected(key)
    await mcp.update_server(key, mcp.ServerUpdate(enabled=False), _ctx(admin))
    problem = await starting
    assert problem and 'turned off' in problem
    await asyncio.sleep(2)  # past the point where it would have come up
    assert not client.is_connected(key) and key not in client._owners and key not in client.exit_stacks

    # Settings read before a change can't start it afterwards, whichever caller holds them.
    await mcp.update_server(key, mcp.ServerUpdate(enabled=True), _ctx(admin))
    seen = client.revision(key)
    old = await registry.resolve(key, admin.id)
    await mcp.update_server(key, mcp.ServerUpdate(description='changed'), _ctx(admin))
    assert await client.connect_to_server(old, revision=seen) is False
    assert not client.is_connected(key) and key not in client._owners

    # A connection that finishes opening after it was closed is dropped, not published.
    opening = asyncio.create_task(client.connect_to_server(old))
    await asyncio.sleep(0.2)
    owner = client._owners[key]
    client._owners.pop(key)  # as a disconnect does, without the cancel
    assert await opening is False
    await owner.task
    assert not client.is_connected(key) and key not in client.exit_stacks


async def test_a_new_working_folder_is_a_new_place_for_saved_variables(db, tmp_path):
    from cognitrix.api.routes import mcp

    admin, _ = await _admin_and_member()
    first, second = tmp_path / 'one', tmp_path / 'two'
    first.mkdir()
    second.mkdir()
    local = await mcp.add_server(mcp.ServerBody(
        name='db', transport='stdio', command='python', args=['server.py'], env={'TOKEN': 't'}, cwd=str(first)), _ctx(admin))
    same = dict(transport='stdio', command='python', args=['server.py'], env={'TOKEN': mcp.KEEP})
    with pytest.raises(HTTPException) as tested:
        await mcp.check_server(mcp.CheckBody(id=local['id'], cwd=str(second), **same), _ctx(admin))
    assert tested.value.status_code == 400 and 'working folder' in tested.value.detail
    with pytest.raises(HTTPException) as saved:
        await mcp.update_server(local['id'], mcp.ServerUpdate(cwd=str(second)), _ctx(admin))
    assert saved.value.status_code == 400
    with pytest.raises(HTTPException):  # no folder at all is also somewhere else
        await mcp.update_server(local['id'], mcp.ServerUpdate(cwd=''), _ctx(admin))
    # The same folder written another way, or new values, are fine.
    kept = await mcp.update_server(local['id'], mcp.ServerUpdate(cwd=str(first) + '/'), _ctx(admin))
    assert kept['cwd'] == str(first) and kept['env_names'] == ['TOKEN']
    moved = await mcp.update_server(local['id'], mcp.ServerUpdate(cwd=str(second), env={'TOKEN': 'new'}), _ctx(admin))
    assert moved['cwd'] == str(second)


async def test_an_update_only_writes_what_it_sent_and_saves_take_turns(db, monkeypatch):
    from cognitrix.api.routes import mcp
    from cognitrix.models.mcp_server import MCPServer

    _, member = await _admin_and_member()
    web = await mcp.add_server(
        mcp.ServerBody(name='tracker', url='https://mcp.example.com/mcp', headers={'X-API-Key': 'k'}), _ctx(member))
    written = []
    update_one = MCPServer.update_one

    async def spy(query, changes, *args, **kwargs):
        written.append(dict(changes))
        return await update_one(query, changes, *args, **kwargs)

    monkeypatch.setattr(MCPServer, 'update_one', spy)
    await mcp.update_server(web['id'], mcp.ServerUpdate(enabled=False), _ctx(member))
    assert written == [{'enabled': False}]

    # Two saves at once: one moves the server with a new key, the other only turns it on.
    # Whichever goes first, the address and its key stay together.
    moved, _on = await asyncio.gather(
        mcp.update_server(web['id'], mcp.ServerUpdate(
            url='https://other.example.net/mcp', headers={'X-API-Key': 'new'}), _ctx(member)),
        mcp.update_server(web['id'], mcp.ServerUpdate(enabled=True), _ctx(member)),
    )
    assert moved['url'] == 'https://other.example.net/mcp'
    row = await MCPServer.get(web['id'])
    from cognitrix.mcp import registry
    config = registry.config_from_row(row)
    assert (config.url, config.headers, config.enabled) == ('https://other.example.net/mcp', {'X-API-Key': 'new'}, True)
    assert all('url' not in changes for changes in written if 'enabled' in changes)


async def test_testing_a_saved_server_says_when_its_tools_could_not_be_listed(db, monkeypatch):
    from cognitrix.api.routes import mcp
    from cognitrix.mcp import registry
    from cognitrix.mcp.client import DynamicMCPClient

    _, member = await _admin_and_member()
    web = await mcp.add_server(mcp.ServerBody(name='tracker', url='https://mcp.example.com/mcp'), _ctx(member))

    async def ready(client, config, **kwargs):
        return None

    answers = {'tools': None}

    async def tools(self, key, **kwargs):
        return answers['tools']

    monkeypatch.setattr(registry, 'prepare', ready)
    monkeypatch.setattr(DynamicMCPClient, 'list_tools', tools)
    for call in (mcp.test_server, mcp.server_tools):
        failed = await call(web['id'], _ctx(member))
        assert failed['connected'] is False and failed['tools'] == [] and 'listing its tools failed' in failed['error']
    answers['tools'] = []
    empty = await mcp.server_tools(web['id'], _ctx(member))
    assert empty == {'connected': True, 'tools': [], 'error': None}


async def test_connecting_does_not_use_up_the_tools_own_time(db):
    from cognitrix.agents.base import _limit_for
    from cognitrix.api.routes import mcp
    from cognitrix.mcp.tools import create_mcp_tool_wrapper

    admin, _ = await _admin_and_member()
    created = await mcp.add_server(mcp.ServerBody(
        name='slow', transport='stdio', command=sys.executable, timeout=45, tool_timeout=10), _ctx(admin))
    agent = _agent('n', owner_id=admin.id, mcp_servers=[created['id']])
    wrapper = create_mcp_tool_wrapper('slow', {'name': 'build', 'annotations': {}}, created['id'], 10)
    # 45 seconds to start, then 10 for the tool, and a moment for its answer to come through.
    assert await _limit_for(wrapper, {}, agent, 900) == 65
