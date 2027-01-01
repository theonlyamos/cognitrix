"""Tests for Speed & Skydive app settings registry and API route contracts."""
import asyncio
import contextvars
import json
import sys
import types
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from odbms import DBMS

from cognitrix import app_settings
from cognitrix.api.routes import agents as agent_routes
from cognitrix.api.routes import team_chat as team_chat_routes
from cognitrix.common.security import AuthContext, get_auth_context, get_current_user, jwt_only
from cognitrix.config import _ensure_schema
from cognitrix.providers import base as providers_base
from cognitrix.sessions import runs as chat_runs
from cognitrix.sessions.base import Session
from cognitrix.teams.base import Team


def _ctx(user_id: str = 'u1', role: str = 'admin') -> AuthContext:
    return AuthContext(
        user=SimpleNamespace(id=user_id, email=f'{user_id}@example.com', role=role),
        api_key=None,
    )


def _llm_payload(**overrides) -> dict:
    return {
        'provider': 'openai',
        'model': 'gpt-5.4-mini',
        'base_url': 'http://x',
        'api_key': 'sk-test-key',
        **overrides,
    }


def _agent_payload(**overrides) -> dict:
    return {
        'name': 'Speed Helper',
        'system_prompt': 'Be fast and accurate.',
        'llm': _llm_payload(),
        **overrides,
    }


@pytest.fixture
def settings_store(monkeypatch, tmp_path):
    monkeypatch.setattr(app_settings, 'settings_file', lambda: tmp_path / 'app_settings.json')
    monkeypatch.setattr(app_settings, '_env_fallback', False)
    monkeypatch.setattr(app_settings, '_cache', None)
    monkeypatch.setattr(app_settings, '_overrides', {})
    return tmp_path / 'app_settings.json'


@pytest.fixture
def api_client(tmp_path):
    async def init_db():
        await DBMS.initialize_async('sqlite', database=str(tmp_path / 'speed_routes.db'))
        await _ensure_schema()

    asyncio.run(init_db())
    app = FastAPI()
    app.include_router(agent_routes.agents_api)
    app.include_router(agent_routes.agents_invoke_api)
    app.include_router(team_chat_routes.team_chat_api)
    ctx = _ctx()
    app.dependency_overrides[get_auth_context] = lambda: ctx
    app.dependency_overrides[get_current_user] = lambda: ctx.user
    app.dependency_overrides[jwt_only] = lambda: ctx
    return TestClient(app)


# ── App Settings Registry ────────────────────────────────────────────────


EXPECTED_SETTINGS = {
    'COGNITRIX_MODEL_SPEED': ('select', 'standard', ('standard', 'fast', 'ultrafast')),
    'COGNITRIX_ACTION_PACING': ('select', 'balanced', ('deliberate', 'balanced', 'fast')),
    'COGNITRIX_FAST_HANDS': ('toggle', 'true', ()),
    'COGNITRIX_FAST_HANDS_MODEL': ('text', '', ()),
    'COGNITRIX_OPENAI_RESPONSES_WS': ('toggle', 'true', ()),
    'COGNITRIX_PREDICTED_OUTPUTS': ('toggle', 'true', ()),
    'COGNITRIX_TEMPLATED_REPLIES': ('toggle', 'true', ()),
    'COGNITRIX_SPECULATIVE_LOOKUPS': ('toggle', 'true', ()),
    'COGNITRIX_SAFETY_COUNTDOWN_S': ('number', '3', ()),
    'COGNITRIX_SCREEN_STREAM_FPS': ('number', '5', ()),
    'COGNITRIX_QUICK_ASK_FAST_MODEL': ('toggle', 'true', ()),
    'COGNITRIX_QUICK_ASK_PREFER_HARNESS': ('toggle', 'true', ()),
    'COGNITRIX_QUICK_ASK_MODEL': ('text', '', ()),
    'COGNITRIX_QUICK_ASK_DIRECT_COMPUTER': ('toggle', 'true', ()),
    'COGNITRIX_QUICK_ASK_AUTO_ESCALATE_VISION': ('toggle', 'true', ()),
}


