"""Tests for PR 1.3: manage_settings, manage_usage, undo round-trips,
admin enforcement, caller-origin denials, and templates.py grants & prompt upgrade.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from cognitrix import app_settings
from cognitrix.app_control.undo import AppControlUndo, UndoStale, execute_undo
from cognitrix.safety import approval_gate, permissions
from cognitrix.swarms.tool_sets import Scope, worker_scope
from cognitrix.tasks.approvals import task_turn_ctx
from cognitrix.tools.app_control import TOOL_NAMES, manage_settings, manage_usage
from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context


@pytest.fixture
async def env(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema, settings as cfg_settings

    db_file = str(tmp_path / 'settings_usage.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()

    workdir = tmp_path / 'workdir'
    workdir.mkdir()
    monkeypatch.setattr(cfg_settings, 'workdir', workdir)
    monkeypatch.setattr(app_settings, 'settings_file', lambda: workdir / 'app_settings.json')
    monkeypatch.setattr(app_settings, '_cache', None)
    monkeypatch.setattr(app_settings, '_overrides', {})

    from cognitrix.providers import saved_keys

    monkeypatch.setattr(saved_keys, '_keys_file', lambda: workdir / 'provider_keys.json', raising=False)
    monkeypatch.setattr(saved_keys, 'keys_file', lambda: workdir / 'provider_keys.json', raising=False)

    from cognitrix.usage import caps

    caps.forget()
    yield tmp_path


async def _user(name: str, email: str, *, role: str = 'admin'):
    from cognitrix.models.user import User

    await User(name=name, email=email, password='x' * 24, role=role).save()
    return await User.find_one({'email': email})


@contextmanager
def _as(user, *, session_id: str = 'sess-1', emitted: list[dict] | None = None, web_patch: dict | None = None, **ctx_kw):
    async def capture(ev: dict):
        if emitted is not None:
            emitted.append(ev)

    ec_tok = set_execution_context(ToolExecutionContext(user_id=str(user.id), session_id=session_id, **ctx_kw))
    ctx_dict = {'emit': capture, 'session_id': session_id, 'user_key': str(user.id), 'origin': 'web'}
    if web_patch:
        ctx_dict.update(web_patch)
    wt_tok = approval_gate.web_turn_ctx.set(ctx_dict)
    try:
        yield
    finally:
        approval_gate.web_turn_ctx.reset(wt_tok)
        reset_execution_context(ec_tok)


# ------------------------------------------------ shared invariants


def test_tool_metadata_invariants():
    assert manage_settings.name == 'Manage Settings'
    assert manage_settings.category == 'app_control'
    assert manage_settings.retryable is False
    assert manage_settings.max_attempts == 1
    assert tuple(manage_settings.supported_interfaces) == ('web', 'ws')

    assert manage_usage.name == 'Manage Usage'
    assert manage_usage.category == 'app_control'
    assert manage_usage.retryable is False
    assert manage_usage.max_attempts == 1
    assert tuple(manage_usage.supported_interfaces) == ('web', 'ws', 'task')


# ------------------------------------------------ manage_settings Tier 0 / 1 / 2


class TestManageSettings:
    @pytest.mark.asyncio
    async def test_get_settings_and_list_shell_rules(self, env):
        from cognitrix.safety import command_rules

        admin = await _user('Admin', 'admin@example.com', role='admin')
        await command_rules.add(str(admin.id), 'local', 'git status')

        with _as(admin):
            res = await manage_settings.run(action='get_settings', page='advanced')
            assert res.outcome.status == 'success'
            data = json.loads(res.outcome.text)
            assert data['can_edit'] is True
            assert data['groups']

            key_res = await manage_settings.run(action='get_settings', key='COGNITRIX_MODEL_SPEED')
            assert key_res.outcome.status == 'success'
            assert json.loads(key_res.outcome.text)['setting']['name'] == 'COGNITRIX_MODEL_SPEED'

            rules_res = await manage_settings.run(action='list_shell_rules')
            assert rules_res.outcome.status == 'success'
            rules_data = json.loads(rules_res.outcome.text)
            assert rules_data['count'] == 1
            assert rules_data['rules'][0]['prefix'] == 'git status'

    @pytest.mark.asyncio
    async def test_set_proactivity_and_undo_round_trip(self, env):
        from cognitrix.assistant import proactivity

        member = await _user('Member', 'member@example.com', role='member')
        emitted: list[dict] = []

        with _as(member, emitted=emitted):
            res = await manage_settings.run(
                action='set_proactivity',
                level='eager',
                quiet_start='22:30',
                quiet_end='07:00',
                max_pushes=5,
                brief_time='07:30',
            )
        assert res.outcome.status == 'success', res.outcome.text
        assert res.outcome.undo is not None
        assert res.outcome.notices == [res.outcome.undo]
        assert any(e['action'] == 'refresh_store' and 'app_settings' in e['payload']['stores'] for e in emitted)

        live = await proactivity.get_settings(str(member.id))
        assert live.level == 'eager'
        assert live.quiet_start == '22:30'
        assert live.max_pushes == 5

        undo_res = await execute_undo(res.outcome.undo['undo_id'], user_id=str(member.id), is_admin=False)
        assert undo_res['status'] == 'undone'
        reverted = await proactivity.get_settings(str(member.id))
        assert reverted.level == proactivity.DEFAULT_LEVEL
        assert reverted.quiet_start == proactivity.DEFAULT_QUIET_START
        assert reverted.max_pushes == proactivity.DEFAULT_MAX_PUSHES

    @pytest.mark.asyncio
    async def test_set_notifications_personal_vs_admin_and_test_push(self, env, monkeypatch):
        from cognitrix.common import webpush
        from cognitrix.models.push_subscription import PushSubscription

        admin = await _user('Admin', 'admin@example.com', role='admin')
        member = await _user('Member', 'member@example.com', role='member')

        sub = PushSubscription(
            user_id=str(member.id),
            endpoint='https://fcm.googleapis.com/fcm/send/m1',
            p256dh='A' * 65,
            auth='B' * 20,
            label='Chrome',
            muted=[],
        )
        await sub.save()

        # Member can mute personal notifications and undo
        with _as(member):
            res = await manage_settings.run(action='set_notifications', muted=['chat_reply', 'task_finished'])
            assert res.outcome.status == 'success', res.outcome.text
            assert (await PushSubscription.get(sub.id)).muted == ['chat_reply', 'task_finished']

            # Member cannot change server notification settings
            denied = await manage_settings.run(
                action='set_notifications',
                values={'COGNITRIX_APPROVAL_ALERT_DELAY': 25},
            )
            assert denied.outcome.status == 'denied'
            assert denied.outcome.error.code == 'admin_required'

        await execute_undo(res.outcome.undo['undo_id'], user_id=str(member.id), is_admin=False)
        assert (await PushSubscription.get(sub.id)).muted == []

        # Admin can change server push/delay and undo
        with _as(admin):
            srv = await manage_settings.run(
                action='set_notifications',
                values={'COGNITRIX_APPROVAL_ALERT_DELAY': 25, 'COGNITRIX_WEB_PUSH': False},
            )
            assert srv.outcome.status == 'success', srv.outcome.text
            assert app_settings.get('COGNITRIX_APPROVAL_ALERT_DELAY') == '25'
            assert app_settings.get('COGNITRIX_WEB_PUSH') == '0'

        await execute_undo(srv.outcome.undo['undo_id'], user_id=str(admin.id), is_admin=True)
        assert app_settings.get('COGNITRIX_APPROVAL_ALERT_DELAY', '') == ''
        assert app_settings.get('COGNITRIX_WEB_PUSH', '') == ''

        # test_push
        async def fake_send(*_args, **_kwargs):
            return 2

        monkeypatch.setattr(webpush, 'send_to_user', fake_send)
        with _as(member):
            tp = await manage_settings.run(action='test_push')
            assert tp.outcome.status == 'success'
            assert '2 browser' in tp.outcome.text

    @pytest.mark.asyncio
    async def test_set_notifications_atomicity_and_multi_notice_undo(self, env):
        from cognitrix.models.push_subscription import PushSubscription

        admin = await _user('Admin', 'notif-atomic@example.com', role='admin')
        sub = PushSubscription(
            user_id=str(admin.id),
            endpoint='https://fcm.googleapis.com/fcm/send/a1',
            p256dh='A' * 65,
            auth='B' * 20,
            label='Chrome',
            muted=[],
        )
        await sub.save()

        # Invalid server_changes must NOT mutate PushSubscription.muted or create undo rows
        with _as(admin):
            bad_srv = await manage_settings.run(
                action='set_notifications',
                muted=['chat_reply'],
                values={'COGNITRIX_APPROVAL_ALERT_DELAY': 'not-a-number'},
            )
        assert bad_srv.outcome.status == 'error'
        assert bad_srv.outcome.error.code == 'invalid_value'
        assert (await PushSubscription.get(sub.id)).muted == []
        assert (await AppControlUndo.all() or []) == []

        # Invalid muted event must NOT mutate server_changes or create undo rows
        with _as(admin):
            bad_muted = await manage_settings.run(
                action='set_notifications',
                muted=['totally_unknown_event'],
                values={'COGNITRIX_APPROVAL_ALERT_DELAY': 25},
            )
        assert bad_muted.outcome.status == 'error'
        assert bad_muted.outcome.error.code == 'invalid_event'
        assert app_settings.get('COGNITRIX_APPROVAL_ALERT_DELAY', '') == ''
        assert (await AppControlUndo.all() or []) == []

        # Both valid: returns 2 notices with undo == notices[0], and LIFO undo reverts both
        with _as(admin):
            both = await manage_settings.run(
                action='set_notifications',
                muted=['chat_reply'],
                values={'COGNITRIX_APPROVAL_ALERT_DELAY': 25},
            )
        assert both.outcome.status == 'success', both.outcome.text
        assert len(both.outcome.notices) == 2
        assert both.outcome.undo == both.outcome.notices[0]
        assert (await PushSubscription.get(sub.id)).muted == ['chat_reply']
        assert app_settings.get('COGNITRIX_APPROVAL_ALERT_DELAY') == '25'

        for notice in reversed(both.outcome.notices):
            res_u = await execute_undo(notice['undo_id'], user_id=str(admin.id), is_admin=True)
            assert res_u['status'] == 'undone'
        assert (await PushSubscription.get(sub.id)).muted == []
        assert app_settings.get('COGNITRIX_APPROVAL_ALERT_DELAY', '') == ''

    @pytest.mark.asyncio
    async def test_set_voice_and_undo_preserves_api_keys(self, env):
        from cognitrix.app_control.active_view import turn_active_view
        from cognitrix.common.secret_box import seal
        from cognitrix.models.voice_settings import VoiceSettings

        member = await _user('Member', 'voice@example.com', role='member')
        sealed_keys = seal(json.dumps({'openai': 'sk-proj-keepme1234567890'}))
        await VoiceSettings(user_id=str(member.id), provider='openai', model='whisper-1', api_keys=sealed_keys).save()

        emitted: list[dict] = []
        av_token = turn_active_view.set({'voice_read_aloud': False})
        try:
            with _as(member, emitted=emitted):
                res = await manage_settings.run(action='set_voice', provider='local', model='small', read_aloud=True)
        finally:
            turn_active_view.reset(av_token)
        assert res.outcome.status == 'success', res.outcome.text
        assert len(res.outcome.notices) == 2
        assert any(e['action'] == 'set_ui' and e['payload']['key'] == 'voiceReadAloud' and e['payload']['value'] is True for e in emitted)

        row = await VoiceSettings.find_one({'user_id': str(member.id)})
        assert row.provider == 'local'
        assert row.model == 'small'
        assert row.api_keys == sealed_keys

        # Undo restores provider/model while keeping sealed api_keys untouched (LIFO across both notices)
        assert res.outcome.undo == res.outcome.notices[0]
        ui_undo = await execute_undo(res.outcome.notices[1]['undo_id'], user_id=str(member.id), is_admin=False)
        assert ui_undo['status'] == 'undone'
        assert ui_undo['ui_actions'] == [
            {'action': 'set_ui', 'payload': {'key': 'voiceReadAloud', 'value': False, 'previous': True}}
        ]
        await execute_undo(res.outcome.notices[0]['undo_id'], user_id=str(member.id), is_admin=False)
        reverted = await VoiceSettings.find_one({'user_id': str(member.id)})
        assert reverted.provider == 'openai'
        assert reverted.model == 'whisper-1'
        assert reverted.api_keys == sealed_keys

    @pytest.mark.asyncio
    async def test_read_aloud_and_sidebar_snapshot_actual_client_state(self, env):
        from cognitrix.app_control.active_view import turn_active_view
        from cognitrix.tools.app_control.ui_tool import manage_app_ui

        member = await _user('Member', 'ui-pref-snap@example.com', role='member')

        # Already enabled in active_view -> no-op, no bogus Undo record
        emitted: list[dict] = []
        tok = turn_active_view.set({'voice_read_aloud': True, 'sidebar_open': False})
        try:
            with _as(member, emitted=emitted):
                noop_voice = await manage_settings.run(action='set_voice', read_aloud=True)
                noop_ui_voice = await manage_app_ui.run(action='set_ui', key='voice_read_aloud', value=True)
                noop_sidebar = await manage_app_ui.run(action='set_ui', key='sidebarOpen', value=False)
        finally:
            turn_active_view.reset(tok)
        assert noop_voice.outcome.status == 'success' and noop_voice.outcome.undo is None
        assert noop_ui_voice.outcome.status == 'success' and noop_ui_voice.outcome.undo is None
        assert noop_sidebar.outcome.status == 'success' and noop_sidebar.outcome.undo is None
        assert not any(e['action'] == 'set_ui' for e in emitted)
        assert (await AppControlUndo.find({'user_id': str(member.id)}) or []) == []

        # Changing sidebarOpen from False -> True records actual previous=False and undoes back to False
        emitted2: list[dict] = []
        tok2 = turn_active_view.set({'sidebar_open': False})
        try:
            with _as(member, emitted=emitted2):
                changed = await manage_app_ui.run(action='set_ui', key='sidebarOpen', value=True)
        finally:
            turn_active_view.reset(tok2)
        assert changed.outcome.status == 'success' and changed.outcome.undo is not None
        undone = await execute_undo(changed.outcome.undo['undo_id'], user_id=str(member.id), is_admin=False)
        assert undone['ui_actions'] == [
            {'action': 'set_ui', 'payload': {'key': 'sidebarOpen', 'value': False, 'previous': True}}
        ]

        # When client omits active_view state, emit set_ui without fabricating a bogus Undo record
        emitted3: list[dict] = []
        with _as(member, emitted=emitted3):
            unknown = await manage_app_ui.run(action='set_ui', key='voice_read_aloud', value=True)
        assert unknown.outcome.status == 'success' and unknown.outcome.undo is None
        assert any(e['action'] == 'set_ui' and e['payload'] == {'key': 'voiceReadAloud', 'value': True} for e in emitted3)

    @pytest.mark.asyncio
    async def test_set_voice_atomicity_no_partial_mutation_on_error(self, env):
        from cognitrix.models.voice_settings import VoiceSettings

        member = await _user('Member', 'voice-atomic@example.com', role='member')
        await VoiceSettings(user_id=str(member.id), provider='openai', model='whisper-1', api_keys='').save()

        emitted: list[dict] = []
        with _as(member, emitted=emitted):
            bad_model = await manage_settings.run(
                action='set_voice',
                provider='local',
                model='not-a-whisper-size',
                read_aloud=True,
            )
            bad_read_aloud = await manage_settings.run(
                action='set_voice',
                values={'provider': 'local', 'model': 'small', 'read_aloud': 'not-a-bool'},
            )
        assert bad_model.outcome.status == 'error'
        assert bad_model.outcome.error.code == 'invalid_model'
        assert bad_read_aloud.outcome.status == 'error'
        assert bad_read_aloud.outcome.error.code == 'invalid_value'
        assert emitted == []
        row = await VoiceSettings.find_one({'user_id': str(member.id)})
        assert row.provider == 'openai'
        assert row.model == 'whisper-1'
        assert (await AppControlUndo.all() or []) == []

    @pytest.mark.asyncio
    async def test_set_language_emits_set_ui_and_undo(self, env):
        from cognitrix.app_control.active_view import turn_active_view

        member = await _user('Member', 'lang@example.com', role='member')
        emitted: list[dict] = []

        tok = turn_active_view.set({'route': '/home', 'language': 'fr'})
        try:
            with _as(member, emitted=emitted):
                bad = await manage_settings.run(action='set_language', language='de')
                assert bad.outcome.status == 'error'

                # Already French -> no-op, no set_ui, no undo
                same = await manage_settings.run(action='set_language', language='fr')
                assert same.outcome.status == 'success'
                assert same.outcome.undo is None
                assert emitted == []

                # French -> Spanish snapshots actual active_view language ('fr'), not 'en'
                res = await manage_settings.run(action='set_language', language='es')
        finally:
            turn_active_view.reset(tok)

        assert res.outcome.status == 'success'
        assert any(
            e['action'] == 'set_ui'
            and e['payload']['key'] == 'language'
            and e['payload']['value'] == 'es'
            and e['payload']['previous'] == 'fr'
            for e in emitted
        )

        undo_res = await execute_undo(res.outcome.undo['undo_id'], user_id=str(member.id), is_admin=False)
        assert undo_res['status'] == 'undone'
        assert undo_res['ui_actions'] == [
            {'action': 'set_ui', 'payload': {'key': 'language', 'value': 'fr', 'previous': 'es'}}
        ]

        # When prior language is unavailable (no active_view.language and no values.previous),
        # apply set_ui without recording an undo entry or fabricating previous='en'.
        emitted_no_view: list[dict] = []
        with _as(member, emitted=emitted_no_view):
            res_no_prev = await manage_settings.run(action='set_language', language='fr')
        assert res_no_prev.outcome.status == 'success'
        assert res_no_prev.outcome.undo is None
        assert res_no_prev.outcome.notices == []
        set_ui_events = [e for e in emitted_no_view if e['action'] == 'set_ui']
        assert len(set_ui_events) == 1
        assert set_ui_events[0]['payload'] == {'key': 'language', 'value': 'fr'}

    @pytest.mark.asyncio
    async def test_set_speed_admin_only_and_undo_and_drift(self, env):
        admin = await _user('Admin', 'admin@example.com', role='admin')
        member = await _user('Member', 'member@example.com', role='member')

        with _as(member):
            denied = await manage_settings.run(action='set_speed', speed='fast')
            assert denied.outcome.status == 'denied'
            assert denied.outcome.error.code == 'admin_required'

        with _as(admin):
            # Non-speed safety key refused here
            wrong = await manage_settings.run(action='set_speed', values={'COGNITRIX_SAFETY_COUNTDOWN_S': 0})
            assert wrong.outcome.status == 'error'

            res = await manage_settings.run(action='set_speed', speed='fast')
            assert res.outcome.status == 'success'
            assert app_settings.get('COGNITRIX_MODEL_SPEED') == 'fast'

        # External edit causes UndoStale on drift check
        app_settings.set_many({'COGNITRIX_MODEL_SPEED': 'ultrafast'})
        with pytest.raises(UndoStale):
            await execute_undo(res.outcome.undo['undo_id'], user_id=str(admin.id), is_admin=True)

        # Force undo reverts cleanly
        forced = await execute_undo(res.outcome.undo['undo_id'], user_id=str(admin.id), is_admin=True, force=True)
        assert forced['status'] == 'undone'
        assert app_settings.get('COGNITRIX_MODEL_SPEED', '') == ''

    @pytest.mark.asyncio
    async def test_shell_rules_add_remove_and_undo_round_trip(self, env):
        from cognitrix.safety import command_rules

        member = await _user('Member', 'shell@example.com', role='member')
        with _as(member):
            # Disallowed dangerous / chained commands refused
            bad1 = await manage_settings.run(action='add_shell_rule', command='rm -rf /tmp/x')
            assert bad1.outcome.status == 'error'
            bad2 = await manage_settings.run(action='add_shell_rule', command='git status && id')
            assert bad2.outcome.status == 'error'

            added = await manage_settings.run(action='add_shell_rule', command='git status')
            assert added.outcome.status == 'success'
            rule_id = json.loads(added.outcome.text)['rule']['id']

            removed = await manage_settings.run(action='remove_shell_rule', rule_id=rule_id)
            assert removed.outcome.status == 'success'
            assert await command_rules.rules_of(str(member.id)) == []

        undo_res = await execute_undo(removed.outcome.undo['undo_id'], user_id=str(member.id), is_admin=False)
        assert undo_res['status'] == 'undone'
        restored = await command_rules.rules_of(str(member.id))
        assert len(restored) == 1
        assert restored[0].prefix == 'git status'

    @pytest.mark.asyncio
    async def test_tier2_safety_folders_signup_and_agent_permissions(self, env, tmp_path):
        from cognitrix.models.agent import Agent
        from cognitrix.providers.base import LLM

        admin = await _user('Admin', 'admin@example.com', role='admin')
        member = await _user('Member', 'member@example.com', role='member')
        allowed_dir = tmp_path / 'projects_dir'
        allowed_dir.mkdir()

        # Non-admin denied for safety, allowed_folders, signup_or_auth
        with _as(member):
            assert (await manage_settings.run(action='set_safety', values={'COGNITRIX_SHELL_MODE': 'allowlist'})).outcome.status == 'denied'
            assert (await manage_settings.run(action='set_allowed_folders', folders=[str(allowed_dir)])).outcome.status == 'denied'
            assert (await manage_settings.run(action='set_signup_or_auth', values={'COGNITRIX_ALLOW_SIGNUP': '0'})).outcome.status == 'denied'

        with _as(admin):
            r_safe = await manage_settings.run(
                action='set_safety',
                values={
                    'COGNITRIX_REVIEWER': 'unattended',
                    'COGNITRIX_SHELL_MODE': 'allowlist',
                    'COGNITRIX_SAFETY_COUNTDOWN_S': 5,
                    'COGNITRIX_WEBFETCH_ALLOW_PRIVATE': True,
                },
            )
            assert r_safe.outcome.status == 'success', r_safe.outcome.text
            assert app_settings.get('COGNITRIX_SHELL_MODE') == 'allowlist'
            assert app_settings.get('COGNITRIX_SAFETY_COUNTDOWN_S') == '5'

            r_bad_dir = await manage_settings.run(action='set_allowed_folders', folders=[str(tmp_path / 'does_not_exist')])
            assert r_bad_dir.outcome.status == 'error'

            r_dir = await manage_settings.run(action='set_allowed_folders', folders=[str(allowed_dir)])
            assert r_dir.outcome.status == 'success', r_dir.outcome.text
            assert str(allowed_dir.resolve()) in app_settings.get('COGNITRIX_ALLOWED_FOLDERS')

            r_auth = await manage_settings.run(
                action='set_signup_or_auth',
                values={'COGNITRIX_ALLOW_SIGNUP': '0', 'COGNITRIX_PASSKEYS': False},
            )
            assert r_auth.outcome.status == 'success', r_auth.outcome.text
            assert app_settings.get('COGNITRIX_ALLOW_SIGNUP') == '0'

        # Agent permissions: tightening (Tier 1 + undo) vs widening (Tier 2) vs foreign forbidden
        agent = Agent(
            name='Helper',
            owner_id=str(member.id),
            llm=LLM(provider='ollama'),
            system_prompt='Help',
            permission_level='auto',
        )
        await agent.save()

        with _as(member):
            tight = await manage_settings.run(
                action='set_agent_permissions',
                agent_id=str(agent.id),
                permission_level='ask',
                tool_permissions={'bash': 'deny'},
            )
            assert tight.outcome.status == 'success', tight.outcome.text
            assert tight.outcome.undo is not None
            reloaded = await Agent.get(str(agent.id))
            assert reloaded.permission_level == 'ask'
            assert reloaded.tool_permissions == {'bash': 'deny'}

        await execute_undo(tight.outcome.undo['undo_id'], user_id=str(member.id), is_admin=False)
        reverted = await Agent.get(str(agent.id))
        assert reverted.permission_level == 'auto'
        assert reverted.tool_permissions == {}

        # Foreign user cannot edit member's private agent
        with _as(admin):
            foreign = await manage_settings.run(
                action='set_agent_permissions',
                agent_id=str(agent.id),
                permission_level='ask',
            )
            assert foreign.outcome.status == 'error'


# ------------------------------------------------ manage_usage Tier 0 / 1 / 2


class TestManageUsage:
    @pytest.mark.asyncio
    async def test_tier0_reads_in_web_and_task_turns(self, env, monkeypatch):
        from cognitrix import usage
        from cognitrix.api.routes import providers as providers_route
        from cognitrix.providers import saved_keys
        from cognitrix.usage import harness_limits

        admin = await _user('Admin', 'admin@example.com', role='admin')
        uid = str(admin.id)

        await usage.add(uid, 'agent-1', 'openai', 'gpt-5', {'prompt_tokens': 1000, 'completion_tokens': 500})
        saved_keys.set_saved_key('openai', 'sk-proj-TestKeyForHealth1234')
        held = harness_limits.add_waiting(
            user_key=uid,
            session_id='sess-1',
            agent_id='agent-1',
            text='Retry this message',
            at=datetime.now(UTC) + timedelta(minutes=10),
            provider='codex',
            model='gpt-5',
        )

        async def fake_probe(prov: str):
            return {'ok': True, 'message': f'{prov} ok'}

        monkeypatch.setattr(providers_route, '_async_probe', fake_probe)

        # Web turn reads
        with _as(admin):
            u_day = await manage_usage.run(action='get_usage', days=7, group_by='day')
            assert u_day.outcome.status == 'success'
            assert json.loads(u_day.outcome.text)['total']['prompt_tokens'] == 1000

            u_agent = await manage_usage.run(action='get_usage', group_by='agent')
            assert len(json.loads(u_agent.outcome.text)['by_agent']) == 1

            u_model = await manage_usage.run(action='get_usage', group_by='model')
            assert json.loads(u_model.outcome.text)['by_model'][0]['model'] == 'gpt-5'

            lim = await manage_usage.run(action='get_limits_and_budgets')
            assert lim.outcome.status == 'success'
            assert 'swarm_settings' in json.loads(lim.outcome.text)

            ph = await manage_usage.run(action='provider_health', provider='openai', probe=True)
            assert ph.outcome.status == 'success'
            ph_data = json.loads(ph.outcome.text)
            assert ph_data['providers'][0]['probe'] == {'ok': True, 'message': 'openai ok'}
            assert 'sk-proj-TestKeyForHealth1234' not in ph.outcome.text

            hm = await manage_usage.run(action='list_held_messages')
            assert hm.outcome.status == 'success'
            assert json.loads(hm.outcome.text)['waiting'][0]['id'] == held['id']

        # Task turn: Tier 0 reads succeed on manage_usage, writes denied, manage_settings denied
        ec_tok = set_execution_context(ToolExecutionContext(user_id=uid, run_id='run-1'))
        task_tok = task_turn_ctx.set({'run_id': 'run-1', 'user_id': uid})
        try:
            for act in ('get_usage', 'get_limits_and_budgets', 'provider_health', 'list_held_messages'):
                r = await manage_usage.run(action=act, interface='task')
                assert r.outcome.status == 'success', f'{act} failed: {r.outcome.text}'

            r_write = await manage_usage.run(action='set_helper_caps', max_workers=3, interface='task')
            assert r_write.outcome.status == 'denied'

            r_settings = await manage_settings.run(action='get_settings', interface='task')
            assert r_settings.outcome.status == 'denied'
        finally:
            task_turn_ctx.reset(task_tok)
            reset_execution_context(ec_tok)

    @pytest.mark.asyncio
    async def test_set_helper_caps_personal_and_admin_undo(self, env):
        from cognitrix.swarms import service as swarm_service

        admin = await _user('Admin', 'admin@example.com', role='admin')
        member = await _user('Member', 'member@example.com', role='member')

        # Member can adjust personal swarm caps and undo; denied for max_helpers
        with _as(member):
            res = await manage_usage.run(action='set_helper_caps', concurrency=3, max_workers=12)
            assert res.outcome.status == 'success', res.outcome.text
            cur = await swarm_service.get_settings(str(member.id))
            assert cur.concurrency == 3
            assert cur.max_workers == 12

            denied = await manage_usage.run(action='set_helper_caps', max_helpers=5)
            assert denied.outcome.status == 'denied'
            assert denied.outcome.error.code == 'admin_required'

        await execute_undo(res.outcome.undo['undo_id'], user_id=str(member.id), is_admin=False)
        reverted = await swarm_service.get_settings(str(member.id))
        assert reverted.concurrency != 3 or reverted.max_workers != 12

        # Admin can adjust COGNITRIX_MAX_HELPERS and undo
        with _as(admin):
            adm_res = await manage_usage.run(action='set_helper_caps', max_helpers=6)
            assert adm_res.outcome.status == 'success'
            assert app_settings.get('COGNITRIX_MAX_HELPERS') == '6'

        await execute_undo(adm_res.outcome.undo['undo_id'], user_id=str(admin.id), is_admin=True)
        assert app_settings.get('COGNITRIX_MAX_HELPERS', '') == ''

    @pytest.mark.asyncio
    async def test_set_helper_caps_token_budget_undo_survives_secret_redaction(self, env):
        from cognitrix.swarms import service as swarm_service

        member = await _user('BudgetMember', 'budget-member@example.com', role='member')
        uid = str(member.id)
        original_budget = (await swarm_service.get_settings(uid)).token_budget
        new_budget = 250_000 if original_budget != 250_000 else 300_000

        with _as(member):
            res = await manage_usage.run(action='set_helper_caps', token_budget=new_budget)
        assert res.outcome.status == 'success', res.outcome.text
        assert (await swarm_service.get_settings(uid)).token_budget == new_budget

        # Undo restores the exact original token_budget (never redacted to '***').
        undo_res = await execute_undo(res.outcome.undo['undo_id'], user_id=uid, is_admin=False)
        assert undo_res['status'] == 'undone'
        assert (await swarm_service.get_settings(uid)).token_budget == original_budget

        # Subsequent edit to token_budget triggers drift detection (UndoStale).
        with _as(member):
            res2 = await manage_usage.run(action='set_helper_caps', token_budget=new_budget)
        assert res2.outcome.status == 'success'
        await swarm_service.save_settings(uid, {'token_budget': new_budget + 50_000})
        with pytest.raises(UndoStale):
            await execute_undo(res2.outcome.undo['undo_id'], user_id=uid, is_admin=False)

    @pytest.mark.asyncio
    async def test_set_helper_caps_atomicity_and_multi_notice_lifo_undo(self, env, monkeypatch):
        from cognitrix.swarms import service as swarm_service
        from cognitrix.tools.app_control import usage_tool

        admin = await _user('Admin', 'caps-atomic@example.com', role='admin')
        uid = str(admin.id)
        initial = swarm_service.public_settings(await swarm_service.get_settings(uid))

        # 1. Invalid max_helpers must NOT mutate personal swarm caps or write undo rows
        with _as(admin):
            bad_max = await manage_usage.run(action='set_helper_caps', concurrency=3, max_helpers=99)
        assert bad_max.outcome.status == 'error'
        assert bad_max.outcome.error.code == 'invalid_value'
        assert swarm_service.public_settings(await swarm_service.get_settings(uid))['concurrency'] == initial['concurrency']
        assert app_settings.get('COGNITRIX_MAX_HELPERS', '') == ''
        assert (await AppControlUndo.all() or []) == []

        # 2. Invalid personal setting must NOT mutate COGNITRIX_MAX_HELPERS or write undo rows
        with _as(admin):
            bad_personal = await manage_usage.run(action='set_helper_caps', worker_effort='bogus', max_helpers=6)
        assert bad_personal.outcome.status == 'error'
        assert app_settings.get('COGNITRIX_MAX_HELPERS', '') == ''
        assert (await AppControlUndo.all() or []) == []

        # 3. Failure while applying COGNITRIX_MAX_HELPERS rolls back personal caps cleanly
        async def fail_apply(_changes):
            raise ValueError('simulated write validation failure')

        monkeypatch.setattr(usage_tool, '_apply_app_settings_changes', fail_apply)
        with _as(admin):
            rolled_back = await manage_usage.run(action='set_helper_caps', concurrency=3, max_helpers=6)
        assert rolled_back.outcome.status == 'error'
        assert rolled_back.outcome.error.code == 'invalid_value'
        assert swarm_service.public_settings(await swarm_service.get_settings(uid))['concurrency'] == initial['concurrency']
        assert (await AppControlUndo.all() or []) == []
        monkeypatch.undo()

        # 4. Both valid: returns 2 notices with undo == notices[0], and LIFO undo reverts both
        with _as(admin):
            both = await manage_usage.run(action='set_helper_caps', concurrency=3, max_helpers=6)
        assert both.outcome.status == 'success', both.outcome.text
        assert len(both.outcome.notices) == 2
        assert both.outcome.undo == both.outcome.notices[0]
        assert (await swarm_service.get_settings(uid)).concurrency == 3
        assert app_settings.get('COGNITRIX_MAX_HELPERS') == '6'

        for notice in reversed(both.outcome.notices):
            res_u = await execute_undo(notice['undo_id'], user_id=uid, is_admin=True)
            assert res_u['status'] == 'undone'
        assert app_settings.get('COGNITRIX_MAX_HELPERS', '') == ''
        assert swarm_service.public_settings(await swarm_service.get_settings(uid))['concurrency'] == initial['concurrency']

    @pytest.mark.asyncio
    async def test_set_backup_model_admin_only_and_undo(self, env):
        admin = await _user('Admin', 'admin@example.com', role='admin')
        member = await _user('Member', 'member@example.com', role='member')

        with _as(member):
            assert (await manage_usage.run(action='set_backup_model', backup_model='openai:gpt-5')).outcome.status == 'denied'

        with _as(admin):
            bad = await manage_usage.run(action='set_backup_model', backup_model='not-valid-format')
            assert bad.outcome.status == 'error'

            res = await manage_usage.run(action='set_backup_model', backup_on=True, backup_model='anthropic:claude-sonnet-5-6')
            assert res.outcome.status == 'success', res.outcome.text
            assert app_settings.get('COGNITRIX_BACKUP_MODEL') == 'anthropic:claude-sonnet-5-6'

        await execute_undo(res.outcome.undo['undo_id'], user_id=str(admin.id), is_admin=True)
        assert app_settings.get('COGNITRIX_BACKUP_MODEL', '') == ''

    @pytest.mark.asyncio
    async def test_lower_spending_cap_rejects_increases_and_undo_round_trip(self, env):
        from cognitrix.usage import caps

        admin = await _user('Admin', 'admin@example.com', role='admin')
        member = await _user('Member', 'member@example.com', role='member')
        target = str(member.id)

        # Member denied
        with _as(member):
            assert (await manage_usage.run(action='lower_spending_cap', monthly_cost=20)).outcome.status == 'denied'

        # Seed existing cap of $100 / 1_000_000 tokens
        await caps.save(target, mode='custom', monthly_cost=100.0, monthly_tokens=1_000_000, by=str(admin.id))

        with _as(admin):
            # Strictly rejects raising, equal, removing (0), sub-cent rounding to 0, or switching mode
            assert (await manage_usage.run(action='lower_spending_cap', target_user_id=target, monthly_cost=150)).outcome.status == 'denied'
            assert (await manage_usage.run(action='lower_spending_cap', target_user_id=target, monthly_cost=100)).outcome.status == 'denied'
            assert (await manage_usage.run(action='lower_spending_cap', target_user_id=target, monthly_cost=0)).outcome.status == 'denied'
            sub_cent = (await manage_usage.run(action='lower_spending_cap', target_user_id=target, monthly_cost=0.001)).outcome
            assert sub_cent.status == 'denied' and sub_cent.error.code == 'cannot_remove_cap'
            sub_cent2 = (await manage_usage.run(action='lower_spending_cap', target_user_id=target, monthly_cost=0.004)).outcome
            assert sub_cent2.status == 'denied' and sub_cent2.error.code == 'cannot_remove_cap'
            assert (await caps.get_row(target)).monthly_cost == 100.0
            assert (await manage_usage.run(action='lower_spending_cap', target_user_id=target, monthly_tokens=2_000_000)).outcome.status == 'denied'
            assert (await manage_usage.run(action='lower_spending_cap', target_user_id=target, monthly_tokens=0)).outcome.status == 'denied'
            assert (await manage_usage.run(action='lower_spending_cap', target_user_id=target, mode='none', monthly_cost=50)).outcome.status == 'denied'

            # Lowering succeeds and preserves untouched token cap
            lowered = await manage_usage.run(action='lower_spending_cap', target_user_id=target, monthly_cost=40)
            assert lowered.outcome.status == 'success', lowered.outcome.text
            row = await caps.get_row(target)
            assert row.monthly_cost == 40.0
            assert row.monthly_tokens == 1_000_000

        # Undo restores previous $100 cap
        await execute_undo(lowered.outcome.undo['undo_id'], user_id=str(admin.id), is_admin=True)
        restored = await caps.get_row(target)
        assert restored.monthly_cost == 100.0
        assert restored.monthly_tokens == 1_000_000

        # Tier 2 set_spending_cap can raise or remove cap (Admin only)
        with _as(member):
            assert (await manage_usage.run(action='set_spending_cap', target_user_id=target, mode='none')).outcome.status == 'denied'

        with _as(admin):
            raised = await manage_usage.run(action='set_spending_cap', target_user_id=target, mode='custom', monthly_cost=250)
            assert raised.outcome.status == 'success'
            assert (await caps.get_row(target)).monthly_cost == 250.0

    @pytest.mark.asyncio
    async def test_cancel_held_message_and_undo_round_trip(self, env):
        from cognitrix.usage import harness_limits

        member = await _user('Member', 'held@example.com', role='member')
        uid = str(member.id)
        item = harness_limits.add_waiting(
            user_key=uid,
            session_id='sess-h',
            agent_id='agent-h',
            text='Send after reset',
            at=datetime.now(UTC) + timedelta(minutes=20),
            provider='codex',
            model='gpt-5',
        )

        with _as(member):
            res = await manage_usage.run(action='cancel_held_message', item_id=item['id'])
        assert res.outcome.status == 'success', res.outcome.text
        assert harness_limits.waiting_for(uid) == []

        undo_res = await execute_undo(res.outcome.undo['undo_id'], user_id=uid, is_admin=False)
        assert undo_res['status'] == 'undone'
        after = harness_limits.waiting_for(uid)
        assert len(after) == 1
        assert after[0]['id'] == item['id']
        assert after[0]['text'] == 'Send after reset'


# ------------------------------------------------ caller-origin denials


class TestCallerOriginDenials:
    @pytest.mark.asyncio
    async def test_worker_channel_apikey_guest_and_incognito_denials(self, env):
        admin = await _user('Admin', 'origin@example.com', role='admin')

        # 1. Swarm worker denied for both reads and writes
        with _as(admin):
            w_tok = worker_scope.set(Scope(frozenset({'read'}), ()))
            try:
                assert (await manage_settings.run(action='get_settings')).outcome.status == 'denied'
                assert (await manage_usage.run(action='get_usage')).outcome.status == 'denied'
            finally:
                worker_scope.reset(w_tok)

        # 2. External channel denied
        with _as(admin, web_patch={'origin': 'channel:telegram'}):
            assert (await manage_settings.run(action='get_settings')).outcome.status == 'denied'
            assert (await manage_usage.run(action='get_usage')).outcome.status == 'denied'

        # 3. API key denied
        with _as(admin, api_key_id='key-123'):
            assert (await manage_settings.run(action='get_settings')).outcome.status == 'denied'
            assert (await manage_usage.run(action='get_usage')).outcome.status == 'denied'

        # 4. Guest denied
        with _as(admin):
            g_tok = permissions.guest_run.set(True)
            try:
                assert (await manage_settings.run(action='get_settings')).outcome.status == 'denied'
                assert (await manage_usage.run(action='get_usage')).outcome.status == 'denied'
            finally:
                permissions.guest_run.reset(g_tok)

        # 5. Incognito: Tier 0 reads allowed, Tier 1 writes denied
        with _as(admin, web_patch={'incognito': True}):
            assert (await manage_settings.run(action='get_settings')).outcome.status == 'success'
            assert (await manage_usage.run(action='get_usage')).outcome.status == 'success'
            assert (await manage_settings.run(action='set_language', language='es')).outcome.status == 'denied'
            assert (await manage_usage.run(action='set_helper_caps', max_workers=4)).outcome.status == 'denied'


# ------------------------------------------------ templates.py grants & prompt upgrade


class TestTemplatesUpgradeAndGrants:
    def test_grants_contains_all_six_app_control_tools(self):
        from cognitrix.agents import templates

        grants = templates._grants()
        assert 'app_control' in grants
        assert grants['app_control'] == TOOL_NAMES
        assert set(grants['app_control']) == {
            'manage_settings',
            'manage_usage',
            'manage_connections',
            'manage_skills',
            'manage_app_ui',
            'manage_system',
        }

    def test_default_prompt_has_controlling_cognitrix_and_upgrades_earlier_prompts(self):
        from cognitrix.agents.templates import (
            _EARLIER_DEFAULT_PROMPTS,
            DEFAULT_ASSISTANT_PROMPT,
            default_assistant_prompt,
            upgraded_default_prompt,
        )

        assert '## Controlling Cognitrix' in DEFAULT_ASSISTANT_PROMPT
        assert 'Manage Settings' in DEFAULT_ASSISTANT_PROMPT
        assert 'Manage Usage' in DEFAULT_ASSISTANT_PROMPT
        assert 'summon_settings_widget' in DEFAULT_ASSISTANT_PROMPT

        # Exact previous prompt archived verbatim does not have the new section and upgrades cleanly
        assert '## Controlling Cognitrix' not in _EARLIER_DEFAULT_PROMPTS[-1]
        assert 'audit-changes skill' in _EARLIER_DEFAULT_PROMPTS[-1]

        for earlier in _EARLIER_DEFAULT_PROMPTS:
            stored = earlier.replace('{user_name}', 'Ada')
            assert upgraded_default_prompt(stored) == default_assistant_prompt('Ada')

        # Idempotent on current prompt and never overwrites user edits
        current = default_assistant_prompt('Ada')
        assert upgraded_default_prompt(current) is None
        assert upgraded_default_prompt(current + '\nAlways reply in haiku.') is None
