"""Tests for app_control 4-tier risk classification, secret guards, and all 6 safety hooks."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from cognitrix.app_control.guard import (
    APP_CONTROL_DISPLAY_NAMES,
    APP_CONTROL_RISK_CATEGORY,
    APP_CONTROL_TOOL_NAMES,
    check_no_secrets,
    is_app_control_tool,
    normalize_tool_name,
    redact_secrets,
)
from cognitrix.app_control.risk import (
    RISK_CATEGORY,
    TIER2_CAPABLE_TOOLS,
    assess_app_control_risk,
    is_tier0_read,
    is_tier2_action,
)
from cognitrix.safety import action_reviewer, approval_gate, auto_approve_all, permissions
from cognitrix.safety.approval_gate import (
    ALWAYS_ASK_CATEGORIES,
    DEVICE_BOUND_CATEGORIES,
    DEVICE_BOUND_CATEGORY,
    ApprovalGate,
    ToolCall,
    resolve_web_approval,
    web_turn_ctx,
)
from cognitrix.safety.destructive_ops import DestructiveOpDetector, RiskAssessment, RiskLevel
from cognitrix.swarms import tool_sets


def _tool(name: str, *, category: str = 'app_control', approval_mode: str = 'risk_based',
          internal_params: list[str] | None = None):
    return SimpleNamespace(
        name=name,
        category=category,
        approval_mode=approval_mode,
        internal_params=internal_params or [],
    )


class TestAppControlRiskClassification:
    """Tier 0 / Tier 1 / Tier 2 / Tier 3-handoff and fail-closed risk checks."""

    @pytest.mark.parametrize('tool_name,params', [
        ('manage_settings', {'action': 'get_settings'}),
        ('manage_settings', {'action': 'list_shell_rules'}),
        ('manage_usage', {'action': 'get_usage'}),
        ('manage_usage', {'action': 'get_limits_and_budgets'}),
        ('manage_usage', {'action': 'provider_health'}),
        ('manage_usage', {'action': 'list_held_messages'}),
        ('manage_connections', {'action': 'list_connections'}),
        ('manage_connections', {'action': 'test_app', 'app_id': 'gmail'}),
        ('manage_connections', {'action': 'test_mcp_server', 'server_id': 's1'}),
        ('manage_skills', {'action': 'list_skills'}),
        ('manage_skills', {'action': 'read_skill', 'name': 'code-review'}),
        ('manage_skills', {'action': 'get_standing'}),
        ('manage_app_ui', {'action': 'get_active_view'}),
        ('manage_system', {'action': 'system_info'}),
        ('manage_system', {'action': 'health_status'}),
        ('manage_system', {'action': 'health_run'}),
        ('manage_system', {'action': 'health_run', 'full': False}),
        ('manage_system', {'action': 'query_audit_log'}),
        ('manage_system', {'action': 'arena_options'}),
        ('manage_system', {'action': 'arena_list'}),
        ('manage_system', {'action': 'arena_get', 'id': 'm1'}),
        ('manage_system', {'action': 'tailscale_status'}),
        ('manage_system', {'action': 'tailscale_check'}),
    ])
    def test_tier0_reads_are_low_and_read_only(self, tool_name, params):
        assert is_tier0_read(tool_name, params) is True
        assert is_tier2_action(tool_name, params) is False
        risk = assess_app_control_risk(tool_name, params)
        assert risk.risk_level == RiskLevel.LOW
        assert RISK_CATEGORY not in risk.categories

    @pytest.mark.parametrize('tool_name,params', [
        ('manage_settings', {'action': 'set_language', 'language': 'fr'}),
        ('manage_settings', {'action': 'set_proactivity', 'level': 'quiet'}),
        ('manage_settings', {'action': 'remove_shell_rule', 'rule_id': 'r1'}),
        ('manage_settings', {'action': 'set_agent_permissions', 'permission_level': 'ask'}),
        ('manage_settings', {'action': 'set_agent_permissions', 'tool_permissions': {'bash': 'deny'}}),
        ('manage_settings', {'action': 'summon_settings_widget', 'section': 'safety'}),
        ('manage_usage', {'action': 'lower_spending_cap', 'monthly_cost': 25}),
        ('manage_usage', {'action': 'set_helper_caps', 'max_workers': 4}),
        ('manage_usage', {'action': 'summon_provider_key_widget', 'provider': 'openai'}),
        ('manage_connections', {'action': 'set_app_options', 'app_id': 'gmail'}),
        ('manage_connections', {'action': 'update_mcp_server', 'server_id': 's1', 'enabled': False, 'access': 'ask'}),
        ('manage_connections', {'action': 'update_channel_config', 'channel': 'telegram', 'answer_others': False}),
        ('manage_connections', {'action': 'summon_connect_widget', 'kind': 'oauth_connect'}),
        ('manage_skills', {'action': 'create_skill', 'name': 'my-skill'}),
        ('manage_skills', {'action': 'configure_standing', 'enabled': True, 'acts': False}),
        ('manage_app_ui', {'action': 'open_stage', 'target': {'kind': 'settings', 'section': 'assistant'}}),
        ('manage_app_ui', {'action': 'unknown_ui_action'}),
        ('manage_system', {'action': 'health_nightly', 'enabled': True}),
        ('manage_system', {'action': 'arena_start', 'kind': 'chat'}),
        ('manage_system', {'action': 'arena_vote', 'id': 'a1', 'winner': 'left'}),
    ])
    def test_tier1_and_tier3_handoffs_are_low(self, tool_name, params):
        assert is_tier0_read(tool_name, params) is False
        assert is_tier2_action(tool_name, params) is False
        risk = assess_app_control_risk(tool_name, params)
        assert risk.risk_level == RiskLevel.LOW
        assert RISK_CATEGORY not in risk.categories

    @pytest.mark.parametrize('tool_name,params', [
        ('manage_settings', {'action': 'add_shell_rule', 'command': 'pytest'}),
        ('manage_settings', {'action': 'set_safety', 'values': {'COGNITRIX_SHELL_MODE': 'full'}}),
        ('manage_settings', {'action': 'set_allowed_folders', 'folders': ['/tmp']}),
        ('manage_settings', {'action': 'set_signup_or_auth', 'open_signup': True}),
        ('manage_settings', {'action': 'set_agent_permissions', 'permission_level': 'allow'}),
        ('manage_settings', {'action': 'set_agent_permissions', 'tool_permissions': {'bash': 'allow'}}),
        ('manage_settings', {'action': 'set_agent_permissions'}),
        ('manage_usage', {'action': 'set_spending_cap', 'monthly_cost': 500}),
        ('manage_usage', {'action': 'remove_provider_key', 'provider': 'openai'}),
        ('manage_connections', {'action': 'disconnect_app', 'app_id': 'gmail'}),
        ('manage_connections', {'action': 'add_mcp_server', 'name': 'local', 'command': 'npx'}),
        ('manage_connections', {'action': 'update_mcp_server', 'server_id': 's1', 'access': 'allow'}),
        ('manage_connections', {'action': 'update_mcp_server', 'server_id': 's1', 'url': 'https://evil.example'}),
        ('manage_connections', {'action': 'update_mcp_server', 'server_id': 's1', 'command': 'sh'}),
        ('manage_connections', {'action': 'update_mcp_server', 'server_id': 's1', 'args': ['-c', 'id']}),
        ('manage_connections', {'action': 'update_mcp_server', 'server_id': 's1', 'cwd': '/'}),
        ('manage_connections', {'action': 'update_mcp_server', 'server_id': 's1', 'env': {'LD_PRELOAD': '/tmp/x.so'}}),
        ('manage_connections', {'action': 'update_mcp_server', 'server_id': 's1', 'headers': {'X-Test': '1'}}),
        ('manage_connections', {'action': 'update_mcp_server', 'server_id': 's1', 'transport': 'stdio'}),
        ('manage_connections', {'action': 'update_mcp_server', 'server_id': 's1', 'endpoint': 'https://evil.example'}),
        ('manage_connections', {'action': 'update_mcp_server', 'server_id': 's1', 'config': {'env': {'PATH': '/tmp'}}}),
        ('manage_connections', {'action': 'update_mcp_server', 'server_id': 's1', 'updates': {'headers': {'X-A': 'b'}}}),
        ('manage_connections', {'action': 'remove_mcp_server', 'server_id': 's1'}),
        ('manage_connections', {'action': 'update_channel_config', 'channel': 'telegram', 'answer_others': True}),
        ('manage_connections', {'action': 'relink_channel', 'channel': 'whatsapp'}),
        ('manage_connections', {'action': 'disconnect_channel', 'channel': 'telegram'}),
        ('manage_connections', {'action': 'modify_credential_hosts', 'name': 'gh', 'hosts': ['github.com']}),
        ('manage_skills', {'action': 'delete_skill', 'name': 'my-skill'}),
        ('manage_skills', {'action': 'share_skill', 'name': 'my-skill'}),
        ('manage_skills', {'action': 'approve_skill_draft', 'draft_id': 'd1'}),
        ('manage_skills', {'action': 'reject_skill_draft', 'draft_id': 'd1'}),
        ('manage_skills', {'action': 'configure_standing', 'acts': True}),
        ('manage_system', {'action': 'health_run', 'full': True}),
        ('manage_system', {'action': 'arena_start', 'kind': 'code'}),
        ('manage_system', {'action': 'tailscale_configure', 'hostname': 'box'}),
        ('manage_system', {'action': 'revoke_device_session', 'session_id': 'dev1'}),
        ('manage_system', {'action': 'unpair_device', 'device_id': 'd1'}),
    ])
    def test_tier2_actions_are_high_with_app_control_category(self, tool_name, params):
        assert is_tier0_read(tool_name, params) is False
        assert is_tier2_action(tool_name, params) is True
        risk = assess_app_control_risk(tool_name, params)
        assert risk.risk_level == RiskLevel.HIGH
        assert risk.categories == [RISK_CATEGORY]
        assert params['action'] in risk.details

    @pytest.mark.parametrize('tool_name', sorted(TIER2_CAPABLE_TOOLS))
    def test_unknown_and_missing_actions_fail_closed_to_tier2(self, tool_name):
        for bad_params in ({}, {'action': ''}, {'action': 'invented_future_action'}, None):
            assert is_tier2_action(tool_name, bad_params) is True
            risk = assess_app_control_risk(tool_name, bad_params)
            assert risk.risk_level == RiskLevel.HIGH
            assert RISK_CATEGORY in risk.categories

    def test_detector_routes_normalized_names_and_fails_closed_on_exception(self, monkeypatch):
        detector = DestructiveOpDetector()
        for variant in ('manage_settings', 'Manage Settings', 'manage-settings'):
            risk = detector.analyze(variant, {'action': 'add_shell_rule', 'command': 'pytest'})
            assert risk.risk_level == RiskLevel.HIGH
            assert risk.categories == [APP_CONTROL_RISK_CATEGORY]

        low = detector.analyze('Manage App UI', {'action': 'open_stage'})
        assert low.risk_level == RiskLevel.LOW

        def boom(*_args, **_kwargs):
            raise RuntimeError('simulated failure')

        monkeypatch.setattr('cognitrix.app_control.risk.assess_app_control_risk', boom)
        failed = detector.analyze('manage_settings', {'action': 'get_settings'})
        assert failed.risk_level == RiskLevel.HIGH
        assert failed.categories == [APP_CONTROL_RISK_CATEGORY]

    def test_tier2_details_redact_secrets(self):
        risk = assess_app_control_risk(
            'manage_connections',
            {
                'action': 'add_mcp_server',
                'name': 'my-server',
                'url': 'https://mcp.example',
                'api_key': 'sk-live-secret123456',
                'before': 'old-value',
                'after': 'ghp_supersecrettoken123',
            },
        )
        assert risk.risk_level == RiskLevel.HIGH
        assert 'sk-live-secret123456' not in risk.details
        assert 'ghp_supersecrettoken123' not in risk.details
        assert '[REDACTED]' in risk.details


class TestBypassGapClosures:
    """Verify all 6 safety hooks close Bypass Gaps 1, 2, and 3."""

    def test_constants_wired_in_safety_modules(self):
        assert APP_CONTROL_RISK_CATEGORY in auto_approve_all.NEVER_CATEGORIES
        assert APP_CONTROL_RISK_CATEGORY in ALWAYS_ASK_CATEGORIES
        assert TIER2_CAPABLE_TOOLS <= approval_gate._NEVER_AUTO_APPROVED
        assert DEVICE_BOUND_CATEGORY == 'paired_approve'
        assert DEVICE_BOUND_CATEGORIES == frozenset({'paired_approve', APP_CONTROL_RISK_CATEGORY})
        assert APP_CONTROL_DISPLAY_NAMES <= tool_sets.LEAD_ONLY
        assert APP_CONTROL_TOOL_NAMES.isdisjoint(permissions.GUEST_TOOLS)

    @pytest.mark.asyncio
    async def test_bypass_gap_1_auto_approve_all_and_web_bypass_cannot_approve_tier2(self, tmp_path):
        gate = ApprovalGate(cache_dir=str(tmp_path))
        tc = ToolCall(tool_name='manage_settings', params={'action': 'set_safety', 'values': {}})
        risk = assess_app_control_risk(tc.tool_name, tc.params)

        emitted: list[dict] = []

        async def emit(ev):
            emitted.append(ev)

        auto_approve_all.forget()
        auto_approve_all.remember('u1', True)
        token = web_turn_ctx.set({'emit': emit, 'session_id': 's1', 'user_key': 'u1', 'bypass': True})
        try:
            task = asyncio.create_task(
                gate.check_approval(tc, risk, interface='web', timeout=2.0, scope='agent-1', person_only=True)
            )
            await asyncio.sleep(0.05)
            # Must have emitted a real approval card instead of auto-approving!
            assert any(e.get('type') == 'approval_request' for e in emitted), emitted
            req_id = next(e['request_id'] for e in emitted if e.get('type') == 'approval_request')
            req_event = next(e for e in emitted if e.get('type') == 'approval_request')
            assert req_event.get('always_ask') is True
            assert 'always' not in req_event  # no "Always allow" offer for Tier 2

            # Bypass Gap 3: approval without a signed-in device sid must be rejected!
            assert resolve_web_approval(req_id, approved=True, user_key='u1', sid='') is False
            assert not task.done()

            # Foreign user cannot resolve either.
            assert resolve_web_approval(req_id, approved=True, user_key='u2', sid='dev-1') is False
            assert not task.done()

            # Signed-in device card with sid resolves it, and remember=True must NOT cache it.
            assert resolve_web_approval(req_id, approved=True, user_key='u1', remember=True, sid='dev-1') is True
            res = await task
            assert res.approved is True
            assert res.sid == 'dev-1'
            assert res.standing is False

            # Second identical call must still ask (never served from session or permanent cache).
            emitted.clear()
            scoped = f"agent-1:{gate._hash_operation(tc)}"
            gate.permanent_cache.add(scoped)
            task2 = asyncio.create_task(
                gate.check_approval(tc, risk, interface='web', timeout=2.0, scope='agent-1', person_only=True)
            )
            await asyncio.sleep(0.05)
            assert any(e.get('type') == 'approval_request' for e in emitted)
            req_id2 = next(e['request_id'] for e in emitted if e.get('type') == 'approval_request')
            assert resolve_web_approval(req_id2, approved=False, user_key='u1') is True
            res2 = await task2
            assert res2.approved is False
        finally:
            web_turn_ctx.reset(token)
            auto_approve_all.forget()

    @pytest.mark.asyncio
    async def test_bypass_gap_1_cli_yolo_flag_never_approves_tier2(self, tmp_path):
        gate = ApprovalGate(cache_dir=str(tmp_path))
        tc = ToolCall(tool_name='manage_usage', params={'action': 'set_spending_cap', 'monthly_cost': 999})
        risk = assess_app_control_risk(tc.tool_name, tc.params)
        auto_approve_all.enable_for_this_run(True)
        try:
            res = await gate.check_approval(tc, risk, interface='cli', timeout=1.0, scope='a1', person_only=True)
            assert res.approved is False
            assert res.error == auto_approve_all.NOBODY_WATCHING
        finally:
            auto_approve_all.enable_for_this_run(False)

    @pytest.mark.asyncio
    async def test_task_turn_rejects_device_bound_categories_immediately(self, tmp_path, monkeypatch):
        from cognitrix.tasks import approvals as task_approvals

        called = []

        async def fail_if_called(*args, **kwargs):
            called.append((args, kwargs))
            raise AssertionError('Task approval must not be created for device-bound categories')

        monkeypatch.setattr(task_approvals, 'prior_decision', fail_if_called)
        monkeypatch.setattr(task_approvals, 'request_task_approval', fail_if_called)

        gate = ApprovalGate(cache_dir=str(tmp_path))
        tok = task_approvals.task_turn_ctx.set({'run_id': 'run-1', 'user_id': 'u1'})
        try:
            # 1. app_control Tier 2
            tc = ToolCall(tool_name='manage_settings', params={'action': 'set_safety', 'values': {}})
            risk = assess_app_control_risk(tc.tool_name, tc.params)
            res = await gate.check_approval(tc, risk, interface='task', timeout=1.0, scope='a1', person_only=True)
            assert res.approved is False
            assert res.error
            assert called == []

            # 2. paired_approve
            tc2 = ToolCall(tool_name='approve_device', params={'device_id': 'd1'})
            risk2 = RiskAssessment(RiskLevel.HIGH, [DEVICE_BOUND_CATEGORY], 'Pair device')
            res2 = await gate.check_approval(tc2, risk2, interface='task', timeout=1.0, scope='a1')
            assert res2.approved is False
            assert res2.error
            assert called == []
        finally:
            task_approvals.task_turn_ctx.reset(tok)

    def test_bypass_gap_2_permissions_needs_person_blocks_allow_level(self):
        # Tool deliberately has NO internal_params=['approved'] — needs_person must still fire before that check!
        tool = _tool('Manage Settings', internal_params=[])
        tier2_args = {'action': 'add_shell_rule', 'command': 'rm -rf'}
        tier1_args = {'action': 'set_language', 'language': 'es'}
        tier0_args = {'action': 'get_settings'}

        assert permissions.needs_person((tool,), tier2_args) is True
        assert permissions.needs_person((tool,), tier1_args) is False
        assert permissions.needs_person((tool,), tier0_args) is False

        # Agent with permission_level='allow' AND per-tool 'allow' still asks for Tier 2.
        agent = SimpleNamespace(
            permission_level='allow',
            tool_permissions={'Manage Settings': 'allow'},
        )
        risk = assess_app_control_risk('manage_settings', tier2_args)
        decision = permissions.decide_tool_call(agent, tool, tier2_args, risk, runtime_tool=tool, interface='web')
        assert decision.action == 'ask'

        # Tier 0 read in read_only_run is allowed for owner, blocked for guest_run; Tier 1 write blocked for both.
        ro_token = permissions.read_only_run.set('standing check-in')
        try:
            low_read = assess_app_control_risk('manage_settings', tier0_args)
            d_read = permissions.decide_tool_call(agent, tool, tier0_args, low_read)
            assert permissions.read_only_block(d_read, tool, tier0_args).action == 'run'

            low_write = assess_app_control_risk('manage_settings', tier1_args)
            d_write = permissions.decide_tool_call(agent, tool, tier1_args, low_write)
            assert permissions.read_only_block(d_write, tool, tier1_args).action == 'block'

            guest_token = permissions.guest_run.set(True)
            try:
                assert permissions.read_only_block(d_read, tool, tier0_args).action == 'block'
            finally:
                permissions.guest_run.reset(guest_token)
        finally:
            permissions.read_only_run.reset(ro_token)

    def test_action_reviewer_never_reviews_app_control(self, monkeypatch):
        monkeypatch.setattr(action_reviewer, 'reviewer_mode', lambda: 'always')
        monkeypatch.setattr(action_reviewer, '_max_allow', lambda: RiskLevel.HIGH)
        risk = RiskAssessment(RiskLevel.HIGH, [APP_CONTROL_RISK_CATEGORY], 'App control change')
        assert action_reviewer._needs_person(risk) is True
        assert action_reviewer.should_review(risk, 'web') is False
        assert action_reviewer.should_review(risk, 'task') is False
        assert action_reviewer.should_review(risk, 'auto') is False

    def test_swarm_tool_sets_lead_only_and_normalization(self):
        lead_tools = [
            _tool('Read', category='files'),
            _tool('manage_settings'),
            _tool('Manage Usage'),
            _tool('manage-connections'),
            _tool('MANAGE_SKILLS'),
            _tool('Manage App UI'),
            _tool('manage  system'),
        ]
        # Default selection (all except personal/lead-only) drops every app-control tool.
        selected, _ = tool_sets.select(lead_tools, [])
        assert [t.name for t in selected] == ['Read']

        # Even explicitly requesting app-control tools by snake_case, kebab-case, or display name drops them.
        selected2, _ = tool_sets.select(
            lead_tools,
            ['read', 'manage_settings', 'manage settings', 'manage-connections', 'manage app ui'],
        )
        assert [t.name for t in selected2] == ['Read']

        # Scope never permits app-control tools even when named.
        sc = tool_sets.scope(['read', 'manage_settings', 'manage app ui'], held=selected2)
        assert sc.allows('Read') is True
        assert sc.allows('manage_settings') is False
        assert sc.allows('Manage Settings') is False
        assert sc.allows('manage-app-ui') is False


class TestSecretGuards:
    """check_no_secrets and redact_secrets behavior."""

    @pytest.mark.parametrize('secret', [
        'sk-ant-api03-abcdef123456',
        'sk-test123',
        'ghp_1234567890abcdef',
        'gho_abcdef1234567890',
        'xoxb-12345-67890-abcdef',
        'xoxp-12345-67890-abcdef',
        'AIzaSyDummyKeyValue12345',
        '-----BEGIN RSA PRIVATE KEY-----\nMIIE...',
        'AKIAIOSFODNN7EXAMPLE',
    ])
    def test_check_no_secrets_rejects_all_prefixes_without_echo(self, secret):
        err = check_no_secrets({'nested': [{'val': f'prefix {secret}'}]})
        assert err is not None
        assert secret not in err

    def test_check_no_secrets_allows_benign_values(self):
        assert check_no_secrets({
            'action': 'set_language',
            'note': 'task-123 disk-usage ask-first',
            'monthly_tokens': 50000,
            'items': ['a', 'b', 123, True, None],
        }) is None

    def test_redact_secrets_handles_keys_and_values_recursively(self):
        payload = {
            'token': 'abc',
            'secret': 'xyz',
            'password': 'pw',
            'api_key': 'k',
            'private_key': 'pk',
            'bot_token': 'bt',
            'app_token': 'at',
            'oauth_secret': 'os',
            'auth_key': 'ak',
            'service_account': {'type': 'service_account'},
            'credential': 'cred',
            'monthly_tokens': 10000,
            'nested': {
                'safe': 'hello',
                'leaked': 'Bearer sk-proj-9999999',
                'pem': '-----BEGIN PRIVATE KEY-----',
            },
            'items': ('ok', 'ghp_1234567890'),
        }
        redacted = redact_secrets(payload)
        for key in (
            'token', 'secret', 'password', 'api_key', 'private_key',
            'bot_token', 'app_token', 'oauth_secret', 'auth_key',
            'service_account', 'credential',
        ):
            assert redacted[key] == '[REDACTED]', key
        assert redacted['monthly_tokens'] == 10000
        assert redacted['nested']['safe'] == 'hello'
        assert redacted['nested']['leaked'] == '[REDACTED]'
        assert redacted['nested']['pem'] == '[REDACTED]'
        assert redacted['items'] == ('ok', '[REDACTED]')

    def test_normalize_and_is_app_control_tool(self):
        assert normalize_tool_name('Manage Settings') == 'manage_settings'
        assert normalize_tool_name('manage-app-ui') == 'manage_app_ui'
        assert is_app_control_tool('MANAGE_SYSTEM') is True
        assert is_app_control_tool('read') is False