def test_speed_and_computer_use_settings_registered_on_valid_page(settings_store):
    reg = app_settings.registry()
    valid_pages = {'models', 'people', 'apps', 'computers', 'notifications', 'tailscale', 'advanced'}
    assert {s.page for s in reg.values()} == valid_pages

    for name, (kind, default, options) in EXPECTED_SETTINGS.items():
        assert name in reg, f'{name} missing from app_settings registry'
        spec = reg[name]
        assert spec.group == 'Speed and computer use'
        assert spec.page in valid_pages
        assert spec.kind == kind
        assert spec.default == default
        if options:
            assert tuple(v for v, _ in spec.options) == options

    groups = app_settings.describe('advanced')
    speed_group = next(g for g in groups if g['title'] == 'Speed and computer use')
    assert {row['name'] for row in speed_group['settings']} == set(EXPECTED_SETTINGS)


def test_speed_settings_validation_and_persistence(settings_store):
    app_settings.set_many({
        'COGNITRIX_MODEL_SPEED': 'fast',
        'COGNITRIX_ACTION_PACING': 'deliberate',
        'COGNITRIX_FAST_HANDS': False,
        'COGNITRIX_FAST_HANDS_MODEL': 'anthropic:claude-haiku-5-5',
        'COGNITRIX_OPENAI_RESPONSES_WS': False,
        'COGNITRIX_PREDICTED_OUTPUTS': True,
        'COGNITRIX_TEMPLATED_REPLIES': False,
        'COGNITRIX_SPECULATIVE_LOOKUPS': True,
        'COGNITRIX_SAFETY_COUNTDOWN_S': '2.5',
        'COGNITRIX_SCREEN_STREAM_FPS': '10',
        'COGNITRIX_QUICK_ASK_FAST_MODEL': False,
        'COGNITRIX_QUICK_ASK_MODEL': 'anthropic:claude-haiku-5-5',
        'COGNITRIX_QUICK_ASK_DIRECT_COMPUTER': False,
        'COGNITRIX_QUICK_ASK_AUTO_ESCALATE_VISION': False,
    })
    assert app_settings.get('COGNITRIX_MODEL_SPEED') == 'fast'
    assert app_settings.get('COGNITRIX_ACTION_PACING') == 'deliberate'
    assert app_settings.get_bool('COGNITRIX_FAST_HANDS', True) is False
    assert app_settings.get('COGNITRIX_FAST_HANDS_MODEL') == 'anthropic:claude-haiku-5-5'
    assert app_settings.get_bool('COGNITRIX_OPENAI_RESPONSES_WS', True) is False
    assert app_settings.get_bool('COGNITRIX_PREDICTED_OUTPUTS', False) is True
    assert app_settings.get_bool('COGNITRIX_TEMPLATED_REPLIES', True) is False
    assert app_settings.get_bool('COGNITRIX_SPECULATIVE_LOOKUPS', False) is True
    assert app_settings.get('COGNITRIX_SAFETY_COUNTDOWN_S') == '2.5'
    assert app_settings.get('COGNITRIX_SCREEN_STREAM_FPS') == '10'
    assert app_settings.get_bool('COGNITRIX_QUICK_ASK_FAST_MODEL', True) is False
    assert app_settings.get('COGNITRIX_QUICK_ASK_MODEL') == 'anthropic:claude-haiku-5-5'
    assert app_settings.get_bool('COGNITRIX_QUICK_ASK_DIRECT_COMPUTER', True) is False
    assert app_settings.get_bool('COGNITRIX_QUICK_ASK_AUTO_ESCALATE_VISION', True) is False

    with pytest.raises(ValueError, match='choices'):
        app_settings.set_many({'COGNITRIX_MODEL_SPEED': 'ludicrous'})
    with pytest.raises(ValueError, match='choices'):
        app_settings.set_many({'COGNITRIX_ACTION_PACING': 'instant'})
    with pytest.raises(ValueError, match='number'):
        app_settings.set_many({'COGNITRIX_SAFETY_COUNTDOWN_S': 'soon'})
    with pytest.raises(ValueError, match='0 or more'):
        app_settings.set_many({'COGNITRIX_SAFETY_COUNTDOWN_S': '-1'})


# ── Normalization & Lazy ContextVars ─────────────────────────────────────


def test_normalize_service_tier_and_action_pacing():
    assert agent_routes.normalize_service_tier('standard') == 'standard'
    assert agent_routes.normalize_service_tier('  FAST ') == 'fast'
    assert agent_routes.normalize_service_tier('UltraFast') == 'ultrafast'
    assert agent_routes.normalize_service_tier('') == ''
    assert agent_routes.normalize_service_tier(None) == ''
    assert agent_routes.normalize_service_tier('priority') == ''
    assert agent_routes.normalize_service_tier(123) == ''

    assert agent_routes.normalize_action_pacing('deliberate') == 'deliberate'
    assert agent_routes.normalize_action_pacing(' BALANCED ') == 'balanced'
    assert agent_routes.normalize_action_pacing('Fast') == 'fast'
    assert agent_routes.normalize_action_pacing('') == ''
    assert agent_routes.normalize_action_pacing(None) == ''
    assert agent_routes.normalize_action_pacing('turbo') == ''
    assert agent_routes.normalize_action_pacing(['fast']) == ''


