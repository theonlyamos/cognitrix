"""Comprehensive tests for PR 1.4:
- cognitrix/app_control/services.py
- cognitrix/tools/app_control/connections_tool.py (Manage Connections)
- cognitrix/tools/app_control/skills_tool.py (Manage Skills)
- cognitrix/tools/app_control/system_tool.py (Manage System)

Covers tool metadata & schema invariants, Tier 0 reads, Tier 1 mutations +
durable ``execute_undo`` round-trips (including restorable ``delete_skill``),
Tier 2 admin & secret guards, Tier 3 direct-to-server widget handoffs,
``query_audit_log`` member vs admin scoping, and caller-origin denials.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cognitrix.app_control.undo import AppControlUndo, UndoConflict, UndoStale, execute_undo
from cognitrix.tools.app_control import connections_tool, skills_tool, system_tool
from cognitrix.tools.app_control.connections_tool import manage_connections
from cognitrix.tools.app_control.skills_tool import manage_skills
from cognitrix.tools.app_control.system_tool import manage_system


@pytest.fixture
async def db(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema, settings

    # Isolate workdir so health/app_settings files never pollute the real workspace.
    monkeypatch.setattr(settings, 'workdir', tmp_path / 'workdir')
    (tmp_path / 'workdir').mkdir(parents=True, exist_ok=True)

    db_file = str(tmp_path / 'pr14_app_control.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()

    # Re-register all PR 1.4 restorers cleanly for each test.
    connections_tool.register_restorers()
    skills_tool.register_restorers()
    system_tool.register_restorers()
    yield tmp_path


async def _user(name: str, email: str, *, role: str = 'member'):
    from cognitrix.models import User

    await User(name=name, email=email, password='x' * 20, role=role).save()
    return await User.find_one({'email': email})


@contextmanager
def _as(user=None, *, web_ctx: dict | None = None, **exec_kw):
    from cognitrix.safety.approval_gate import web_turn_ctx
    from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context

    uid = str(user.id) if user is not None else None
    sid = exec_kw.pop('session_id', 'sess-pr14')
    tok = set_execution_context(ToolExecutionContext(user_id=uid, session_id=sid, **exec_kw))
    w_tok = None
    if web_ctx is not None:
        w_tok = web_turn_ctx.set(web_ctx)
    try:
        yield
    finally:
        if w_tok is not None:
            web_turn_ctx.reset(w_tok)
        reset_execution_context(tok)


# ============================================================================
# 1. Shared Tool Invariants & Schema Exclusion
# ============================================================================


def test_tool_invariants_and_schema_exclude_secrets():
    assert manage_connections.name == 'Manage Connections'
    assert manage_connections.category == 'app_control'
    assert manage_connections.retryable is False
    assert manage_connections.max_attempts == 1
    assert tuple(manage_connections.supported_interfaces or ()) == ('web', 'ws')

    assert manage_skills.name == 'Manage Skills'
    assert manage_skills.category == 'app_control'
    assert manage_skills.retryable is False
    assert manage_skills.max_attempts == 1
    assert tuple(manage_skills.supported_interfaces or ()) == ('web', 'ws', 'task')

    assert manage_system.name == 'Manage System'
    assert manage_system.category == 'app_control'
    assert manage_system.retryable is False
    assert manage_system.max_attempts == 1
    assert tuple(manage_system.supported_interfaces or ()) == ('web', 'ws', 'task')

    conn_props = set(manage_connections.to_dict_format()['function']['parameters']['properties'])
    for secret_param in ('token', 'bot_token', 'app_token', 'app_secret', 'password'):
        assert secret_param not in conn_props

    sys_props = set(manage_system.to_dict_format()['function']['parameters']['properties'])
    for secret_param in ('oauth_secret', 'auth_key'):
        assert secret_param not in sys_props


# ============================================================================
# 2. Manage Connections: Tier 0, Tier 1 (+ Undo), Tier 2, Tier 3
# ============================================================================


async def test_connections_list_masks_secrets_and_test_app_and_mcp(db, monkeypatch):
    from cognitrix.common.secret_box import seal
    from cognitrix.mcp import setup as app_setup
    from cognitrix.models.chat_channel import ChatChannel
    from cognitrix.models.mcp_server import MCPServer

    alice = await _user('Alice', 'alice@example.com', role='member')
    uid = str(alice.id)

    # Create an MCP server with sealed secret header + a connected channel with bot_token
    srv = MCPServer(
        name='docs_mcp',
        owner_id=uid,
        transport='http',
        url='https://mcp.example.com/sse',
        headers=seal(json.dumps({'Authorization': 'Bearer super-secret-value-9999'})),
        enabled=False,
    )
    await srv.save()

    ch = ChatChannel(
        user_id=uid,
        kind='telegram',
        bot_token='123456:ABCDEF-raw-telegram-secret-7890',
        bot_name='@alicebot',
        enabled=True,
    )
    await ch.save()

    with _as(alice):
        res = (await manage_connections.run(action='list_connections')).outcome
    assert res.status == 'success'
    assert 'super-secret-value-9999' not in res.text
    assert 'ABCDEF-raw-telegram-secret-7890' not in res.text
    data = json.loads(res.text)
    assert 'apps' in data and 'composio' in data and 'mcp' in data and 'channels' in data
    mcp_row = next(s for s in data['mcp'] if s['name'] == 'docs_mcp')
    assert mcp_row['header_names'] == ['Authorization']
    tg_row = next(c for c in data['channels']['items'] if c['kind'] == 'telegram')
    assert tg_row['configured'] is True
    assert tg_row['bot_hint'] == '…7890'

    # test_mcp_server on disabled server returns connected=False
    with _as(alice):
        test_res = (await manage_connections.run(action='test_mcp_server', server_id='docs_mcp')).outcome
    assert test_res.status == 'success'
    assert json.loads(test_res.text)['connected'] is False

    # test_app on connected catalog app
    gh_row = MCPServer(
        name='github',
        owner_id=uid,
        transport='http',
        url='https://api.githubcopilot.com/mcp/',
        catalog_id='github',
        auth_type='oauth',
        status='connected',
        account='alice-gh',
        enabled=True,
    )
    await gh_row.save()
    monkeypatch.setattr(app_setup, 'check_connection', AsyncMock(return_value={'ok': True, 'detail': 'Connected'}))
    with _as(alice):
        app_res = (await manage_connections.run(action='test_app', app_id='github')).outcome
    assert app_res.status == 'success'
    assert json.loads(app_res.text)['ok'] is True


async def test_connections_tier1_undo_round_trips(db):
    from cognitrix.models.chat_channel import ChatChannel
    from cognitrix.models.mcp_server import MCPServer

    alice = await _user('Alice', 'alice@example.com', role='member')
    uid = str(alice.id)
    emitted: list[dict] = []

    async def capture(ev: dict):
        emitted.append(ev)

    web_ctx = {'emit': capture, 'session_id': 'sess-pr14', 'origin': 'web'}

    # 1. set_app_options + execute_undo (+ stale drift detection)
    with _as(alice, web_ctx=web_ctx):
        res = (await manage_connections.run(action='set_app_options', app_id='gmail', options=['send'])).outcome
    assert res.status == 'success'
    assert res.undo is not None
    assert res.notices == [res.undo]
    assert json.loads(res.text)['options'] == ['send']
    assert any(e['action'] == 'refresh_store' and e['payload'] == {'stores': ['connected_apps']} for e in emitted)

    undo_res = await execute_undo(res.undo['undo_id'], user_id=uid)
    assert undo_res['status'] == 'undone'
    assert undo_res['refresh_stores'] == ['connected_apps']
    row = await MCPServer.find_one({'owner_id': uid, 'catalog_id': 'gmail'})
    assert row is not None and row.options == []

    # 2. update_mcp_server (Tier 1 non-endpoint/non-widening) + execute_undo + drift check
    srv = MCPServer(
        name='notes_mcp',
        owner_id=uid,
        transport='http',
        url='https://mcp.example.com',
        description='Initial desc',
        timeout=30,
        restart=True,
        enabled=True,
        access='',
    )
    await srv.save()
    saved_srv = await MCPServer.find_one({'owner_id': uid, 'name': 'notes_mcp'})

    emitted.clear()
    with _as(alice, web_ctx=web_ctx):
        upd = (await manage_connections.run(
            action='update_mcp_server',
            server_id=str(saved_srv.id),
            enabled=False,
            description='Paused',
            timeout=45,
            restart=False,
            access='ask',
        )).outcome
    assert upd.status == 'success'
    assert upd.undo is not None
    upd_data = json.loads(upd.text)
    assert upd_data['enabled'] is False
    assert upd_data['description'] == 'Paused'
    assert upd_data['timeout'] == 45
    assert upd_data['restart'] is False
    assert upd_data['access'] == 'ask'

    # Drift check: externally modify description -> execute_undo raises UndoStale
    await MCPServer.update_one({'id': saved_srv.id}, {'description': 'Manual edit'})
    with pytest.raises(UndoStale):
        await execute_undo(upd.undo['undo_id'], user_id=uid)

    # Forced undo restores original state
    forced = await execute_undo(upd.undo['undo_id'], user_id=uid, force=True)
    assert forced['status'] == 'undone'
    restored = await MCPServer.get(saved_srv.id)
    assert restored.enabled is True
    assert restored.description == 'Initial desc'
    assert restored.timeout == 30
    assert restored.restart is True
    assert (restored.access or '') == ''

    # Rename undo must refuse with UndoConflict if another visible server took the old name.
    with _as(alice, web_ctx=web_ctx):
        renamed_srv = (await manage_connections.run(
            action='update_mcp_server',
            server_id=str(saved_srv.id),
            name='notes_mcp_v2',
        )).outcome
    assert renamed_srv.status == 'success'
    assert renamed_srv.undo is not None

    collider = MCPServer(
        name='notes_mcp',
        owner_id=uid,
        transport='http',
        url='https://other.example.com',
        enabled=True,
    )
    await collider.save()

    with pytest.raises(UndoConflict):
        await execute_undo(renamed_srv.undo['undo_id'], user_id=uid)
    with pytest.raises(UndoConflict):
        await execute_undo(renamed_srv.undo['undo_id'], user_id=uid, force=True)

    still_renamed = await MCPServer.get(saved_srv.id)
    assert still_renamed is not None and still_renamed.name == 'notes_mcp_v2'

    # 3. update_channel_config + execute_undo
    ch = ChatChannel(
        user_id=uid,
        kind='telegram',
        bot_token='123456:tok',
        enabled=True,
        send_alerts=True,
        send_approvals=True,
    )
    await ch.save()
    emitted.clear()
    with _as(alice, web_ctx=web_ctx):
        ch_upd = (await manage_connections.run(
            action='update_channel_config',
            channel='telegram',
            enabled=False,
            send_alerts=False,
            send_approvals=False,
        )).outcome
    assert ch_upd.status == 'success'
    assert ch_upd.undo is not None
    assert any(e['action'] == 'refresh_store' and e['payload'] == {'stores': ['channels']} for e in emitted)

    ch_undo = await execute_undo(ch_upd.undo['undo_id'], user_id=uid)
    assert ch_undo['status'] == 'undone'
    assert ch_undo['refresh_stores'] == ['channels']
    ch_after = await ChatChannel.find_one({'user_id': uid, 'kind': 'telegram'})
    assert ch_after.enabled is True
    assert ch_after.send_alerts is True
    assert ch_after.send_approvals is True


async def test_channel_agent_change_undo_restores_session_and_detects_session_drift(db):
    from cognitrix.agents.base import Agent
    from cognitrix.app_control.undo import UndoStale, execute_undo
    from cognitrix.models.chat_channel import ChatChannel
    from cognitrix.providers.base import LLM

    alice = await _user('AliceChannel', 'alice-chan@example.com')
    uid = str(alice.id)
    ag1 = Agent(name='Agent One', owner_id=uid, llm=LLM(provider='ollama', model='llama3'), system_prompt='Test agent 1')
    await ag1.save()
    ag2 = Agent(name='Agent Two', owner_id=uid, llm=LLM(provider='ollama', model='llama3'), system_prompt='Test agent 2')
    await ag2.save()

    ch = ChatChannel(
        user_id=uid,
        kind='telegram',
        bot_token='123456:tok',
        enabled=True,
        agent_id=str(ag1.id),
        session_id='sess-original',
    )
    await ch.save()
    web_ctx = {'session_id': 'sess-ch-undo', 'origin': 'web'}

    # Non-agent update must not capture or clobber session_id even if session changes before undo.
    with _as(alice, web_ctx=web_ctx):
        alerts_upd = (await manage_connections.run(
            action='update_channel_config',
            channel='telegram',
            send_alerts=False,
        )).outcome
    assert alerts_upd.status == 'success'
    assert alerts_upd.undo is not None
    await ChatChannel.update_one({'id': ch.id}, {'session_id': 'sess-still-active'})
    alerts_undo = await execute_undo(alerts_upd.undo['undo_id'], user_id=uid)
    assert alerts_undo['status'] == 'undone'
    ch_mid = await ChatChannel.find_one({'user_id': uid, 'kind': 'telegram'})
    assert ch_mid.send_alerts is True
    assert ch_mid.session_id == 'sess-still-active'

    # Changing agent_id clears session_id; Undo before any new conversation restores both.
    with _as(alice, web_ctx=web_ctx):
        agent_upd = (await manage_connections.run(
            action='update_channel_config',
            channel='telegram',
            agent_id=str(ag2.id),
        )).outcome
    assert agent_upd.status == 'success'
    assert agent_upd.undo is not None
    ch_switched = await ChatChannel.find_one({'user_id': uid, 'kind': 'telegram'})
    assert ch_switched.agent_id == str(ag2.id)
    assert ch_switched.session_id == ''

    agent_undo = await execute_undo(agent_upd.undo['undo_id'], user_id=uid)
    assert agent_undo['status'] == 'undone'
    ch_restored = await ChatChannel.find_one({'user_id': uid, 'kind': 'telegram'})
    assert ch_restored.agent_id == str(ag1.id)
    assert ch_restored.session_id == 'sess-still-active'

    # If a new conversation starts after changing agent_id, Undo raises UndoStale instead of clobbering it.
    with _as(alice, web_ctx=web_ctx):
        agent_upd_2 = (await manage_connections.run(
            action='update_channel_config',
            channel='telegram',
            agent_id=str(ag2.id),
        )).outcome
    assert agent_upd_2.status == 'success'
    assert agent_upd_2.undo is not None
    await ChatChannel.update_one({'id': ch.id}, {'session_id': 'sess-new-conversation'})
    with pytest.raises(UndoStale):
        await execute_undo(agent_upd_2.undo['undo_id'], user_id=uid)
    ch_protected = await ChatChannel.find_one({'user_id': uid, 'kind': 'telegram'})
    assert ch_protected.agent_id == str(ag2.id)
    assert ch_protected.session_id == 'sess-new-conversation'


async def test_connections_tier2_admin_secret_guards_and_mutations(db, monkeypatch):
    from cognitrix.api.routes import mcp as mcp_routes
    from cognitrix.credentials import hint_for, seal_secret
    from cognitrix.models.chat_channel import ChatChannel
    from cognitrix.models.credential import Credential
    from cognitrix.models.mcp_server import MCPServer

    admin = await _user('Admin', 'admin@example.com', role='admin')
    member = await _user('Member', 'member@example.com', role='member')

    # Avoid real DNS lookups in _check_url during tests
    monkeypatch.setattr(mcp_routes, '_check_url', AsyncMock(side_effect=lambda url, **kw: url))
    monkeypatch.setattr(mcp_routes, '_pick_transport', AsyncMock(side_effect=lambda t, *a, **kw: 'http' if t == 'auto' else t))

    # Member CANNOT add stdio or shared MCP server
    with _as(member):
        stdio_denied = (await manage_connections.run(
            action='add_mcp_server',
            name='local_cmd',
            transport='stdio',
            command='echo',
            args=['hi'],
        )).outcome
        shared_denied = (await manage_connections.run(
            action='add_mcp_server',
            name='team_srv',
            transport='http',
            url='https://mcp.example.com',
            shared=True,
        )).outcome
    assert stdio_denied.status == 'denied'
    assert stdio_denied.error.code == 'admin_required'
    assert shared_denied.status == 'denied'
    assert shared_denied.error.code == 'admin_required'

    # Raw secret headers / env MUST be rejected without echoing secrets!
    with _as(admin):
        bad_hdr_shape = (await manage_connections.run(
            action='add_mcp_server',
            name='s1',
            transport='http',
            url='https://mcp.example.com',
            headers={'Authorization': 'Bearer sk-live-secret1234567890'},
        )).outcome
        bad_hdr_opaque = (await manage_connections.run(
            action='add_mcp_server',
            name='s2',
            transport='http',
            url='https://mcp.example.com',
            headers={'Authorization': 'Bearer opaque-raw-token-value'},
        )).outcome
        bad_env_opaque = (await manage_connections.run(
            action='add_mcp_server',
            name='s3',
            transport='stdio',
            command='echo',
            env={'OPENAI_API_KEY': 'raw-unprefixed-secret'},
        )).outcome
        bad_direct_token = (await manage_connections.run(
            action='update_channel_config',
            channel='telegram',
            bot_token='12345:raw-secret-bot',
        )).outcome

    for bad, leaked in (
        (bad_hdr_shape, 'sk-live-secret1234567890'),
        (bad_hdr_opaque, 'opaque-raw-token-value'),
        (bad_env_opaque, 'raw-unprefixed-secret'),
        (bad_direct_token, '12345:raw-secret-bot'),
    ):
        assert bad.status == 'denied'
        assert bad.error.code == 'secret_rejected'
        assert leaked not in bad.text

    # Admin CAN add stdio server with {{secret:name}} placeholder + remove it
    with _as(admin):
        added_stdio = (await manage_connections.run(
            action='add_mcp_server',
            name='admin_stdio',
            transport='stdio',
            command='python',
            args=['-V'],
            env={'API_TOKEN': '{{secret:my_api_token}}', 'LOG_LEVEL': 'info'},
            shared=True,
        )).outcome
    assert added_stdio.status == 'success'
    added_data = json.loads(added_stdio.text)
    assert added_data['transport'] == 'stdio'
    assert added_data['shared'] is True
    assert added_data['env_names'] == ['API_TOKEN', 'LOG_LEVEL']

    # update_mcp_server rejects raw secret headers too
    with _as(admin):
        upd_bad = (await manage_connections.run(
            action='update_mcp_server',
            server_id=added_data['id'],
            env={'GITHUB_TOKEN': 'opaque-secret-val'},
        )).outcome
    assert upd_bad.status == 'denied'
    assert 'opaque-secret-val' not in upd_bad.text

    # remove_mcp_server cleans it up
    with _as(admin):
        rem = (await manage_connections.run(action='remove_mcp_server', server_id=added_data['id'])).outcome
    assert rem.status == 'success'
    assert await MCPServer.get(added_data['id']) is None

    # relink_channel & disconnect_channel
    ch = ChatChannel(user_id=str(member.id), kind='telegram', bot_token='111:secret', chat_id='chat-1')
    await ch.save()
    with _as(member):
        relinked = (await manage_connections.run(action='relink_channel', channel='telegram')).outcome
        assert relinked.status == 'success'
        relink_data = json.loads(relinked.text)
        assert relink_data['linked'] is False
        assert relink_data['link_code']
        disc = (await manage_connections.run(action='disconnect_channel', channel='telegram')).outcome
        assert disc.status == 'success'
    assert await ChatChannel.find_one({'user_id': str(member.id), 'kind': 'telegram'}) is None

    # modify_credential_hosts updates hosts without returning secrets
    cred = Credential(
        owner_id=str(member.id),
        name='gh_token',
        kind='token',
        description='GitHub',
        allowed_hosts=['api.github.com'],
        secret=seal_secret({'value': 'ghp_supersecretvalue123456'}),
        hint=hint_for({'value': 'ghp_supersecretvalue123456'}),
    )
    await cred.save()
    with _as(member):
        cred_res = (await manage_connections.run(
            action='modify_credential_hosts',
            name='gh_token',
            hosts=['api.github.com', 'uploads.github.com'],
        )).outcome
    assert cred_res.status == 'success'
    assert 'ghp_supersecretvalue123456' not in cred_res.text
    cred_data = json.loads(cred_res.text)
    assert cred_data['allowed_hosts'] == ['api.github.com', 'uploads.github.com']


@pytest.mark.parametrize('widget_kind', [
    'oauth_connect',
    'app_token',
    'mcp_secret_headers',
    'channel_setup',
    'credential_vault',
    'paired_device_qr',
])
async def test_connections_tier3_summon_connect_widget(db, widget_kind):
    from cognitrix.models.mcp_server import MCPServer

    alice = await _user('Alice', 'alice@example.com', role='member')
    if widget_kind == 'channel_setup':
        kwargs = {'channel': 'telegram'}
    elif widget_kind == 'mcp_secret_headers':
        srv = MCPServer(
            owner_id=str(alice.id),
            name='demo-mcp',
            transport='http',
            url='https://example.com/mcp',
        )
        await srv.save()
        kwargs = {'server_id': str(srv.id)}
    else:
        kwargs = {'app_id': 'github'}
    with _as(alice):
        res = (await manage_connections.run(
            action='summon_connect_widget',
            kind=widget_kind,
            **kwargs,
        )).outcome
    assert res.status == 'success', res.text
    assert res.undo is None
    assert res.widget is not None
    assert res.widgets == [res.widget]
    assert res.widget['id'] == res.widget['widget_id']
    assert res.widget['kind'] == 'auth_secret_card'
    assert res.widget['tier'] == 3
    assert res.widget['data']['card_kind'] == widget_kind
    assert res.widget['data']['handoff_kind'] == widget_kind
    assert res.widget['data']['direct_to_server'] is True
    assert res.widget['data']['direct_only'] is True
    assert str(res.widget['data']['endpoint']).startswith('/api/v1/')
    assert '..' not in res.widget['data']['endpoint']
    assert '//' not in res.widget['data']['endpoint']
    if widget_kind == 'mcp_secret_headers':
        assert res.widget['data']['endpoint'] == f"/api/v1/mcp/servers/{kwargs['server_id']}"
        assert res.widget['data']['method'] == 'PATCH'
    assert isinstance(res.widget['data']['fields'], list)
    for field in res.widget['data']['fields']:
        assert {'name', 'label', 'type', 'required'} <= set(field)
    # Tier 3 never creates undo records
    assert await AppControlUndo.find({'user_id': str(alice.id)}) == []


async def test_connections_mcp_secret_headers_requires_existing_editable_server(db):
    from cognitrix.models.mcp_server import MCPServer

    alice = await _user('Alice', 'alice-mcp-h@example.com', role='member')
    bob = await _user('Bob', 'bob-mcp-h@example.com', role='member')
    shared_srv = MCPServer(
        owner_id=None,
        name='shared-mcp',
        transport='http',
        url='https://shared.example.com/mcp',
    )
    await shared_srv.save()

    with _as(alice):
        missing = (await manage_connections.run(
            action='summon_connect_widget',
            kind='mcp_secret_headers',
        )).outcome
        assert missing.status == 'error'
        assert missing.error.code == 'invalid_target'
        assert missing.widget is None

        unknown = (await manage_connections.run(
            action='summon_connect_widget',
            kind='mcp_secret_headers',
            server_id='nonexistent-srv',
        )).outcome
        assert unknown.status == 'error'
        assert unknown.error.code == 'not_found'
        assert unknown.widget is None

        # Non-admin cannot edit shared (owner_id=None) MCP server secret headers
        forbidden = (await manage_connections.run(
            action='summon_connect_widget',
            kind='mcp_secret_headers',
            server_id=str(shared_srv.id),
        )).outcome
        assert forbidden.status == 'denied'
        assert forbidden.error.code == 'forbidden'
        assert forbidden.widget is None

    with _as(bob):
        # Direct builder also refuses empty target instead of emitting PATCH /api/v1/mcp/servers
        with pytest.raises(ValueError, match='server_id'):
            connections_tool._build_connect_widget('mcp_secret_headers', target='')


@pytest.mark.parametrize(('channel_kind', 'expected_fields'), [
    ('telegram', ['bot_token']),
    ('discord', ['bot_token']),
    ('slack', ['bot_token', 'app_token']),
    ('teams', ['app_id', 'bot_token', 'tenant_id']),
    ('whatsapp', ['app_id', 'bot_token', 'app_secret']),
    ('sms', ['app_id', 'bot_token', 'phone_number']),
])
async def test_connections_channel_setup_widget_matches_channel_fields(db, channel_kind, expected_fields):
    alice = await _user('Alice', 'alice-ch@example.com', role='member')
    with _as(alice):
        res = (await manage_connections.run(
            action='summon_connect_widget',
            kind='channel_setup',
            channel=channel_kind,
        )).outcome
    assert res.status == 'success', res.text
    assert res.widget['data']['endpoint'] == f'/api/v1/channels/{channel_kind}'
    assert res.widget['data']['method'] == 'PUT'
    assert [f['name'] for f in res.widget['data']['fields']] == expected_fields
    assert all(f['required'] is True for f in res.widget['data']['fields'])


async def test_connections_channel_setup_rejects_unknown_channel(db):
    alice = await _user('Alice', 'alice-bad-ch@example.com', role='member')
    with _as(alice):
        res = (await manage_connections.run(
            action='summon_connect_widget',
            kind='channel_setup',
            channel='unknown_chat',
        )).outcome
    assert res.status == 'error'
    assert res.error.code == 'invalid_target'


@pytest.mark.parametrize('bad_target', [
    '../../admin/users',
    'foo/bar',
    'foo\\bar',
    'github\x00evil',
    'github\nadmin',
    '.',
    '..',
    'a' * 81,
    'has space',
])
async def test_connections_summon_connect_widget_rejects_target_traversal(db, bad_target):
    alice = await _user('Alice', 'alice-trav@example.com', role='member')
    with _as(alice):
        res = (await manage_connections.run(
            action='summon_connect_widget',
            kind='oauth_connect',
            app_id=bad_target,
        )).outcome
    assert res.status == 'error'
    assert res.error.code == 'invalid_target'
    assert res.widget is None
    assert res.widgets == []
    with pytest.raises(ValueError):
        connections_tool._build_connect_widget('oauth_connect', target=bad_target)


async def test_connections_update_channel_config_answer_others_tier2_no_undo(db):
    from cognitrix.models.chat_channel import ChatChannel

    alice = await _user('Alice', 'alice-ch-t2@example.com', role='member')
    uid = str(alice.id)
    ch = ChatChannel(
        user_id=uid,
        kind='slack',
        bot_token='xoxb-placeholder',
        app_token='xapp-placeholder',
        enabled=True,
        answer_others=False,
    )
    await ch.save()

    emitted: list[dict] = []

    async def capture(ev: dict):
        emitted.append(ev)

    web_ctx = {'emit': capture, 'session_id': 'sess-pr14', 'origin': 'web'}

    # Tier 2 escalation (answer_others=True) skips record_undo but still emits refresh_store
    with _as(alice, web_ctx=web_ctx):
        t2_res = (await manage_connections.run(
            action='update_channel_config',
            channel='slack',
            answer_others=True,
        )).outcome
    assert t2_res.status == 'success', t2_res.text
    assert t2_res.undo is None
    assert t2_res.notices == []
    assert json.loads(t2_res.text)['answer_others'] is True
    assert any(e['action'] == 'refresh_store' and e['payload'] == {'stores': ['channels']} for e in emitted)
    assert await AppControlUndo.find({'user_id': uid}) == []

    # Same via config dict
    emitted.clear()
    with _as(alice, web_ctx=web_ctx):
        t2_cfg_res = (await manage_connections.run(
            action='update_channel_config',
            channel='slack',
            config={'answer_others': True, 'send_alerts': False},
        )).outcome
    assert t2_cfg_res.status == 'success', t2_cfg_res.text
    assert t2_cfg_res.undo is None
    assert t2_cfg_res.notices == []
    assert any(e['action'] == 'refresh_store' and e['payload'] == {'stores': ['channels']} for e in emitted)
    assert await AppControlUndo.find({'user_id': uid}) == []

    # Tightening (answer_others=False) remains Tier 1 with undo
    with _as(alice, web_ctx=web_ctx):
        t1_res = (await manage_connections.run(
            action='update_channel_config',
            channel='slack',
            answer_others=False,
        )).outcome
    assert t1_res.status == 'success', t1_res.text
    assert t1_res.undo is not None
    assert len(t1_res.notices) == 1


# ============================================================================
# 3. Manage Skills: Tier 0, Secret Guard, Tier 1 + Undo, Tier 2 (+ Delete Restore)
# ============================================================================


async def test_skills_crud_undo_and_delete_restore_and_secret_rejection(db, monkeypatch):
    from cognitrix.skills import drafts, personal
    from cognitrix.skills.manager import get_skill_manager

    admin = await _user('Admin', 'admin@example.com', role='admin')
    member = await _user('Member', 'member@example.com', role='member')
    uid = str(member.id)

    body_v1 = (
        'Step 1: Fetch data using {{secret:my_api_key}}.\n'
        'Step 2: Summarize the results clearly in markdown bullet points.'
    )
    body_v2 = (
        'Step 1: Fetch data using {{secret:my_api_key}}.\n'
        'Step 2: Validate schema and output a concise executive table.'
    )

    # Raw secret in skill content is rejected without echoing!
    with _as(member):
        bad_skill = (await manage_skills.run(
            action='create_skill',
            name='bad-secret-skill',
            description='Tries to embed a raw key',
            body='Use key sk-live-secret9876543210 to authenticate with the upstream service.',
        )).outcome
    assert bad_skill.status == 'denied'
    assert bad_skill.error.code == 'secret_rejected'
    assert 'sk-live-secret9876543210' not in bad_skill.text

    # Tier 1 create_skill -> undo deletes it!
    with _as(member):
        created = (await manage_skills.run(
            action='create_skill',
            name='weekly-digest',
            description='Build a weekly digest',
            body=body_v1,
        )).outcome
    assert created.status == 'success'
    assert created.undo is not None
    assert await personal.get(uid, 'weekly-digest') is not None

    create_undo = await execute_undo(created.undo['undo_id'], user_id=uid)
    assert create_undo['status'] == 'undone'
    assert create_undo['refresh_stores'] == ['skills']
    assert await personal.get(uid, 'weekly-digest') is None

    # Create again -> list_skills -> read_skill -> edit_skill -> undo edit
    with _as(member):
        created2 = (await manage_skills.run(
            action='create_skill',
            name='weekly-digest',
            description='Build a weekly digest',
            body=body_v1,
        )).outcome
        listed = (await manage_skills.run(action='list_skills')).outcome
        read = (await manage_skills.run(action='read_skill', name='weekly-digest')).outcome
        edited = (await manage_skills.run(
            action='edit_skill',
            name='weekly-digest',
            description='Build a sharp weekly digest',
            body=body_v2,
        )).outcome
    assert listed.status == 'success'
    assert any(s['name'] == 'weekly-digest' for s in json.loads(listed.text)['personal'])
    assert read.status == 'success'
    assert json.loads(read.text)['body'] == body_v1
    assert edited.status == 'success'
    assert edited.undo is not None
    assert (await personal.get(uid, 'weekly-digest')).body == body_v2

    edit_undo = await execute_undo(edited.undo['undo_id'], user_id=uid)
    assert edit_undo['status'] == 'undone'
    restored_after_edit = await personal.get(uid, 'weekly-digest')
    assert restored_after_edit.body == body_v1
    assert restored_after_edit.description == 'Build a weekly digest'

    # Tier 2 delete_skill -> restorable via execute_undo!
    with _as(member):
        deleted = (await manage_skills.run(action='delete_skill', name='weekly-digest')).outcome
    assert deleted.status == 'success'
    assert deleted.undo is not None
    assert await personal.get(uid, 'weekly-digest') is None

    del_undo = await execute_undo(deleted.undo['undo_id'], user_id=uid)
    assert del_undo['status'] == 'undone'
    recreated = await personal.get(uid, 'weekly-digest')
    assert recreated is not None
    assert recreated.body == body_v1
    assert recreated.description == 'Build a weekly digest'

    # Rename undo must report UndoConflict (not duplicate names) if the original name was reused.
    from cognitrix.app_control.undo import UndoConflict

    alpha = await personal.create(uid, 'alpha-skill', 'Alpha desc', body_v1)
    with _as(member):
        renamed = (await manage_skills.run(
            action='edit_skill',
            skill_id=str(alpha.id),
            name='beta-skill',
        )).outcome
    assert renamed.status == 'success'
    assert renamed.undo is not None
    replacement_alpha = await personal.create(uid, 'alpha-skill', 'Replacement alpha', body_v2)

    with pytest.raises(UndoConflict):
        await execute_undo(renamed.undo['undo_id'], user_id=uid)
    with pytest.raises(UndoConflict):
        await execute_undo(renamed.undo['undo_id'], user_id=uid, force=True)

    own_skills = await personal.skills_of(uid)
    assert [s.id for s in own_skills if s.name == 'alpha-skill'] == [replacement_alpha.id]
    assert [s.id for s in own_skills if s.name == 'beta-skill'] == [alpha.id]

    # Delete undo detects drift (UndoStale) and still rejects force-restore with UndoConflict
    # when a new skill took the deleted name.
    gamma = await personal.create(uid, 'gamma-skill', 'Gamma desc', body_v1)
    with _as(member):
        del_gamma = (await manage_skills.run(action='delete_skill', name='gamma-skill')).outcome
    assert del_gamma.status == 'success'
    assert del_gamma.undo is not None
    replacement_gamma = await personal.create(uid, 'gamma-skill', 'New gamma', body_v2)

    from cognitrix.app_control.undo import UndoStale

    with pytest.raises(UndoStale):
        await execute_undo(del_gamma.undo['undo_id'], user_id=uid)
    with pytest.raises(UndoConflict):
        await execute_undo(del_gamma.undo['undo_id'], user_id=uid, force=True)
    assert [s.id for s in await personal.skills_of(uid) if s.name == 'gamma-skill'] == [replacement_gamma.id]

    # Tier 2 share_skill: denied for member, allowed for admin
    with _as(member):
        share_denied = (await manage_skills.run(action='share_skill', name='weekly-digest')).outcome
    assert share_denied.status == 'denied'
    assert share_denied.error.code == 'admin_required'

    admin_skill = await personal.create(str(admin.id), 'admin-playbook', 'Admin runbook', body_v1)
    monkeypatch.setattr(
        get_skill_manager(),
        'create_skill',
        AsyncMock(return_value=SimpleNamespace(name='admin-playbook')),
    )
    with _as(admin):
        shared_ok = (await manage_skills.run(action='share_skill', skill_id=str(admin_skill.id))).outcome
    assert shared_ok.status == 'success'
    assert json.loads(shared_ok.text)['status'] == 'shared'

    # Tier 2 approve_skill_draft & reject_skill_draft
    d1 = await drafts.create_draft(uid, 'draft-one', 'First draft', body_v1)
    d2 = await drafts.create_draft(uid, 'draft-two', 'Second draft', body_v1)
    with _as(member):
        # Member cannot approve with everyone=True
        denied_everyone = (await manage_skills.run(
            action='approve_skill_draft', draft_id=str(d1.id), everyone=True,
        )).outcome
        assert denied_everyone.status == 'denied'
        assert denied_everyone.error.code == 'admin_required'

        # Member can approve personal draft and reject another
        approved = (await manage_skills.run(action='approve_skill_draft', draft_id=str(d1.id))).outcome
        rejected = (await manage_skills.run(action='reject_skill_draft', draft_id=str(d2.id))).outcome
    assert approved.status == 'success'
    assert await personal.get(uid, 'draft-one') is not None
    assert rejected.status == 'success'
    assert json.loads(rejected.text)['status'] == 'rejected'


async def test_skills_standing_configure_undo_and_triggers(db, monkeypatch):
    from cognitrix.agents import Agent
    from cognitrix.api.routes import tasks as tasks_routes
    from cognitrix.providers.base import LLM
    from cognitrix.tasks import standing

    alice = await _user('Alice', 'alice@example.com', role='member')
    uid = str(alice.id)
    agent = Agent(
        name='Main Assistant',
        system_prompt='You are a helpful assistant.',
        owner_id=uid,
        llm=LLM(provider='ollama', model='llama3'),
        automation={'main_assistant': True},
    )
    await agent.save()
    saved_agent = await Agent.find_one({'owner_id': uid, 'name': 'Main Assistant'})

    with _as(alice):
        st0 = (await manage_skills.run(action='get_standing', agent_id=str(saved_agent.id))).outcome
        assert st0.status == 'success'
        assert json.loads(st0.text)['enabled'] is False

        cfg = (await manage_skills.run(
            action='configure_standing',
            agent_id=str(saved_agent.id),
            enabled=True,
            every_minutes=60,
            brief={'keep_true': 'Inbox stays tidy', 'sources': 'Gmail', 'tell_me': 'Urgent bills', 'not_yet': 'Sending'},
            offers=True,
            primary=True,
            notes='Watch receipts carefully',
        )).outcome
    assert cfg.status == 'success'
    assert cfg.undo is not None
    cfg_data = json.loads(cfg.text)
    assert cfg_data['enabled'] is True
    assert cfg_data['every_minutes'] == 60
    assert cfg_data['notes'] == 'Watch receipts carefully'

    # trigger_checkin & trigger_brief
    fake_run = SimpleNamespace(id='run-123', status='queued')
    monkeypatch.setattr(tasks_routes, '_enqueue_task_start', AsyncMock(return_value=fake_run))
    with _as(alice):
        chk = (await manage_skills.run(action='trigger_checkin', agent_id=str(saved_agent.id))).outcome
        brf = (await manage_skills.run(action='trigger_brief')).outcome
    assert chk.status == 'success' and json.loads(chk.text)['run_id'] == 'run-123'
    assert brf.status == 'success' and json.loads(brf.text)['run_id'] == 'run-123'

    # Undo standing configuration restores original disabled state
    st_undo = await execute_undo(cfg.undo['undo_id'], user_id=uid)
    assert st_undo['status'] == 'undone'
    assert st_undo['refresh_stores'] == ['agents', 'tasks']
    reloaded = await Agent.get(saved_agent.id)
    assert standing.settings_of(reloaded)['enabled'] is False


async def test_configure_standing_undo_restores_displaced_primary_and_detects_drift(db):
    from cognitrix.app_control.undo import UndoStale
    from cognitrix.models.agent import Agent
    from cognitrix.providers.base import LLM
    from cognitrix.tasks import standing

    alice = await _user('Alice', 'alice-primary@example.com', role='member')
    uid = str(alice.id)
    agent_a = Agent(
        name='Assistant A',
        system_prompt='Help A',
        llm=LLM(provider='ollama', model='llama3'),
        owner_id=uid,
        automation={'standing': {'enabled': False, 'primary': True, 'brief': {}, 'every_minutes': 60, 'offers': False, 'acts': False}},
    )
    agent_b = Agent(
        name='Assistant B',
        system_prompt='Help B',
        llm=LLM(provider='ollama', model='llama3'),
        owner_id=uid,
        automation={'standing': {'enabled': False, 'primary': False, 'brief': {}, 'every_minutes': 60, 'offers': False, 'acts': False}},
    )
    await agent_a.save()
    await agent_b.save()

    with _as(alice):
        cfg = (await manage_skills.run(
            action='configure_standing',
            agent_id=str(agent_b.id),
            primary=True,
        )).outcome
    assert cfg.status == 'success', cfg.text
    assert cfg.undo is not None

    a_after = await Agent.get(agent_a.id)
    b_after = await Agent.get(agent_b.id)
    assert standing.settings_of(a_after)['primary'] is False
    assert standing.settings_of(b_after)['primary'] is True

    # Manually flipping A's primary flag triggers stale-undo drift detection
    a_drift = standing.settings_of(a_after)
    a_drift['primary'] = True
    await standing.save_settings(a_after, a_drift)
    with pytest.raises(UndoStale):
        await execute_undo(cfg.undo['undo_id'], user_id=uid)

    # Restore A back to False so non-force undo succeeds and restores A as primary, B as non-primary
    a_drift['primary'] = False
    await standing.save_settings(a_after, a_drift)
    undone = await execute_undo(cfg.undo['undo_id'], user_id=uid)
    assert undone['status'] == 'undone'
    assert standing.settings_of(await Agent.get(agent_a.id))['primary'] is True
    assert standing.settings_of(await Agent.get(agent_b.id))['primary'] is False


# ============================================================================
# 4. Manage System: Tier 0, Audit Scoping, Tier 1 (+ Undo), Tier 2, Tier 3
# ============================================================================


async def test_system_audit_log_member_vs_admin_scoping(db):
    from cognitrix import audit

    admin = await _user('Admin', 'admin@example.com', role='admin')
    alice = await _user('Alice', 'alice@example.com', role='member')
    bob = await _user('Bob', 'bob@example.com', role='member')

    await audit.add('settings', 'Alice changed setting', user_id=str(alice.id), actor='alice@example.com', outcome='ok')
    await audit.add('settings', 'Bob changed setting', user_id=str(bob.id), actor='bob@example.com', outcome='ok')

    # Member sees OWN rows ONLY — even when passing person=bob.id or person=''
    with _as(alice):
        own_default = (await manage_system.run(action='query_audit_log')).outcome
        attempt_other = (await manage_system.run(action='query_audit_log', person=str(bob.id))).outcome

    for res in (own_default, attempt_other):
        assert res.status == 'success'
        payload = json.loads(res.text)
        assert payload['admin'] is False
        assert 'people' not in payload
        actions = [e['action'] for e in payload['events']]
        assert 'Alice changed setting' in actions
        assert 'Bob changed setting' not in actions

    # Admin sees ALL rows and can filter by person=bob.id
    with _as(admin):
        all_res = (await manage_system.run(action='query_audit_log')).outcome
        bob_only = (await manage_system.run(action='query_audit_log', person=str(bob.id))).outcome

    all_data = json.loads(all_res.text)
    assert all_data['admin'] is True
    assert 'people' in all_data
    all_actions = [e['action'] for e in all_data['events']]
    assert 'Alice changed setting' in all_actions
    assert 'Bob changed setting' in all_actions

    bob_actions = [e['action'] for e in json.loads(bob_only.text)['events']]
    assert 'Bob changed setting' in bob_actions
    assert 'Alice changed setting' not in bob_actions


async def test_system_tier0_and_tier1_health_nightly_and_arena_vote_undo(db, monkeypatch):
    from cognitrix import health
    from cognitrix.arena import service as arena_service
    from cognitrix.arena.models import ArenaMatch

    alice = await _user('Alice', 'alice@example.com', role='member')
    uid = str(alice.id)

    # Tier 0 reads
    monkeypatch.setattr(health, 'checks_for', AsyncMock(return_value=[]))
    with _as(alice):
        info = (await manage_system.run(action='system_info')).outcome
        hstat = (await manage_system.run(action='health_status')).outcome
        hrun = (await manage_system.run(action='health_run', full=False)).outcome
    assert info.status == 'success' and 'version' in json.loads(info.text)
    assert hstat.status == 'success' and json.loads(hstat.text)['nightly'] is False
    assert hrun.status == 'success'

    # Tier 1 health_nightly + execute_undo
    with _as(alice):
        hn = (await manage_system.run(action='health_nightly', enabled=True)).outcome
    assert hn.status == 'success'
    assert hn.undo is not None
    assert health.saved(uid)['nightly'] is True

    hn_undo = await execute_undo(hn.undo['undo_id'], user_id=uid)
    assert hn_undo['status'] == 'undone'
    assert health.saved(uid)['nightly'] is False

    # Tier 1 arena_vote + execute_undo (plus arena_list & arena_get)
    match = ArenaMatch(
        id='match-1',
        user_id=uid,
        title='Compare models',
        kind='chat',
        blind=False,
        status='ready',
        contenders=json.dumps([
            {'label': 'A', 'agent_id': 'a1', 'agent_name': 'A1', 'provider': 'openai', 'model': 'gpt-4o'},
            {'label': 'B', 'agent_id': 'a2', 'agent_name': 'A2', 'provider': 'anthropic', 'model': 'claude'},
        ]),
        rounds=json.dumps([{
            'prompt': 'Hello',
            'finished': '2026-12-25T10:00:00',
            'vote': '',
            'replies': {
                'A': {'status': 'done', 'reply': 'Hi from A'},
                'B': {'status': 'done', 'reply': 'Hi from B'},
            },
        }]),
        created='2026-12-25T10:00:00',
        updated='2026-12-25T10:00:00',
    )
    await match.save()

    with _as(alice):
        alist = (await manage_system.run(action='arena_list')).outcome
        aget = (await manage_system.run(action='arena_get', match_id='match-1')).outcome
        avote = (await manage_system.run(action='arena_vote', match_id='match-1', round_index=0, choice='A')).outcome
    assert alist.status == 'success' and len(json.loads(alist.text)['matches']) == 1
    assert aget.status == 'success' and json.loads(aget.text)['id'] == 'match-1'
    assert avote.status == 'success' and avote.undo is not None
    assert (await arena_service.get_match(uid, 'match-1')).round_list()[0]['vote'] == 'A'

    vote_undo = await execute_undo(avote.undo['undo_id'], user_id=uid)
    assert vote_undo['status'] == 'undone'
    assert (await arena_service.get_match(uid, 'match-1')).round_list()[0]['vote'] == ''


async def test_system_tailscale_admin_secret_guards_devices_and_tier3_widgets(db, monkeypatch):
    from cognitrix import app_settings
    from cognitrix.models.paired_device import PairedDevice
    from cognitrix.models.sign_in import SignIn
    from cognitrix.tailscale import service as ts_service

    admin = await _user('Admin', 'admin@example.com', role='admin')
    member = await _user('Member', 'member@example.com', role='member')

    fake_snap = {
        'enabled': False,
        'mode': 'system',
        'state': 'stopped',
        'login_url': 'https://login.tailscale.com/a/secret-admin-url',
        'private': {'active': False, 'needs_url': 'https://admin-only', 'detail': 'internal'},
        'public': {'active': False, 'needs_url': 'https://admin-only', 'detail': 'internal'},
    }
    monkeypatch.setattr(ts_service, 'snapshot', lambda: dict(fake_snap))
    monkeypatch.setattr(ts_service, 'reconcile', lambda: dict(fake_snap))
    monkeypatch.setattr(ts_service, 'check', lambda: {'private': {'ok': True, 'detail': ''}})

    # tailscale_status masks admin URLs for member; tailscale_check & tailscale_configure are Admin-only
    with _as(member):
        m_status = (await manage_system.run(action='tailscale_status')).outcome
        m_check = (await manage_system.run(action='tailscale_check')).outcome
        m_cfg = (await manage_system.run(action='tailscale_configure', hostname='mybox')).outcome
        m_ts_wgt = (await manage_system.run(action='summon_tailscale_auth_widget')).outcome
    assert m_status.status == 'success'
    ms_data = json.loads(m_status.text)
    assert ms_data['can_edit'] is False
    assert ms_data['login_url'] == ''
    assert m_check.status == 'denied' and m_check.error.code == 'admin_required'
    assert m_cfg.status == 'denied' and m_cfg.error.code == 'admin_required'
    assert m_ts_wgt.status == 'denied' and m_ts_wgt.error.code == 'admin_required'

    # Admin: tailscale_configure rejects oauth_secret and auth_key (top-level AND via config) without echoing
    with _as(admin):
        bad_oauth = (await manage_system.run(
            action='tailscale_configure',
            oauth_secret='tskey-client-secret-raw-123',
        )).outcome
        bad_auth = (await manage_system.run(
            action='tailscale_configure',
            auth_key='tskey-auth-raw-456',
        )).outcome
        bad_cfg_secret = (await manage_system.run(
            action='tailscale_configure',
            config={'oauth_secret': 'tskey-nested-789'},
        )).outcome
    for bad, leaked in (
        (bad_oauth, 'tskey-client-secret-raw-123'),
        (bad_auth, 'tskey-auth-raw-456'),
        (bad_cfg_secret, 'tskey-nested-789'),
    ):
        assert bad.status == 'denied'
        assert bad.error.code == 'secret_rejected'
        assert leaked not in bad.text

    # Admin: tailscale_check & non-secret tailscale_configure succeed
    saved_vals: dict = {}
    monkeypatch.setattr(app_settings, 'set_many', lambda vals: saved_vals.update(vals))
    with _as(admin):
        chk_ok = (await manage_system.run(action='tailscale_check')).outcome
        cfg_ok = (await manage_system.run(
            action='tailscale_configure',
            hostname='cognitrix-box',
            signin=True,
            devices='admins',
        )).outcome
    assert chk_ok.status == 'success'
    assert cfg_ok.status == 'success'
    assert saved_vals['COGNITRIX_TAILSCALE_HOSTNAME'] == 'cognitrix-box'
    assert saved_vals['COGNITRIX_TAILSCALE_SIGNIN'] is True
    assert saved_vals['COGNITRIX_TAILSCALE_DEVICES'] == 'admins'

    # Tier 2: revoke_device_session & unpair_device (owner-scoped)
    sess_row = SignIn(sid='sid-alice-1', user_id=str(member.id), name='Chrome on Linux')
    await sess_row.save()
    other_sess = SignIn(sid='sid-admin-1', user_id=str(admin.id), name='Safari on macOS')
    await other_sess.save()

    with _as(member):
        foreign_revoke = (await manage_system.run(action='revoke_device_session', session_id='sid-admin-1')).outcome
        own_revoke = (await manage_system.run(action='revoke_device_session', session_id='sid-alice-1')).outcome
    assert foreign_revoke.status == 'error' and foreign_revoke.error.code == 'not_found'
    assert own_revoke.status == 'success' and json.loads(own_revoke.text)['revoked'] is True
    assert (await SignIn.find_one({'sid': 'sid-alice-1'})).ended_at != ''

    dev = PairedDevice(
        id='dev-browser-1',
        user_id=str(member.id),
        name='My Chrome',
        client='browser',
        token_hash='h' * 64,
    )
    await dev.save()
    with _as(member):
        unpaired = (await manage_system.run(action='unpair_device', device_id='dev-browser-1')).outcome
    assert unpaired.status == 'success' and json.loads(unpaired.text)['unpaired'] is True
    assert await PairedDevice.get('dev-browser-1') is None

    # Tier 3: summon_tailscale_auth_widget (admin), tailscale_oauth (admin), summon_pair_device_widget, summon_system_widget
    with _as(admin):
        ts_wgt = (await manage_system.run(action='summon_tailscale_auth_widget')).outcome
        ts_wgt2 = (await manage_system.run(action='summon_system_widget', kind='tailscale_auth')).outcome
        ts_oauth = (await manage_system.run(action='summon_system_widget', kind='tailscale_oauth')).outcome
        ts_oauth2 = (await manage_system.run(action='summon_tailscale_auth_widget', kind='tailscale_oauth')).outcome
    with _as(member):
        pair_wgt = (await manage_system.run(action='summon_pair_device_widget')).outcome
        pair_wgt2 = (await manage_system.run(action='summon_system_widget', kind='pair_new_device')).outcome

    for w_res, expected_kind in (
        (ts_wgt, 'tailscale_auth'),
        (ts_wgt2, 'tailscale_auth'),
        (ts_oauth, 'tailscale_oauth'),
        (ts_oauth2, 'tailscale_oauth'),
        (pair_wgt, 'pair_new_device'),
        (pair_wgt2, 'pair_new_device'),
    ):
        assert w_res.status == 'success'
        assert w_res.undo is None
        assert w_res.widget['id'] == w_res.widget['widget_id']
        assert w_res.widget['kind'] == 'auth_secret_card'
        assert w_res.widget['tier'] == 3
        assert w_res.widget['data']['card_kind'] == expected_kind
        assert w_res.widget['data']['handoff_kind'] == expected_kind
        assert w_res.widget['data']['direct_to_server'] is True
        assert w_res.widget['data']['direct_only'] is True
        assert isinstance(w_res.widget['data']['fields'], list)

    # Verify Tailscale auth_key and OAuth client secrets map to their real backend endpoints
    assert ts_wgt.widget['data']['endpoint'] == '/api/v1/tailscale/connect'
    assert ts_wgt.widget['data']['method'] == 'POST'
    assert [f['name'] for f in ts_wgt.widget['data']['fields']] == ['auth_key']

    assert ts_oauth.widget['data']['endpoint'] == '/api/v1/tailscale'
    assert ts_oauth.widget['data']['method'] == 'PUT'
    assert [f['name'] for f in ts_oauth.widget['data']['fields']] == ['oauth_id', 'oauth_secret']


# ============================================================================
# 5. Caller-Origin Denials Across All 3 Tools
# ============================================================================


async def test_caller_origin_denials_across_connections_skills_and_system(db, monkeypatch):
    from cognitrix import health
    from cognitrix.safety import permissions
    from cognitrix.swarms.tool_sets import Scope, worker_scope
    from cognitrix.tasks.approvals import task_turn_ctx

    alice = await _user('Alice', 'alice@example.com', role='admin')
    monkeypatch.setattr(health, 'checks_for', AsyncMock(return_value=[]))

    # 1. External channel origin denied on all 3 tools
    for tool_obj, kwargs in (
        (manage_connections, {'action': 'list_connections'}),
        (manage_skills, {'action': 'list_skills'}),
        (manage_system, {'action': 'system_info'}),
    ):
        with _as(alice, web_ctx={'origin': 'channel:telegram', 'session_id': 'sess-pr14'}):
            res = (await tool_obj.run(**kwargs)).outcome
        assert res.status == 'denied'
        assert res.error.code == 'origin_denied'

    # 2. API key denied on all 3 tools
    for tool_obj, kwargs in (
        (manage_connections, {'action': 'list_connections'}),
        (manage_skills, {'action': 'list_skills'}),
        (manage_system, {'action': 'system_info'}),
    ):
        with _as(alice, api_key_id='key-99'):
            res = (await tool_obj.run(**kwargs)).outcome
        assert res.status == 'denied'
        assert res.error.code == 'origin_denied'

    # 3. Swarm worker scope denied on all 3 tools
    w_tok = worker_scope.set(Scope(frozenset({'read'}), ()))
    try:
        for tool_obj, kwargs in (
            (manage_connections, {'action': 'list_connections'}),
            (manage_skills, {'action': 'list_skills'}),
            (manage_system, {'action': 'system_info'}),
        ):
            with _as(alice):
                res = (await tool_obj.run(**kwargs)).outcome
            assert res.status == 'denied'
            assert res.error.code == 'origin_denied'
    finally:
        worker_scope.reset(w_tok)

    # 4. Guest run denied on all 3 tools
    g_tok = permissions.guest_run.set(True)
    try:
        with _as(alice):
            res = (await manage_skills.run(action='list_skills')).outcome
        assert res.status == 'denied'
        assert res.error.code == 'origin_denied'
    finally:
        permissions.guest_run.reset(g_tok)

    # 5. Incognito chat allows Tier 0 read, denies Tier 1 write
    with _as(alice, web_ctx={'incognito': True, 'session_id': 'sess-pr14'}):
        incog_read = (await manage_skills.run(action='list_skills')).outcome
        incog_write = (await manage_skills.run(
            action='create_skill',
            name='incog-test',
            description='Should be denied',
            body='A' * 60,
        )).outcome
    assert incog_read.status == 'success'
    assert incog_write.status == 'denied'
    assert incog_write.error.code == 'origin_denied'

    # 6. Background task turn allows ONLY strict Tier 0 reads, denies writes & disallowed reads
    t_tok = task_turn_ctx.set({'run_id': 'run-1', 'user_id': str(alice.id)})
    try:
        with _as(alice, run_id='run-1'):
            # Allowed on task turns
            assert (await manage_skills.run(action='list_skills')).outcome.status == 'success'
            assert (await manage_system.run(action='system_info')).outcome.status == 'success'
            assert (await manage_system.run(action='health_status')).outcome.status == 'success'
            assert (await manage_system.run(action='health_run', full=False)).outcome.status == 'success'

            # Denied on task turns
            for tool_obj, kwargs in (
                (manage_skills, {'action': 'create_skill', 'name': 'x', 'description': 'd', 'body': 'b' * 60}),
                (manage_system, {'action': 'health_run', 'full': True}),
                (manage_system, {'action': 'health_nightly', 'enabled': True}),
                (manage_system, {'action': 'query_audit_log'}),
                (manage_system, {'action': 'tailscale_status'}),
                (manage_connections, {'action': 'set_app_options', 'app_id': 'gmail', 'options': ['send']}),
                (manage_connections, {'action': 'summon_connect_widget', 'kind': 'oauth_connect'}),
            ):
                denied = (await tool_obj.run(**kwargs)).outcome
                assert denied.status == 'denied', f'{tool_obj.name} {kwargs} should be denied on task turn'
                assert denied.error.code == 'origin_denied'
    finally:
        task_turn_ctx.reset(t_tok)


async def test_remaining_actions_channel_test_disconnect_app_mcp_widen_and_arena_lifecycle(db, monkeypatch):
    from cognitrix.arena import service as arena_service
    from cognitrix.arena.models import ArenaMatch
    from cognitrix.channels import service as channel_service
    from cognitrix.mcp import oauth
    from cognitrix.models.chat_channel import ChatChannel
    from cognitrix.models.mcp_server import MCPServer

    alice = await _user('Alice', 'alice@example.com', role='admin')
    uid = str(alice.id)

    # test_channel with mocked connected channel service
    ch = ChatChannel(user_id=uid, kind='telegram', bot_token='123:tok', chat_id='c1', enabled=True)
    await ch.save()
    sent: list[tuple] = []
    fake_svc = SimpleNamespace(
        is_connected=lambda cid: True,
        send=AsyncMock(side_effect=lambda row, cid, msg: sent.append((cid, msg))),
    )
    monkeypatch.setattr(channel_service, 'get_service', lambda: fake_svc)
    with _as(alice):
        tc = (await manage_connections.run(action='test_channel', channel='telegram')).outcome
    assert tc.status == 'success'
    assert json.loads(tc.text)['status'] == 'sent'
    assert len(sent) == 1

    # disconnect_app on catalog app
    gh = MCPServer(
        name='github', owner_id=uid, transport='http', url='https://api.githubcopilot.com/mcp/',
        catalog_id='github', auth_type='oauth', status='connected', account='alice', enabled=True,
    )
    await gh.save()
    monkeypatch.setattr(oauth, 'sign_out', AsyncMock())
    with _as(alice):
        da = (await manage_connections.run(action='disconnect_app', app_id='github')).outcome
    assert da.status == 'success'
    assert json.loads(da.text)['disconnected'] is True
    gh_after = await MCPServer.find_one({'owner_id': uid, 'catalog_id': 'github'})
    assert (gh_after.status or '') == ''

    # update_mcp_server widening access='allow' (Tier 2 -> no Tier 1 undo record)
    srv = MCPServer(name='s_widen', owner_id=uid, transport='http', url='https://mcp.example.com', enabled=True)
    await srv.save()
    saved_srv = await MCPServer.find_one({'owner_id': uid, 'name': 's_widen'})
    with _as(alice):
        widened = (await manage_connections.run(
            action='update_mcp_server', server_id=str(saved_srv.id), access='allow',
        )).outcome
    assert widened.status == 'success'
    assert widened.undo is None
    assert json.loads(widened.text)['access'] == 'allow'

    # Arena options + start/follow_up/judge/stop lifecycle
    match = ArenaMatch(
        id='match-life',
        user_id=uid,
        title='Lifecycle',
        kind='chat',
        blind=False,
        status='ready',
        contenders=json.dumps([
            {'label': 'A', 'agent_id': 'a1', 'agent_name': 'A1', 'provider': 'openai', 'model': 'gpt-4o'},
        ]),
        rounds=json.dumps([{
            'prompt': 'Start',
            'finished': '2026-12-25T10:00:00',
            'vote': '',
            'replies': {'A': {'status': 'done', 'reply': 'Done'}},
        }]),
        created='2026-12-25T10:00:00',
        updated='2026-12-25T10:00:00',
    )
    await match.save()

    monkeypatch.setattr(arena_service, 'start_match', AsyncMock(return_value=match))
    monkeypatch.setattr(arena_service, 'follow_up', AsyncMock(return_value=match))
    monkeypatch.setattr(arena_service, 'request_judge', AsyncMock(return_value=match))
    monkeypatch.setattr(arena_service, 'stop', AsyncMock(return_value=match))

    with _as(alice):
        opts = (await manage_system.run(action='arena_options')).outcome
        started = (await manage_system.run(
            action='arena_start', kind='chat', prompt='Hello', contenders=[{'model': 'openai/gpt-4o'}],
        )).outcome
        fu = (await manage_system.run(action='arena_follow_up', match_id='match-life', text='More')).outcome
        jg = (await manage_system.run(action='arena_judge', match_id='match-life', round_index=0)).outcome
        st = (await manage_system.run(action='arena_stop', match_id='match-life')).outcome

    assert opts.status == 'success' and 'categories' in json.loads(opts.text)
    assert started.status == 'success' and json.loads(started.text)['id'] == 'match-life'
    assert fu.status == 'success'
    assert jg.status == 'success'
    assert st.status == 'success'

