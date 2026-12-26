"""Tests for all 7 Tier 3 secret isolation invariants on manage_settings & manage_usage."""
from __future__ import annotations

import json
from contextlib import contextmanager

import pytest

from cognitrix import app_settings, audit
from cognitrix.app_control.models import InlineWidgetPayload
from cognitrix.app_control.undo import AppControlUndo
from cognitrix.safety.approval_gate import web_turn_ctx
from cognitrix.tools.app_control import manage_settings, manage_usage
from cognitrix.tools.app_control.settings_tool import is_hard_banned_setting
from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context


@pytest.fixture
async def isolated_env(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema, settings as cfg_settings

    db_file = str(tmp_path / 'tier3_isolation.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()

    monkeypatch.setattr(cfg_settings, 'workdir', tmp_path)
    monkeypatch.setattr(app_settings, 'settings_file', lambda: tmp_path / 'app_settings.json')
    monkeypatch.setattr(app_settings, '_cache', None)
    monkeypatch.setattr(app_settings, '_overrides', {})

    from cognitrix.providers import saved_keys

    monkeypatch.setattr(saved_keys, '_keys_file', lambda: tmp_path / 'provider_keys.json', raising=False)
    monkeypatch.setattr(saved_keys, 'keys_file', lambda: tmp_path / 'provider_keys.json', raising=False)
    yield tmp_path


async def _make_user(name: str, email: str, *, role: str = 'admin'):
    from cognitrix.models.user import User

    await User(name=name, email=email, password='x' * 24, role=role).save()
    return await User.find_one({'email': email})


@contextmanager
def _as_owner(user, *, session_id: str = 'sess-t3', emitted: list[dict] | None = None):
    async def capture(ev: dict):
        if emitted is not None:
            emitted.append(ev)

    ec_tok = set_execution_context(ToolExecutionContext(user_id=str(user.id), session_id=session_id))
    wt_tok = web_turn_ctx.set({'emit': capture, 'session_id': session_id, 'user_key': str(user.id), 'origin': 'web'})
    try:
        yield
    finally:
        web_turn_ctx.reset(wt_tok)
        reset_execution_context(ec_tok)


class TestInvariant1SchemaAndSecretGuards:
    """Invariant 1: Schemas exclude secret params and secret-shaped strings are rejected without echo."""

    @pytest.mark.parametrize('tool_obj', [manage_settings, manage_usage])
    def test_schema_contains_no_secret_parameters(self, tool_obj):
        schema = tool_obj.to_dict_format()
        props = schema['function']['parameters']['properties']
        forbidden_substrings = (
            'secret', 'password', 'passwd', 'api_key', 'apikey', 'token',
            'private_key', 'credential', 'auth_key', 'service_account',
        )
        for param_name in props:
            low = param_name.lower()
            # 'daily_tokens', 'token_budget', 'monthly_tokens' are integer counters, not auth tokens.
            if low in ('daily_tokens', 'token_budget', 'monthly_tokens'):
                continue
            assert not any(sub in low for sub in forbidden_substrings), f'Unexpected secret-like param: {param_name}'

        # Unknown secret kwargs are rejected by validate_parameters
        with pytest.raises(ValueError, match='Unknown parameter'):
            tool_obj.validate_parameters({'action': 'get_settings', 'api_key': 'anything'})
        with pytest.raises(ValueError, match='Unknown parameter'):
            tool_obj.validate_parameters({'action': 'get_settings', 'password': 'anything'})

    @pytest.mark.asyncio
    @pytest.mark.parametrize('secret_val', [
        'sk-ant-api03-SecretTestValue987654',
        'sk-proj-OpenAISecret1234567890',
        'ghp_GitHubPersonalToken1234567890ab',
        'gho_GitHubOAuthToken1234567890abcd',
        'xoxb-1234567890-abcdef123456',
        'xoxp-9876543210-fedcba654321',
        'AIzaSyDummyGoogleApiKey1234567890abcd',
        '-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA',
        'AKIAIOSFODNN7EXAMPLE',
    ])
    async def test_secret_shaped_strings_rejected_without_echo(self, isolated_env, secret_val):
        admin = await _make_user('Admin', 'admin@example.com', role='admin')
        with _as_owner(admin):
            r1 = await manage_settings.run(
                action='set_proactivity',
                muted=[f'ignore {secret_val}'],
            )
            assert r1.outcome.status == 'denied'
            assert r1.outcome.error.code == 'secret_rejected'
            assert secret_val not in r1.outcome.text
            assert secret_val not in r1.outcome.error.message

            r2 = await manage_usage.run(
                action='set_backup_model',
                backup_model=f'openai:{secret_val}',
            )
            assert r2.outcome.status == 'denied'
            assert r2.outcome.error.code == 'secret_rejected'
            assert secret_val not in r2.outcome.text
            assert secret_val not in r2.outcome.error.message

        # Zero undo records written on rejected calls
        assert (await AppControlUndo.all() or []) == []


class TestHardBannedTier3Settings:
    """Every hard-banned key and spec.kind=='secret' setting is refused and never mutated."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('banned_key,target_action', [
        ('COGNITRIX_AUTO_APPROVE', 'set_safety'),
        ('users.auto_approve_all', 'set_safety'),
        ('auto_approve_all', 'set_safety'),
        ('COGNITRIX_SANDBOX_SHELL', 'set_safety'),
        ('DB_TYPE', 'set_safety'),
        ('DB_HOST', 'set_safety'),
        ('DB_PORT', 'set_safety'),
        ('DB_NAME', 'set_safety'),
        ('DB_USER', 'set_safety'),
        ('DB_PASSWORD', 'set_safety'),
        ('COGNITRIX_ADMIN_EMAILS', 'set_signup_or_auth'),
        ('TAVILY_API_KEY', 'set_speed'),
        ('BRAVE_SEARCH_API_KEY', 'set_speed'),
        ('COGNITRIX_SMTP_PASSWORD', 'set_signup_or_auth'),
        ('COGNITRIX_VAPID_PRIVATE_KEY', 'set_notifications'),
        ('voice_api_key', 'set_voice'),
        ('smtp_credentials', 'set_signup_or_auth'),
        ('search_api_keys', 'set_safety'),
    ])
    async def test_hard_banned_keys_always_refused(self, isolated_env, banned_key, target_action):
        admin = await _make_user('Admin', f'adm-{banned_key.lower().replace(".", "_")}@example.com', role='admin')
        assert is_hard_banned_setting(banned_key) is True

        with _as_owner(admin):
            res = await manage_settings.run(
                action=target_action,
                values={banned_key: 'attempted-change'},
            )
        assert res.outcome.status == 'denied'
        assert res.outcome.error.code == 'tier3_hard_banned'
        assert app_settings.get(banned_key.upper(), '') != 'attempted-change'
        assert (await AppControlUndo.all() or []) == []

    def test_every_secret_spec_in_registry_is_hard_banned(self):
        secret_specs = [spec.name for spec in app_settings.registry().values() if spec.kind == 'secret']
        assert len(secret_specs) >= 10
        for name in secret_specs:
            assert is_hard_banned_setting(name) is True, name


class TestInvariants2Through7HandoffsOutputsSSEUndoAndLogs:
    """Invariants 2-7: direct widget handoffs, zero secret leaks, zero undo rows on Tier 3 & key removal."""

    @pytest.mark.asyncio
    async def test_summon_settings_widget_handoffs_zero_secrets_zero_undo(self, isolated_env):
        admin = await _make_user('Admin', 'admin@example.com', role='admin')
        emitted: list[dict] = []

        for kind, expected_widget_kind in (
            ('voice_api_key', 'auth_secret_card'),
            ('smtp_credentials', 'auth_secret_card'),
            ('search_api_keys', 'auth_secret_card'),
            ('auto_approve', 'auth_secret_card'),
            ('sandbox_shell', 'auth_secret_card'),
            ('database', 'auth_secret_card'),
            ('admin_emails', 'auth_secret_card'),
            ('settings_card', 'settings_card'),
        ):
            with _as_owner(admin, emitted=emitted):
                res = await manage_settings.run(action='summon_settings_widget', kind=kind, section='assistant')
            out = res.outcome
            assert out.status == 'success', out.text
            assert out.undo is None
            assert out.notices == []
            assert out.widget is not None
            assert out.widget['id'] == out.widget['widget_id']
            assert out.widget['kind'] == expected_widget_kind
            parsed = InlineWidgetPayload.model_validate(out.widget)
            assert parsed.kind == expected_widget_kind
            if expected_widget_kind == 'auth_secret_card':
                assert parsed.tier == 3
                assert parsed.data.get('card_kind') == kind
                assert parsed.data.get('handoff_kind') == kind
                assert parsed.data.get('direct_to_server') is True
                assert parsed.data.get('direct_only') is True
                assert str(parsed.data.get('endpoint', '')).startswith('/api/v1/')
                assert parsed.data.get('method') in ('PUT', 'POST', 'PATCH')
                fields = parsed.data.get('fields')
                assert isinstance(fields, list) and len(fields) >= 1
                for field in fields:
                    assert {'name', 'label', 'type', 'required'} <= set(field)

        # Verify voice_api_key matches PUT /api/v1/audio/settings and dynamic app_settings key lookup works
        with _as_owner(admin, emitted=emitted):
            voice_wgt = (await manage_settings.run(action='summon_settings_widget', kind='voice_api_key')).outcome.widget
            vapid_wgt = (
                await manage_settings.run(
                    action='summon_settings_widget',
                    kind='secret_setting',
                    key='COGNITRIX_VAPID_PRIVATE_KEY',
                )
            ).outcome.widget
        assert voice_wgt['data']['endpoint'] == '/api/v1/audio/settings'
        assert voice_wgt['data']['method'] == 'PUT'
        assert {f['name'] for f in voice_wgt['data']['fields']} == {'provider', 'api_key'}
        assert vapid_wgt['data']['endpoint'] == '/api/v1/settings/app'
        assert vapid_wgt['data']['fields'][0]['name'] == 'COGNITRIX_VAPID_PRIVATE_KEY'
        assert vapid_wgt['data']['fields'][0]['type'] == 'password'

        # Generic secret handoffs must require a registered setting key instead of falling back to "value"
        for generic_kind in ('auth_secret_card', 'secret_setting', 'secret'):
            with _as_owner(admin, emitted=emitted):
                missing_key = (await manage_settings.run(action='summon_settings_widget', kind=generic_kind)).outcome
                unknown_key = (
                    await manage_settings.run(
                        action='summon_settings_widget',
                        kind=generic_kind,
                        key='NOT_A_REGISTERED_SETTING',
                    )
                ).outcome
            assert missing_key.status == 'error'
            assert missing_key.error is not None and missing_key.error.code == 'invalid_input'
            assert missing_key.widget is None
            assert unknown_key.status == 'error'
            assert unknown_key.error is not None and unknown_key.error.code == 'unknown_setting'
            assert unknown_key.widget is None

        # auth_secret_card with a registered setting key succeeds with the exact setting field name
        with _as_owner(admin, emitted=emitted):
            concrete_card = (
                await manage_settings.run(
                    action='summon_settings_widget',
                    kind='auth_secret_card',
                    key='COGNITRIX_VAPID_PRIVATE_KEY',
                )
            ).outcome
        assert concrete_card.status == 'success', concrete_card.text
        assert concrete_card.widget is not None
        assert concrete_card.widget['data']['fields'][0]['name'] == 'COGNITRIX_VAPID_PRIVATE_KEY'

        assert (await AppControlUndo.all() or []) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize('kind,provider,expected_endpoint_prefix,expected_method,expected_field_names', [
        ('provider_key_entry', 'openai', '/api/v1/providers/keys/openai', 'PUT', {'api_key', 'device_only'}),
        ('chatgpt_plan_signin', 'chatgpt', '/api/v1/providers/chatgpt/plan/sign-in', 'POST', {'new_account'}),
        ('vertex_json', 'vertex', '/api/v1/providers/keys/vertex', 'PUT', {'api_key', 'device_only'}),
        ('composio_key', 'composio', '/api/v1/mcp/composio/key', 'PUT', {'api_key'}),
    ])
    async def test_summon_provider_key_widget_zero_secrets_zero_undo(
        self,
        isolated_env,
        kind,
        provider,
        expected_endpoint_prefix,
        expected_method,
        expected_field_names,
    ):
        admin = await _make_user('Admin', f'pkw-{kind}@example.com', role='admin')
        emitted: list[dict] = []
        with _as_owner(admin, emitted=emitted):
            res = await manage_usage.run(action='summon_provider_key_widget', kind=kind, provider=provider)

        out = res.outcome
        assert out.status == 'success', out.text
        assert out.undo is None
        assert out.notices == []
        assert out.widget is not None
        assert out.widget['id'] == out.widget['widget_id']
        assert out.widget['kind'] == 'auth_secret_card'
        assert out.widget['tier'] == 3
        assert out.widget['data']['card_kind'] == kind
        assert out.widget['data']['handoff_kind'] == kind
        assert out.widget['data']['endpoint'] == expected_endpoint_prefix
        assert out.widget['data']['method'] == expected_method
        assert out.widget['data']['direct_to_server'] is True
        assert out.widget['data']['direct_only'] is True
        fields = out.widget['data']['fields']
        assert isinstance(fields, list) and len(fields) >= 1
        assert {f['name'] for f in fields} == expected_field_names
        for field in fields:
            assert {'name', 'label', 'type', 'required'} <= set(field)
        InlineWidgetPayload.model_validate(out.widget)
        assert (await AppControlUndo.all() or []) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize('kind', ['', 'provider_key_entry'])
    async def test_summon_provider_key_widget_rejects_missing_provider(self, isolated_env, kind):
        admin = await _make_user('Admin', f'pkw-missing-{kind or "default"}@example.com', role='admin')
        emitted: list[dict] = []
        with _as_owner(admin, emitted=emitted):
            res = await manage_usage.run(action='summon_provider_key_widget', kind=kind)

        out = res.outcome
        assert out.status == 'error'
        assert out.error is not None and out.error.code == 'missing_provider'
        assert out.widget is None
        assert out.widgets == []
        assert '{provider}' not in out.text
        assert (await AppControlUndo.all() or []) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize('widget_kind', ['oauth_connect', 'app_token'])
    async def test_summon_connect_widget_rejects_missing_target_placeholder(self, isolated_env, widget_kind):
        from cognitrix.tools.app_control.connections_tool import manage_connections

        admin = await _make_user('Admin', f'cw-missing-{widget_kind}@example.com', role='admin')
        emitted: list[dict] = []
        with _as_owner(admin, emitted=emitted):
            res = await manage_connections.run(action='summon_connect_widget', kind=widget_kind)

        out = res.outcome
        assert out.status == 'error'
        assert out.error is not None and out.error.code == 'invalid_target'
        assert out.widget is None
        assert out.widgets == []
        assert '{id}' not in out.text

    @pytest.mark.asyncio
    async def test_zero_secret_bytes_across_outputs_sse_undo_and_audit(self, isolated_env, monkeypatch):
        from cognitrix.common.secret_box import seal
        from cognitrix.models.push_subscription import PushSubscription
        from cognitrix.models.voice_settings import VoiceSettings
        from cognitrix.providers import saved_keys

        admin = await _make_user('Admin', 'admin@example.com', role='admin')
        uid = str(admin.id)

        raw_tavily = 'tvly-SuperSecretTavilyKey987654321'
        raw_smtp = 'SmtpUltraSecretPassword!123456'
        raw_voice_key = 'sk-proj-VoiceSecretKeyABCDEF123456'
        raw_openai_key = 'sk-proj-OpenAIProviderSecret999999'
        raw_p256dh = 'BEl62iUYgUivxIkv69yViEuiBIa-Ib9-SkvMeAtA3LFgDzkrxZJjSgSnfckjBJuBkr3qBUYIHBQFLXYp5Nksh8U'
        raw_auth = 'tBHItJI5svbpez7KI4CCXg'
        all_secrets = (raw_tavily, raw_smtp, raw_voice_key, raw_openai_key, raw_p256dh, raw_auth)

        # Seed real secrets in app_settings, VoiceSettings, PushSubscription, and saved_keys
        app_settings.set_many({
            'TAVILY_API_KEY': raw_tavily,
            'COGNITRIX_SMTP_PASSWORD': raw_smtp,
        })
        await VoiceSettings(
            user_id=uid,
            provider='openai',
            model='whisper-1',
            api_keys=seal(json.dumps({'openai': raw_voice_key})),
        ).save()
        await PushSubscription(
            user_id=uid,
            endpoint='https://fcm.googleapis.com/fcm/send/sub-secret-test',
            p256dh=raw_p256dh,
            auth=raw_auth,
            label='Test Browser',
            muted=[],
        ).save()
        saved_keys.set_saved_key('openai', raw_openai_key)

        emitted: list[dict] = []
        with _as_owner(admin, emitted=emitted):
            # 1. Reads must mask every secret
            r_settings = await manage_settings.run(action='get_settings')
            assert r_settings.outcome.status == 'success'
            r_health = await manage_usage.run(action='provider_health', provider='openai', probe=False)
            assert r_health.outcome.status == 'success'
            health_data = json.loads(r_health.outcome.text)
            assert health_data['providers'][0]['source'] == 'saved'
            assert health_data['providers'][0]['hint'] == '…9999'

            # 2. Tier 1 voice & notification mutations must not leak secrets in outputs, SSE, or undo rows
            r_voice = await manage_settings.run(action='set_voice', provider='groq', model='whisper-large-v3')
            assert r_voice.outcome.status == 'success'
            r_notif = await manage_settings.run(action='set_notifications', muted=['chat_reply'])
            assert r_notif.outcome.status == 'success'

            # 3. Tier 2 remove_provider_key must NEVER write an undo record and must never leak the key
            undo_count_before = len(await AppControlUndo.all() or [])
            r_rm = await manage_usage.run(action='remove_provider_key', provider='openai')
            assert r_rm.outcome.status == 'success'
            assert r_rm.outcome.undo is None
            assert r_rm.outcome.notices == []
            assert saved_keys.get_saved_key('openai') == ''
            undo_count_after = len(await AppControlUndo.all() or [])
            assert undo_count_after == undo_count_before

        # Verify ZERO secret bytes in tool outcomes
        blobs = [
            json.dumps(r_settings.outcome.model_dump()),
            json.dumps(r_health.outcome.model_dump()),
            json.dumps(r_voice.outcome.model_dump()),
            json.dumps(r_notif.outcome.model_dump()),
            json.dumps(r_rm.outcome.model_dump()),
            json.dumps(emitted),
        ]
        # Verify ZERO secret bytes in AppControlUndo records
        for undo_row in await AppControlUndo.all() or []:
            blobs.append(undo_row.before_json + undo_row.after_json + undo_row.label)

        # Verify ZERO secret bytes in AuditEvent records
        await audit.flush()
        for ev in await audit.AuditEvent.all() or []:
            blobs.append(f'{ev.action} {ev.detail} {ev.target}')

        combined = '\n'.join(blobs)
        for secret in all_secrets:
            assert secret not in combined, f'Secret leaked: {secret[:8]}...'