def test_turn_speed_context_works_with_and_without_wave1_contextvars(monkeypatch):
    # Pre-merge fallback: does not fail even if turn_service_tier / pacing module are absent.
    monkeypatch.delattr(providers_base, 'turn_service_tier', raising=False)
    monkeypatch.setitem(sys.modules, 'cognitrix.computer.pacing', None)
    with agent_routes._turn_speed_context(service_tier='fast', action_pacing='deliberate'):
        pass

    # Post-merge contract: sets and resets ContextVars cleanly (even on error).
    fake_tier_var: contextvars.ContextVar[str | None] = contextvars.ContextVar('test_turn_service_tier', default=None)
    fake_pacing_var: contextvars.ContextVar[str | None] = contextvars.ContextVar('test_turn_action_pacing', default=None)
    fake_pacing_mod = types.ModuleType('cognitrix.computer.pacing')
    fake_pacing_mod.turn_action_pacing = fake_pacing_var  # type: ignore[attr-defined]
    monkeypatch.setattr(providers_base, 'turn_service_tier', fake_tier_var, raising=False)
    monkeypatch.setitem(sys.modules, 'cognitrix.computer.pacing', fake_pacing_mod)

    with agent_routes._turn_speed_context(service_tier='ultrafast', action_pacing='fast'):
        assert fake_tier_var.get() == 'ultrafast'
        assert fake_pacing_var.get() == 'fast'
    assert fake_tier_var.get() is None
    assert fake_pacing_var.get() is None

    with pytest.raises(RuntimeError):
        with agent_routes._turn_speed_context(service_tier='fast', action_pacing='deliberate'):
            assert fake_tier_var.get() == 'fast'
            assert fake_pacing_var.get() == 'deliberate'
            raise RuntimeError('boom')
    assert fake_tier_var.get() is None
    assert fake_pacing_var.get() is None


# ── POST /agents ─────────────────────────────────────────────────────────


def test_save_agent_normalizes_service_tier_and_keeps_fast_mode_compatible(api_client):
    res = api_client.post('/agents', json=_agent_payload(
        llm=_llm_payload(service_tier=' FAST ', fast_mode=True),
    ))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body['llm']['service_tier'] == 'fast'
    assert body['llm']['fast_mode'] is True

    # Verify GET /agents/{id} exposes llm.service_tier (persisted once LLM defines the column).
    fetched = api_client.get(f"/agents/{body['id']}")
    assert fetched.status_code == 200, fetched.text
    expected_persisted = 'fast' if 'service_tier' in providers_base.LLM.model_fields else ''
    assert fetched.json()['llm']['service_tier'] == expected_persisted

    # Updating without mentioning service_tier preserves an existing agent's service_tier
    # only when the provider did not change.
    if 'service_tier' in providers_base.LLM.model_fields:
        preserved = api_client.post('/agents', json=_agent_payload(
            id=body['id'],
            name='Speed Helper Renamed',
            llm=_llm_payload(),
        ))
        assert preserved.status_code == 200, preserved.text
        assert preserved.json()['llm']['service_tier'] == 'fast'

        # Changing provider without mentioning service_tier must NOT carry over the old tier.
        switched = api_client.post('/agents', json=_agent_payload(
            id=body['id'],
            name='Speed Helper Switched',
            llm=_llm_payload(provider='ollama', model='llama3'),
        ))
        assert switched.status_code == 200, switched.text
        assert switched.json()['llm']['service_tier'] == ''

        # Restore openai for the remaining update assertions below.
        restored = api_client.post('/agents', json=_agent_payload(
            id=body['id'],
            llm=_llm_payload(service_tier='fast'),
        ))
        assert restored.status_code == 200, restored.text

    updated = api_client.post('/agents', json=_agent_payload(
        id=body['id'],
        llm=_llm_payload(service_tier='Ultrafast', fast_mode=False),
    ))
    assert updated.status_code == 200, updated.text
    assert updated.json()['llm']['service_tier'] == 'ultrafast'
    assert updated.json()['llm']['fast_mode'] is False

    # Explicit empty string clears back to app default.
    cleared = api_client.post('/agents', json=_agent_payload(
        id=body['id'],
        llm=_llm_payload(service_tier=''),
    ))
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()['llm']['service_tier'] == ''

    invalid = api_client.post('/agents', json=_agent_payload(
        id=body['id'],
        llm=_llm_payload(service_tier='warp'),
    ))
    assert invalid.status_code == 200, invalid.text
    assert invalid.json()['llm']['service_tier'] == ''


