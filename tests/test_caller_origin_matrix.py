"""Tests for the app_control caller-origin allow/deny matrix, admin checks, and tool stripping."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from cognitrix.app_control.guard import (
    APP_CONTROL_TOOL_NAMES,
    require_admin,
    require_own_turn,
    strip_disallowed_app_control_tools,
)
from cognitrix.safety import approval_gate, permissions
from cognitrix.sessions.base import live_session
from cognitrix.swarms.tool_sets import Scope, worker_scope
from cognitrix.tasks.approvals import task_turn_ctx
from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context


def _tool(name: str, category: str = 'app_control'):
    return SimpleNamespace(name=name, category=category)


@pytest.fixture
def owner_ctx():
    tok = set_execution_context(ToolExecutionContext(user_id='u1', session_id='s1'))
    web_tok = approval_gate.web_turn_ctx.set({'user_key': 'u1', 'session_id': 's1'})
    try:
        yield
    finally:
        approval_gate.web_turn_ctx.reset(web_tok)
        reset_execution_context(tok)


class TestCallerOriginMatrix:
    """Verify every row of the Option A Caller-Origin Allow/Deny Matrix."""

    def test_owner_web_turn_allowed_for_reads_and_writes(self, owner_ctx):
        assert require_own_turn('get_settings', tool_name='manage_settings', read_only=True, interface='web') is None
        assert require_own_turn('set_language', tool_name='manage_settings', read_only=False, interface='web') is None
        assert require_own_turn('open_stage', tool_name='manage_app_ui', read_only=False, interface='web') is None

    def test_incognito_allows_reads_but_denies_writes(self):
        tok = set_execution_context(ToolExecutionContext(user_id='u1', session_id='s1'))
        web_tok = approval_gate.web_turn_ctx.set({'user_key': 'u1', 'session_id': 's1', 'incognito': True})
        try:
            assert require_own_turn('get_settings', tool_name='manage_settings', read_only=True, interface='web') is None
            assert require_own_turn('set_language', tool_name='manage_settings', read_only=False, interface='web') is not None
        finally:
            approval_gate.web_turn_ctx.reset(web_tok)
            reset_execution_context(tok)

    def test_incognito_on_live_session_also_denies_writes(self, owner_ctx):
        sess_tok = live_session.set(SimpleNamespace(id='s1', incognito=True))
        try:
            assert require_own_turn('get_settings', tool_name='manage_settings', read_only=True, interface='web') is None
            assert require_own_turn('set_language', tool_name='manage_settings', read_only=False, interface='web') is not None
        finally:
            live_session.reset(sess_tok)

    def test_missing_user_id_denied(self):
        tok = set_execution_context(ToolExecutionContext(user_id=None))
        try:
            assert require_own_turn('get_settings', tool_name='manage_settings', read_only=True) is not None
        finally:
            reset_execution_context(tok)

    def test_api_key_denied(self):
        tok = set_execution_context(ToolExecutionContext(user_id='u1', api_key_id='key-1'))
        try:
            assert require_own_turn('get_settings', tool_name='manage_settings', read_only=True) is not None
            assert require_own_turn('set_language', tool_name='manage_settings', read_only=False) is not None
        finally:
            reset_execution_context(tok)

    @pytest.mark.parametrize('ctx_patch', [
        {'origin': 'channel:telegram'},
        {'origin': 'email:alice@example.com'},
        {'origin': 'shared-chat:c1'},
        {'origin': 'public:tok1'},
        {'caller_limit': 'channel:whatsapp'},
        {'caller_limit': 'api_key:k9'},
        {'unattended_turn': True},
        {'parent_session_id': 'parent-1'},
        {'guest': True},
        {'public': True},
    ])
    def test_disallowed_web_turn_contexts_denied(self, ctx_patch):
        tok = set_execution_context(ToolExecutionContext(user_id='u1', session_id='s1'))
        web_tok = approval_gate.web_turn_ctx.set({'user_key': 'u1', 'session_id': 's1', **ctx_patch})
        try:
            assert require_own_turn('get_settings', tool_name='manage_settings', read_only=True, interface='web') is not None
            assert require_own_turn('set_language', tool_name='manage_settings', read_only=False, interface='web') is not None
        finally:
            approval_gate.web_turn_ctx.reset(web_tok)
            reset_execution_context(tok)

    def test_guest_public_swarm_and_unattended_contextvars_denied(self, owner_ctx):
        g_tok = permissions.guest_run.set(True)
        try:
            assert require_own_turn('get_settings', tool_name='manage_settings', read_only=True) is not None
        finally:
            permissions.guest_run.reset(g_tok)

        p_tok = permissions.public_tools.set(frozenset({'read'}))
        try:
            assert require_own_turn('get_settings', tool_name='manage_settings', read_only=True) is not None
        finally:
            permissions.public_tools.reset(p_tok)

        w_tok = worker_scope.set(Scope(frozenset({'read'}), ()))
        try:
            assert require_own_turn('get_settings', tool_name='manage_settings', read_only=True) is not None
        finally:
            worker_scope.reset(w_tok)

        u_tok = permissions.unattended_turn.set(True)
        try:
            assert require_own_turn('get_settings', tool_name='manage_settings', read_only=True, interface='web') is not None
        finally:
            permissions.unattended_turn.reset(u_tok)

    def test_task_turn_allows_only_strict_tier0_read_subset(self):
        tok = set_execution_context(ToolExecutionContext(user_id='u1', run_id='r1'))
        task_tok = task_turn_ctx.set({'run_id': 'r1', 'user_id': 'u1'})
        try:
            # Allowed Tier 0 reads on task turns (both explicit interface='task' and implicit via task_turn_ctx).
            allowed = [
                ('manage_usage', 'get_usage', {}),
                ('manage_usage', 'get_limits_and_budgets', {}),
                ('manage_usage', 'provider_health', {}),
                ('manage_usage', 'list_held_messages', {}),
                ('manage_skills', 'list_skills', {}),
                ('manage_skills', 'read_skill', {}),
                ('manage_skills', 'get_standing', {}),
                ('manage_connections', 'list_connections', {}),
                ('manage_system', 'system_info', {}),
                ('manage_system', 'health_status', {}),
                ('manage_system', 'health_run', {'full': False}),
            ]
            for tool_name, action, params in allowed:
                assert require_own_turn(action, tool_name=tool_name, read_only=True, interface='task', params=params) is None
                assert require_own_turn(action, tool_name=tool_name, read_only=True, interface=None, params=params) is None

            # Denied on task turns: manage_app_ui, writes, manage_settings, non-whitelisted reads, full health_run.
            denied = [
                ('manage_app_ui', 'get_active_view', True, {}),
                ('manage_app_ui', 'open_stage', False, {}),
                ('manage_settings', 'get_settings', True, {}),
                ('manage_usage', 'set_helper_caps', False, {}),
                ('manage_skills', 'create_skill', False, {}),
                ('manage_connections', 'test_app', True, {}),
                ('manage_connections', 'test_mcp_server', True, {}),
                ('manage_system', 'health_run', True, {'full': True}),
                ('manage_system', 'query_audit_log', True, {}),
                ('manage_system', 'arena_list', True, {}),
                ('manage_system', 'tailscale_status', True, {}),
            ]
            for tool_name, action, ro, params in denied:
                assert require_own_turn(action, tool_name=tool_name, read_only=ro, interface='task', params=params) is not None
        finally:
            task_turn_ctx.reset(task_tok)
            reset_execution_context(tok)


class TestStripDisallowedAppControlTools:
    """Verify strip_disallowed_app_control_tools matches the caller-origin rules."""

    def _sample_tools(self):
        return [
            _tool('Read', category='files'),
            *[_tool(name, category='app_control') for name in sorted(APP_CONTROL_TOOL_NAMES)],
            _tool('custom_control_tool', category='app_control'),
        ]

    def test_owner_web_turn_keeps_all_tools(self, owner_ctx):
        tools = self._sample_tools()
        kept = strip_disallowed_app_control_tools(tools, interface='web')
        assert [t.name for t in kept] == [t.name for t in tools]

    def test_disallowed_origins_strip_all_app_control_tools(self):
        tools = self._sample_tools()

        # 1. External origin / caller_limit
        web_tok = approval_gate.web_turn_ctx.set({'origin': 'channel:telegram'})
        try:
            assert [t.name for t in strip_disallowed_app_control_tools(tools)] == ['Read']
        finally:
            approval_gate.web_turn_ctx.reset(web_tok)

        # 2. API key
        exec_tok = set_execution_context(ToolExecutionContext(user_id='u1', api_key_id='k1'))
        try:
            assert [t.name for t in strip_disallowed_app_control_tools(tools)] == ['Read']
        finally:
            reset_execution_context(exec_tok)

        # 3. Guest run
        g_tok = permissions.guest_run.set(True)
        try:
            assert [t.name for t in strip_disallowed_app_control_tools(tools)] == ['Read']
        finally:
            permissions.guest_run.reset(g_tok)

        # 4. Public link
        p_tok = permissions.public_tools.set(frozenset({'read'}))
        try:
            assert [t.name for t in strip_disallowed_app_control_tools(tools)] == ['Read']
        finally:
            permissions.public_tools.reset(p_tok)

        # 5. Swarm worker
        w_tok = worker_scope.set(Scope(None, None))
        try:
            assert [t.name for t in strip_disallowed_app_control_tools(tools)] == ['Read']
        finally:
            worker_scope.reset(w_tok)

        # 6. Delegated helper (parent_session_id or session.started_by)
        web_tok = approval_gate.web_turn_ctx.set({'parent_session_id': 's0'})
        try:
            assert [t.name for t in strip_disallowed_app_control_tools(tools)] == ['Read']
        finally:
            approval_gate.web_turn_ctx.reset(web_tok)

        sess = SimpleNamespace(started_by={'session_id': 's0', 'agent_id': 'a1'})
        assert [t.name for t in strip_disallowed_app_control_tools(tools, session=sess)] == ['Read']

        # 7. Session caller_limit & public_link_id
        assert [t.name for t in strip_disallowed_app_control_tools(
            tools, session=SimpleNamespace(caller_limit='email:x@y.com'))] == ['Read']
        assert [t.name for t in strip_disallowed_app_control_tools(
            tools, session=SimpleNamespace(public_link_id='pub1'))] == ['Read']

        # 8. Unattended non-task
        u_tok = permissions.unattended_turn.set(True)
        try:
            assert [t.name for t in strip_disallowed_app_control_tools(tools, interface='web')] == ['Read']
        finally:
            permissions.unattended_turn.reset(u_tok)
        assert [t.name for t in strip_disallowed_app_control_tools(tools, interface='auto')] == ['Read']

    def test_task_turn_keeps_only_task_read_app_control_tools(self):
        tools = self._sample_tools()
        kept = strip_disallowed_app_control_tools(tools, interface='task')
        assert {t.name for t in kept} == {
            'Read',
            'manage_usage',
            'manage_skills',
            'manage_connections',
            'manage_system',
        }


class TestRequireAdmin:
    """Verify require_admin matches existing admin-role rules."""

    @pytest.fixture
    async def db(self, tmp_path):
        from odbms import DBMS

        from cognitrix.config import _ensure_schema

        await DBMS.initialize_async('sqlite', database=str(tmp_path / 'admin_guard.db'))
        await _ensure_schema()

    @pytest.mark.asyncio
    async def test_admin_member_disabled_and_missing(self, db):
        from cognitrix.models.user import User

        assert (await require_admin(None))[0] is False
        assert (await require_admin(''))[0] is False
        assert (await require_admin('nonexistent'))[0] is False

        admin = User(name='Admin', email='admin@example.com', password='x', role='admin')
        await admin.save()
        member = User(name='Member', email='member@example.com', password='x', role='member')
        await member.save()
        disabled_admin = User(name='Disabled', email='off@example.com', password='x', role='admin', disabled=True)
        await disabled_admin.save()

        ok, err = await require_admin(str(admin.id))
        assert ok is True and err is None

        ok, err = await require_admin(str(member.id))
        assert ok is False and err is not None

        ok, err = await require_admin(str(disabled_admin.id))
        assert ok is False and 'disabled' in (err or '').lower()