# ── POST /agents/chat ────────────────────────────────────────────────────


def test_chat_endpoint_queues_normalized_service_tier_and_action_pacing(api_client, monkeypatch):
    created = api_client.post('/agents', json=_agent_payload())
    assert created.status_code == 200
    agent_id = created.json()['id']

    queued_actions: list[dict] = []

    class FakeQueue:
        async def put(self, item):
            queued_actions.append(item)

    class FakeManager:
        def __init__(self):
            self.action_queue = FakeQueue()

        def begin_turn(self):
            return True

        def finish_turn(self):
            pass

    manager = FakeManager()
    monkeypatch.setattr(agent_routes, 'get_sse_manager', lambda *args, **kwargs: manager)

    res = api_client.post('/agents/chat', json={
        'agent_id': agent_id,
        'message': 'Run quickly',
        'reasoning_effort': 'medium',
        'fast_mode': True,
        'service_tier': ' ULTRAFAST ',
        'action_pacing': ' FAST ',
    })
    assert res.status_code == 200, res.text
    assert queued_actions[-1]['service_tier'] == 'ultrafast'
    assert queued_actions[-1]['action_pacing'] == 'fast'
    assert queued_actions[-1]['reasoning_effort'] == 'medium'
    assert queued_actions[-1]['fast_mode'] is True

    # Explicit 'standard' override must still be forwarded.
    res_std = api_client.post('/agents/chat', json={
        'agent_id': agent_id,
        'message': 'Run standard',
        'service_tier': 'standard',
        'action_pacing': 'deliberate',
    })
    assert res_std.status_code == 200, res_std.text
    assert queued_actions[-1]['service_tier'] == 'standard'
    assert queued_actions[-1]['action_pacing'] == 'deliberate'

    # Empty or unknown values are omitted so default action shape stays clean.
    res_default = api_client.post('/agents/chat', json={
        'agent_id': agent_id,
        'message': 'Run default',
        'service_tier': 'bogus',
        'action_pacing': '',
    })
    assert res_default.status_code == 200, res_default.text
    assert 'service_tier' not in queued_actions[-1]
    assert 'action_pacing' not in queued_actions[-1]


# ── POST /agents/{agent_id}/generate (blocking + streaming) ──────────────


def test_generate_binds_speed_context_and_surfaces_returned_service_tier(api_client, monkeypatch):
    created = api_client.post('/agents', json=_agent_payload())
    assert created.status_code == 200
    agent_id = created.json()['id']

    fake_tier_var: contextvars.ContextVar[str | None] = contextvars.ContextVar('gen_tier', default=None)
    fake_pacing_var: contextvars.ContextVar[str | None] = contextvars.ContextVar('gen_pacing', default=None)
    fake_pacing_mod = types.ModuleType('cognitrix.computer.pacing')
    fake_pacing_mod.turn_action_pacing = fake_pacing_var  # type: ignore[attr-defined]
    monkeypatch.setattr(providers_base, 'turn_service_tier', fake_tier_var, raising=False)
    monkeypatch.setitem(sys.modules, 'cognitrix.computer.pacing', fake_pacing_mod)

    observed: list[tuple[str | None, str | None]] = []

    async def fake_call(self, message, agent, *, output, **kwargs):
        observed.append((fake_tier_var.get(), fake_pacing_var.get()))
        await output({'type': 'generate', 'content': 'Hello fast!'})
        await output({'type': 'reply_saved', 'words': 'Hello fast!', 'timing': {'service_tier': 'priority'}})

    monkeypatch.setattr(Session, '__call__', fake_call)

    res = api_client.post(f'/agents/{agent_id}/generate', json={
        'message': 'Hi',
        'service_tier': 'fast',
        'action_pacing': 'fast',
    })
    assert res.status_code == 200, res.text
    data = res.json()
    assert data['reply'] == 'Hello fast!'
    assert data['service_tier'] == 'priority'
    assert observed == [('fast', 'fast')]
    assert fake_tier_var.get() is None
    assert fake_pacing_var.get() is None

    # Streaming SSE surfaces service_tier on the done event.
    with api_client.stream('POST', f'/agents/{agent_id}/generate', json={
        'message': 'Hi stream',
        'stream': True,
        'service_tier': 'ultrafast',
        'action_pacing': 'deliberate',
    }) as stream_res:
        assert stream_res.status_code == 200
        text = ''.join(stream_res.iter_text())
    assert 'event: done' in text
    assert '"service_tier": "priority"' in text
    assert observed[-1] == ('ultrafast', 'deliberate')


# ── GET /agents/runs/{session_id}/events ─────────────────────────────────


def test_follow_chat_run_surfaces_nested_service_tier(api_client):
    run = chat_runs.start_run('u1', 'agent-1', 'sess-tier-1', prompt='hello', history_len=0)
    run.record({'type': 'generate', 'content': 'Hi', 'session_id': 'sess-tier-1'})
    run.record({'type': 'reply_saved', 'words': 'Hi', 'timing': {'service_tier': 'flex'}, 'session_id': 'sess-tier-1'})
    run.finish({'type': 'turn_complete', 'content': '', 'session_id': 'sess-tier-1'})

    with api_client.stream('GET', '/agents/runs/sess-tier-1/events') as stream_res:
        assert stream_res.status_code == 200
        raw = ''.join(stream_res.iter_text())

    payloads = [
        json.loads(line[len('data: '):])
        for line in raw.splitlines()
        if line.startswith('data: ') and line[len('data: '):].strip()
    ]
    reply_saved = next(p for p in payloads if p.get('type') == 'reply_saved')
    turn_complete = next(p for p in payloads if p.get('type') == 'turn_complete')
    assert reply_saved['service_tier'] == 'flex'
    assert turn_complete['service_tier'] == 'flex'


# ── Team Chat Route ──────────────────────────────────────────────────────


def test_team_chat_message_accepts_speed_fields():
    msg = team_chat_routes.TeamChatMessage(
        message='Check this',
        reasoning_effort='low',
        fast_mode=True,
        service_tier='fast',
        action_pacing='deliberate',
    )
    assert msg.service_tier == 'fast'
    assert msg.action_pacing == 'deliberate'
    assert msg.fast_mode is True


@pytest.mark.asyncio
async def test_team_chat_run_turn_binds_speed_context_and_surfaces_tier(monkeypatch):
    fake_tier_var: contextvars.ContextVar[str | None] = contextvars.ContextVar('team_tier', default=None)
    fake_pacing_var: contextvars.ContextVar[str | None] = contextvars.ContextVar('team_pacing', default=None)
    fake_pacing_mod = types.ModuleType('cognitrix.computer.pacing')
    fake_pacing_mod.turn_action_pacing = fake_pacing_var  # type: ignore[attr-defined]
    monkeypatch.setattr(providers_base, 'turn_service_tier', fake_tier_var, raising=False)
    monkeypatch.setitem(sys.modules, 'cognitrix.computer.pacing', fake_pacing_mod)

    observed: list[tuple[str | None, str | None]] = []

    async def fake_group_turn(session, team, members, message, *, emit, run_agent):
        observed.append((fake_tier_var.get(), fake_pacing_var.get()))
        await emit({'type': 'generate', 'content': 'Done'})
        await emit({'type': 'reply_saved', 'words': 'Done', 'usage': {'service_tier': 'priority'}})
        session.chat.append({'role': 'assistant', 'content': 'Done'})

    monkeypatch.setattr(team_chat_routes.group_chat, 'run_group_turn', fake_group_turn)

    session = Session(id='team-sess-1', team_id='t1', user_id='u1', group_chat=True, chat=[])
    team = Team(id='t1', name='Alpha', description='Speed test team', assigned_agents=[])
    run = chat_runs.start_run('u1', 'team:t1', 'team-sess-1', prompt='go', history_len=0)

    await team_chat_routes._run_turn(
        session,
        team,
        [],
        'go',
        run=run,
        run_key='u1',
        effort='medium',
        fast_mode=True,
        service_tier='fast',
        action_pacing='fast',
    )

    assert observed == [('fast', 'fast')]
    assert fake_tier_var.get() is None
    assert fake_pacing_var.get() is None
    assert any(ev.get('type') == 'reply_saved' and ev.get('service_tier') == 'priority' for ev in run.events)
    assert any(ev.get('type') == 'turn_complete' and ev.get('service_tier') == 'priority' for ev in run.events)
