"""Comprehensive tests for Fast Quick Ask & Instant Skydive backend (Phase 1)."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from odbms import DBMS

from cognitrix import app_settings
from cognitrix.agents import Agent
from cognitrix.api.routes import agents as agent_routes
from cognitrix.api.routes import api_router
from cognitrix.api.routes import computer as computer_routes
from cognitrix.api.routes import quick_ask as quick_ask_routes
from cognitrix.common import timing_log
from cognitrix.common.security import AuthContext, get_auth_context, get_current_user, jwt_only
from cognitrix.computer import WindowInfo, overlay
from cognitrix.computer import apps as computer_apps
from cognitrix.config import _ensure_schema
from cognitrix.models.tool import Tool
from cognitrix.providers import backup as provider_backup
from cognitrix.providers import base as providers_base
from cognitrix.providers import catalog as provider_catalog
from cognitrix.providers import side as provider_side
from cognitrix.providers.base import LLM
from cognitrix.sessions import quick_ask as qa
from cognitrix.sessions import runs as chat_runs
from cognitrix.sessions.base import Session
from cognitrix.tools.utils import ToolOutcome
from cognitrix.utils.llm_response import LLMResponse
from cognitrix.utils.tokens import estimate_tokens


def _make_ctx(
    user_id: str = 'u1',
    role: str = 'admin',
    *,
    api_key: Any = None,
) -> AuthContext:
    return AuthContext(
        user=SimpleNamespace(id=user_id, email=f'{user_id}@example.com', role=role),
        api_key=api_key,
    )


def _make_tool(name: str, *, description: str = 'Test tool', supported_interfaces: list[str] | None = None) -> Tool:
    return Tool(
        name=name,
        description=description,
        category='general',
        parameters={'arg': 'str'},
        required_params=[],
        supported_interfaces=supported_interfaces,
    )


def _make_llm(
    provider: str = 'openai',
    model: str = 'gpt-5.4',
    *,
    api_key: str = 'sk-test-key',
    base_url: str = 'http://x',
    reasoning_effort: str = 'high',
) -> LLM:
    if provider in ('claude-code', 'codex', 'antigravity-cli', 'opencode', 'copilot-cli'):
        return LLM(provider=provider, model=model, reasoning_effort=reasoning_effort)
    return LLM(
        provider=provider,
        model=model,
        api_key=api_key,
        base_url=base_url,
        reasoning_effort=reasoning_effort,
    )


def _make_agent(
    *,
    agent_id: str = 'agent-1',
    name: str = 'Assistant',
    owner_id: str = 'u1',
    llm: LLM | None = None,
    tools: list[Tool] | None = None,
    tool_permissions: dict[str, str] | None = None,
    description: str = 'Personal assistant for daily tasks',
) -> Agent:
    return Agent(
        id=agent_id,
        name=name,
        owner_id=owner_id,
        description=description,
        system_prompt='You are a helpful full agent with a long system prompt.',
        llm=llm or _make_llm(),
        tools=list(tools or []),
        tool_permissions=dict(tool_permissions or {}),
    )


class _FakeFastLLM:
    """Callable fake LLM for fast triage tests."""

    def __init__(
        self,
        handler,
        *,
        llm_id: str = 'fast-llm-id',
        provider: str = 'openai',
        model: str = 'gpt-5.4-mini',
        supports_tool_use: bool = True,
        service_tier: str = '',
    ) -> None:
        self._handler = handler
        self.id = llm_id
        self.provider = provider
        self.model = model
        self.supports_tool_use = supports_tool_use
        self.service_tier = service_tier

    async def __call__(self, prompt, stream=True, tools=None, **kw):
        return await self._handler(prompt, stream=stream, tools=tools)


def _parse_sse(raw: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    cur_event = 'message'
    cur_data: list[str] = []
    for line in raw.splitlines():
        if not line.strip():
            if cur_data:
                events.append((cur_event, json.loads('\n'.join(cur_data))))
                cur_event = 'message'
                cur_data = []
            continue
        if line.startswith('event:'):
            cur_event = line[len('event:'):].strip()
        elif line.startswith('data:'):
            cur_data.append(line[len('data:'):].strip())
    if cur_data:
        events.append((cur_event, json.loads('\n'.join(cur_data))))
    return events


@pytest.fixture
def settings_store(monkeypatch, tmp_path):
    monkeypatch.setattr(app_settings, 'settings_file', lambda: tmp_path / 'app_settings.json')
    monkeypatch.setattr(app_settings, '_env_fallback', False)
    monkeypatch.setattr(app_settings, '_cache', None)
    monkeypatch.setattr(app_settings, '_overrides', {})
    provider_backup.reset()
    return tmp_path / 'app_settings.json'


@pytest.fixture
def fast_settle(monkeypatch):
    monkeypatch.setattr(qa, 'DIRECT_SETTLE_SECONDS', 0.0)


@pytest.fixture
def clean_runs():
    chat_runs._RUNS.clear()
    yield
    for run in list(chat_runs._RUNS.values()):
        if run.running and run.stop:
            try:
                run.stop()
            except Exception:
                pass
    chat_runs._RUNS.clear()


@pytest.fixture
def quick_ask_app(tmp_path, clean_runs):
    async def init_db():
        await DBMS.initialize_async('sqlite', database=str(tmp_path / 'quick_ask.db'))
        await _ensure_schema()

    asyncio.run(init_db())
    app = FastAPI()
    app.include_router(quick_ask_routes.quick_ask_api)
    app.include_router(agent_routes.agents_invoke_api)
    app.include_router(agent_routes.agents_api)
    app.include_router(computer_routes.computer_api)

    state: dict[str, Any] = {'ctx': _make_ctx('u1', 'admin')}
    app.dependency_overrides[get_auth_context] = lambda: state['ctx']
    app.dependency_overrides[get_current_user] = lambda: state['ctx'].user
    app.dependency_overrides[jwt_only] = lambda: state['ctx']
    return app, state


# ── 1. Settings registration & defaults ──────────────────────────────────────


QUICK_ASK_SETTINGS = {
    'COGNITRIX_QUICK_ASK_FAST_MODEL': ('toggle', 'true', '', 'Use a fast small model in Quick Ask'),
    'COGNITRIX_QUICK_ASK_MODEL': ('text', '', 'anthropic:claude-haiku-5-5', 'Quick Ask model override'),
    'COGNITRIX_QUICK_ASK_DIRECT_COMPUTER': (
        'toggle',
        'true',
        '',
        'Allow direct Skydive computer actions from Quick Ask',
    ),
    'COGNITRIX_QUICK_ASK_AUTO_ESCALATE_VISION': (
        'toggle',
        'true',
        '',
        'Hand stuck Quick Ask computer actions to the full agent',
    ),
}


def test_quick_ask_settings_registered_and_persisted(settings_store):
    reg = app_settings.registry()
    for key, (kind, default, placeholder, label) in QUICK_ASK_SETTINGS.items():
        assert key in reg, f'{key} missing from app_settings registry'
        spec = reg[key]
        assert spec.page == 'advanced'
        assert spec.group == 'Speed and computer use'
        assert spec.kind == kind
        assert spec.default == default
        assert spec.label == label
        if placeholder:
            assert spec.placeholder == placeholder

    assert qa.fast_model_enabled() is True
    assert qa.quick_ask_model_override() == ''
    assert qa.direct_computer_enabled() is True
    assert qa.auto_escalate_vision_enabled() is True

    app_settings.set_many({
        'COGNITRIX_QUICK_ASK_FAST_MODEL': False,
        'COGNITRIX_QUICK_ASK_MODEL': 'anthropic:claude-haiku-5-5',
        'COGNITRIX_QUICK_ASK_DIRECT_COMPUTER': False,
        'COGNITRIX_QUICK_ASK_AUTO_ESCALATE_VISION': False,
    })
    assert qa.fast_model_enabled() is False
    assert qa.quick_ask_model_override() == 'anthropic:claude-haiku-5-5'
    assert qa.direct_computer_enabled() is False
    assert qa.auto_escalate_vision_enabled() is False


# ── 2. Route mounting order & _agent_view is_main_assistant ──────────────────


def test_quick_ask_router_mounted_before_agents_and_computer():
    routers = [getattr(route, 'original_router', route) for route in api_router.routes]
    idx_quick_ask = routers.index(quick_ask_routes.quick_ask_api)
    idx_agents = routers.index(agent_routes.agents_api)
    idx_computer = routers.index(computer_routes.computer_api)
    assert idx_quick_ask < idx_agents
    assert idx_quick_ask < idx_computer

    qa_paths = {getattr(r, 'path', '') for r in quick_ask_routes.quick_ask_api.routes}
    assert '/agents/{agent_id}/quick-ask' in qa_paths
    assert '/computer/quick-targets' in qa_paths


@pytest.mark.asyncio
async def test_is_main_assistant_agent_and_agent_view(tmp_path):
    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'agent_view.db'))
    await _ensure_schema()

    main_agent = _make_agent(agent_id='main-1', name='Assistant', owner_id='u1')
    main_agent.automation = {'standing': {'primary': True}}
    await main_agent.save()

    coder_agent = _make_agent(agent_id='coder-1', name='Coder', owner_id='u1')
    await coder_agent.save()

    assert await qa.is_main_assistant_agent(main_agent, 'u1') is True
    assert await qa.is_main_assistant_agent(coder_agent, 'u1') is False

    ctx = _make_ctx('u1')
    main_view = await agent_routes._agent_view(main_agent, ctx)
    coder_view = await agent_routes._agent_view(coder_agent, ctx)
    assert main_view['is_main_assistant'] is True
    assert coder_view['is_main_assistant'] is False

    # Fallback to name == 'assistant' when user has no personal main assistant.
    fallback_asst = _make_agent(agent_id='shared-asst', name='Assistant', owner_id='')
    fallback_spec = _make_agent(agent_id='shared-rev', name='Reviewer', owner_id='')
    assert await qa.is_main_assistant_agent(fallback_asst, 'u-no-agents') is True
    assert await qa.is_main_assistant_agent(fallback_spec, 'u-no-agents') is False


# ── 3. resolve_quick_ask_llm ─────────────────────────────────────────────────


def test_resolve_quick_ask_llm_main_vs_specialist_and_modes(settings_store):
    base_llm = _make_llm('openai', 'gpt-5.4', reasoning_effort='high')
    agent = _make_agent(llm=base_llm)

    # Main assistant in mode='auto' -> fast small model via side.side_llm.
    resolved, used_fast = qa.resolve_quick_ask_llm(agent, mode='auto', is_main=True)
    assert used_fast is True
    assert resolved is not base_llm
    assert resolved.provider == 'openai'
    assert resolved.model == provider_side.SMALL_MODELS['openai']
    assert resolved.reasoning_effort == 'low'
    assert resolved.text_verbosity == 'low'
    # Original agent.llm MUST NOT be mutated.
    assert agent.llm.model == 'gpt-5.4'
    assert agent.llm.reasoning_effort == 'high'

    # Specialist in mode='auto' -> agent's full model (fast triage OFF by default).
    spec_llm, spec_fast = qa.resolve_quick_ask_llm(agent, mode='auto', is_main=False)
    assert spec_fast is False
    assert spec_llm is base_llm

    # Specialist with explicit mode='fast' -> forces fast triage.
    forced_llm, forced_fast = qa.resolve_quick_ask_llm(agent, mode='fast', is_main=False)
    assert forced_fast is True
    assert forced_llm.model == provider_side.SMALL_MODELS['openai']

    # mode='deep' or retry_full=True -> always full model.
    deep_llm, deep_fast = qa.resolve_quick_ask_llm(agent, mode='deep', is_main=True)
    assert deep_fast is False and deep_llm is base_llm

    retry_llm, retry_fast = qa.resolve_quick_ask_llm(agent, mode='fast', retry_full=True, is_main=True)
    assert retry_fast is False and retry_llm is base_llm

    # COGNITRIX_QUICK_ASK_FAST_MODEL=false -> always full model.
    app_settings.set_many({'COGNITRIX_QUICK_ASK_FAST_MODEL': False})
    off_llm, off_fast = qa.resolve_quick_ask_llm(agent, mode='auto', is_main=True)
    assert off_fast is False and off_llm is base_llm


def test_resolve_quick_ask_llm_override(settings_store, monkeypatch):
    base_llm = _make_llm('openai', 'gpt-5.4', reasoning_effort='high')
    agent = _make_agent(llm=base_llm)

    app_settings.set_many({'COGNITRIX_QUICK_ASK_MODEL': 'anthropic:claude-haiku-5-5'})
    monkeypatch.setattr(provider_backup, '_usable', lambda p: p == 'anthropic')
    monkeypatch.setattr(provider_catalog, 'allowed', lambda p, r=None: True)

    def fake_build(llm, prov, model, preserve_source=False):
        return _make_llm(prov, model, reasoning_effort='low')

    monkeypatch.setattr(provider_side, '_build_background_candidate', fake_build)

    resolved, used_fast = qa.resolve_quick_ask_llm(agent, mode='auto', is_main=True)
    assert used_fast is True
    assert resolved.provider == 'anthropic'
    assert resolved.model == 'claude-haiku-5-5'
    assert resolved.text_verbosity == 'low'
    assert resolved.side_for == 'openai/gpt-5.4'


def test_resolve_quick_ask_llm_cli_harness_and_fallback(settings_store, monkeypatch):
    cli_llm = _make_llm('claude-code', 'claude-opus-5-5', reasoning_effort='high')
    agent = _make_agent(llm=cli_llm)

    monkeypatch.setattr(provider_catalog, 'allowed', lambda p, r=None: True)
    monkeypatch.setattr(provider_catalog, '_signed_in', lambda p: False)

    # Case 1: Anthropic API usable -> maps claude-code via _api_guess -> anthropic small model.
    monkeypatch.setattr(provider_backup, '_usable', lambda p: p == 'anthropic')
    monkeypatch.setattr(
        provider_side,
        '_build_background_candidate',
        lambda llm, prov, model, preserve_source=False: _make_llm(prov, model, reasoning_effort='low'),
    )
    resolved, used_fast = qa.resolve_quick_ask_llm(agent, mode='auto', is_main=True)
    assert used_fast is True
    assert resolved.provider == 'anthropic'
    assert resolved.model == provider_side.SMALL_MODELS['anthropic']
    assert resolved.text_verbosity == 'low'
    assert resolved.side_for == 'claude-code/claude-opus-5-5'

    # Case 2: No API provider usable -> returns (agent.llm, False) for caller fallback.
    monkeypatch.setattr(provider_backup, '_usable', lambda p: False)
    fallback_llm, fallback_fast = qa.resolve_quick_ask_llm(agent, mode='auto', is_main=True)
    assert fallback_fast is False
    assert fallback_llm is cli_llm


# ── 4. Strict tool intersection & lean system prompt ─────────────────────────


def test_select_quick_ask_tools_strict_intersection_and_never_grants_extras(settings_store):
    agent = _make_agent(
        tools=[
            _make_tool('Memory'),
            _make_tool('create_task'),
            _make_tool('Do In Window'),
            _make_tool('Show On Screen'),
            _make_tool('Bash'),             # NOT in Quick Ask allowlist
            _make_tool('Delete Agent'),     # NOT in Quick Ask allowlist
            _make_tool('Tavily_Search'),    # Title_Case variant
            _make_tool('Look At Window'),   # Denied below
        ],
        tool_permissions={'Look At Window': 'deny'},
    )
    orig_tool_names = [t.name for t in agent.tools]

    selected = qa.select_quick_ask_tools(agent, include_escalate=True)
    names = {qa.normalize_tool_key(t.name) for t in selected}

    # Strict intersection: only assigned, non-denied, allowlisted tools + escalate_to_agent.
    assert names == {
        'memory',
        'create_task',
        'do_in_window',
        'show_on_screen',
        'tavily_search',
        'escalate_to_agent',
    }
    assert 'bash' not in names
    assert 'delete_agent' not in names
    assert 'look_at_window' not in names  # denied by tool_permissions
    assert 'search' not in names          # NOT owned by agent, never granted!
    assert 'list_tasks' not in names      # NOT owned by agent, never granted!

    # Direct computer OFF removes do_in_window & show_on_screen.
    app_settings.set_many({'COGNITRIX_QUICK_ASK_DIRECT_COMPUTER': False})
    selected_no_comp = qa.select_quick_ask_tools(agent, include_escalate=True)
    names_no_comp = {qa.normalize_tool_key(t.name) for t in selected_no_comp}
    assert 'do_in_window' not in names_no_comp
    assert 'show_on_screen' not in names_no_comp
    assert 'escalate_to_agent' in names_no_comp

    # Non-fast turn excludes synthetic escalate_to_agent.
    selected_no_esc = qa.select_quick_ask_tools(agent, include_escalate=False)
    assert 'escalate_to_agent' not in {qa.normalize_tool_key(t.name) for t in selected_no_esc}

    # Agent's own tools list was NEVER mutated.
    assert [t.name for t in agent.tools] == orig_tool_names


def test_lean_system_prompt_under_1000_tokens_and_context():
    agent = _make_agent(
        name='Assistant',
        description='Your fast personal coordinator',
        tools=[_make_tool('Do In Window'), _make_tool('Show On Screen'), _make_tool('Look At Window')],
    )
    target = qa.QuickAskTargetWindow(window_id=9876, app='Chrome', title='GitHub — PR #366')

    prompt_kb = qa.build_quick_ask_system_prompt(
        agent,
        input_source='keyboard',
        target_window=target,
        available_tools=agent.tools,
        can_escalate=True,
    )
    assert estimate_tokens(prompt_kb) < 1000
    assert 'Active user window: Chrome — "GitHub — PR #366" (window_id=9876)' in prompt_kb
    assert 'do_in_window' in prompt_kb
    assert 'show_on_screen' in prompt_kb
    assert "escalate_to_agent(mode='inline'" in prompt_kb
    assert "escalate_to_agent(mode='background'" in prompt_kb

    prompt_voice = qa.build_quick_ask_system_prompt(
        agent,
        input_source='voice',
        target_window=target,
        available_tools=agent.tools,
        can_escalate=True,
    )
    assert estimate_tokens(prompt_voice) < 1000
    assert 'voice' in prompt_voice.lower()


def test_parse_quick_ask_command_strips_do_and_show():
    assert qa.parse_quick_ask_command('/do Export this table as CSV', 'auto') == (
        'computer',
        'Export this table as CSV',
    )
    assert qa.parse_quick_ask_command('/show Where are webhook settings?', 'auto') == (
        'show',
        'Where are webhook settings?',
    )
    assert qa.parse_quick_ask_command('/DO Click Save', 'computer') == ('computer', 'Click Save')
    assert qa.parse_quick_ask_command('/do Click Save', 'deep') == ('deep', '/do Click Save')
    assert qa.parse_quick_ask_command('/do Click Save', 'auto', retry_full=True) == ('deep', '/do Click Save')


# ── 5. 0-hop /do & /show + SSE disconnect survival ───────────────────────────


@pytest.mark.asyncio
async def test_direct_do_0hop_emits_computer_started_and_survives_disconnect(
    quick_ask_app, fast_settle, monkeypatch
):
    app, _state = quick_ask_app
    agent = _make_agent(
        agent_id='asst-do',
        name='Assistant',
        owner_id='u1',
        tools=[_make_tool('Do In Window'), _make_tool('Show On Screen')],
    )
    await agent.save()

    status_calls: list[dict[str, Any]] = []
    clear_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(overlay, 'emit_status', lambda **kw: status_calls.append(kw), raising=False)
    monkeypatch.setattr(overlay, 'clear_status', lambda **kw: clear_calls.append(kw), raising=False)

    started_evt = asyncio.Event()
    release_evt = asyncio.Event()
    do_calls: list[dict[str, Any]] = []

    async def fake_do_in_window(window_id, goal, *, agent, computer='person'):
        do_calls.append({'window_id': window_id, 'goal': goal, 'computer': computer})
        started_evt.set()
        await release_evt.wait()
        return ToolOutcome.success('Exported table to report.csv.')

    monkeypatch.setattr(qa, '_run_do_in_window', fake_do_in_window)

    timing_records: list[dict[str, Any]] = []
    monkeypatch.setattr(timing_log, 'emit', lambda kind, **kw: timing_records.append({'kind': kind, **kw}))

    transport = httpx.ASGITransport(app=app)
    received: list[tuple[str, dict[str, Any]]] = []
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        async with client.stream(
            'POST',
            '/agents/asst-do/quick-ask',
            json={
                'message': '/do Export this table as CSV',
                'mode': 'auto',
                'target_window': {'window_id': 4242, 'app': 'Chrome', 'title': 'Reports'},
            },
        ) as resp:
            assert resp.status_code == 200
            cur_ev = 'message'
            async for line in resp.aiter_lines():
                if line.startswith('event:'):
                    cur_ev = line[len('event:'):].strip()
                elif line.startswith('data:'):
                    received.append((cur_ev, json.loads(line[len('data:'):].strip())))
                    if cur_ev == 'computer_started':
                        # Simulate immediate pill hide / SSE disconnect!
                        break

    started_payload = next(p for ev, p in received if ev == 'computer_started')
    sid = started_payload['session_id']
    run_id = started_payload['run_id']
    assert started_payload['window_id'] == 4242
    assert started_payload['app'] == 'Chrome'
    assert started_payload['goal'] == 'Export this table as CSV'
    assert started_payload['kind'] == 'do'

    # Background task MUST survive the SSE disconnect and run to completion.
    await asyncio.wait_for(started_evt.wait(), timeout=2.0)
    run = chat_runs.get_run('u1', sid)
    assert run is not None and run.run_id == run_id and run.running is True

    release_evt.set()
    for _ in range(50):
        if not run.running:
            break
        await asyncio.sleep(0.02)
    assert run.running is False
    assert run.status == 'complete'

    assert do_calls == [{'window_id': 4242, 'goal': 'Export this table as CSV', 'computer': 'person'}]
    assert len(status_calls) >= 1
    assert len(clear_calls) >= 1

    saved_session = await Session.get(sid)
    assert saved_session is not None
    assert any('Exported table to report.csv.' in str(m.get('content', '')) for m in saved_session.chat)

    qa_timings = [r for r in timing_records if r['kind'] == 'quick_ask']
    assert qa_timings and qa_timings[-1]['path'] == 'direct_computer'
    assert qa_timings[-1]['launch_ms'] is not None


@pytest.mark.asyncio
async def test_direct_show_0hop_runs_look_and_highlight_detached(
    quick_ask_app, fast_settle, monkeypatch
):
    app, _state = quick_ask_app
    agent = _make_agent(
        agent_id='asst-show',
        name='Assistant',
        owner_id='u1',
        tools=[_make_tool('Show On Screen'), _make_tool('Look At Window')],
    )
    await agent.save()

    show_calls: list[dict[str, Any]] = []

    async def fake_direct_show(ag, window_id, goal, *, fast_llm=None):
        show_calls.append({'window_id': window_id, 'goal': goal})
        return ToolOutcome.success('Showing highlight at (400, 200) for 5000ms: Webhook Settings.')

    monkeypatch.setattr(qa, '_run_direct_show', fake_direct_show)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp = await client.post(
            '/agents/asst-show/quick-ask',
            json={
                'message': '/show Webhook settings',
                'mode': 'auto',
                'target_window': {'window_id': 777, 'app': 'Chrome', 'title': 'Settings'},
            },
        )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    started = next(p for ev, p in events if ev == 'computer_started')
    assert started['kind'] == 'show'
    assert started['window_id'] == 777
    assert started['goal'] == 'Webhook settings'

    run = chat_runs.get_run('u1', started['session_id'])
    assert run is not None
    for _ in range(50):
        if not run.running:
            break
        await asyncio.sleep(0.02)
    assert run.status == 'complete'
    assert show_calls == [{'window_id': 777, 'goal': 'Webhook settings'}]


@pytest.mark.asyncio
async def test_direct_do_missing_target_window_falls_back_gracefully(
    quick_ask_app, monkeypatch
):
    app, _state = quick_ask_app
    agent = _make_agent(
        agent_id='asst-notarget',
        name='Assistant',
        owner_id='u1',
        tools=[_make_tool('Do In Window')],
    )
    await agent.save()

    async def fake_fast_llm(prompt, stream=True, tools=None):
        async def gen():
            yield LLMResponse(current_chunk='Which window should I act on?', llm_response='Which window should I act on?')
        return gen()

    fake_llm = _FakeFastLLM(fake_fast_llm)
    monkeypatch.setattr(qa, 'resolve_quick_ask_llm', lambda *a, **kw: (fake_llm, True))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp = await client.post(
            '/agents/asst-notarget/quick-ask',
            json={'message': '/do Export CSV', 'mode': 'computer'},
        )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    assert not any(ev == 'computer_started' for ev, _ in events)
    chunks = ''.join(p['content'] for ev, p in events if ev == 'chunk')
    assert 'Which window' in chunks


@pytest.mark.asyncio
async def test_direct_do_respects_per_app_deny_permission(
    quick_ask_app, fast_settle, monkeypatch
):
    app, _state = quick_ask_app
    agent = _make_agent(
        agent_id='asst-deny-app',
        name='Assistant',
        owner_id='u1',
        tools=[_make_tool('Do In Window')],
    )
    await agent.save()

    await computer_apps.set_level('u1', 'outlook.exe', 'deny')
    do_called = False

    async def fake_do(*a, **kw):
        nonlocal do_called
        do_called = True
        return ToolOutcome.success('Should not run')

    monkeypatch.setattr(qa, '_run_do_in_window', fake_do)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp = await client.post(
            '/agents/asst-deny-app/quick-ask',
            json={
                'message': '/do Send draft',
                'target_window': {'window_id': 900, 'app': 'outlook.exe', 'title': 'Outlook'},
            },
        )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    started = next(p for ev, p in events if ev == 'computer_started')
    run = chat_runs.get_run('u1', started['session_id'])
    assert run is not None
    for _ in range(50):
        if not run.running:
            break
        await asyncio.sleep(0.02)
    assert do_called is False
    saved = await Session.get(started['session_id'])
    assert saved is not None
    assert any('never' in str(m.get('content', '')).lower() for m in saved.chat)


# ── 6. Stuck Fast Hands boomerang escalation (ON vs OFF) ────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize('auto_escalate', [True, False])
async def test_stuck_fast_hands_boomerang_on_and_off(
    quick_ask_app, settings_store, fast_settle, monkeypatch, auto_escalate
):
    app, _state = quick_ask_app
    app_settings.set_many({'COGNITRIX_QUICK_ASK_AUTO_ESCALATE_VISION': auto_escalate})

    agent = _make_agent(
        agent_id=f'asst-boom-{auto_escalate}',
        name='Assistant',
        owner_id='u1',
        tools=[_make_tool('Do In Window')],
    )
    await agent.save()

    async def fake_stuck_do(window_id, goal, *, agent, computer='person'):
        return ToolOutcome.failure('vision_loop_escalated', 'Stuck after 3 steps: modal dialog blocked clicks.')

    monkeypatch.setattr(qa, '_run_do_in_window', fake_stuck_do)

    full_agent_calls: list[str] = []

    async def fake_session_call(self, message, ag, *, output=None, **kwargs):
        full_agent_calls.append(str(message))
        self.update_history({'role': 'User', 'type': 'text', 'content': str(message)})
        self.update_history({'role': 'assistant', 'name': ag.name, 'type': 'text', 'content': 'Full agent completed it.'})
        await self.save()
        if output:
            await output({'type': 'generate', 'content': 'Full agent completed it.'})

    monkeypatch.setattr(Session, '__call__', fake_session_call)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp = await client.post(
            f'/agents/{agent.id}/quick-ask',
            json={
                'message': '/do Export CSV',
                'target_window': {'window_id': 555, 'app': 'Chrome', 'title': 'App'},
            },
        )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    started = next(p for ev, p in events if ev == 'computer_started')
    run = chat_runs.get_run('u1', started['session_id'])
    assert run is not None
    for _ in range(50):
        if not run.running:
            break
        await asyncio.sleep(0.02)
    assert run.status == 'complete'

    if auto_escalate:
        assert len(full_agent_calls) == 1
        assert 'Stuck after 3 steps' in full_agent_calls[0]
        saved = await Session.get(started['session_id'])
        assert saved is not None
        assert any('Full agent completed it.' in str(m.get('content', '')) for m in saved.chat)
    else:
        assert full_agent_calls == []
        saved = await Session.get(started['session_id'])
        assert saved is not None
        assert any('Stuck after 3 steps' in str(m.get('content', '')) for m in saved.chat)


# ── 7. Inline upgrade (escalate_to_agent mode='inline') ──────────────────────


@pytest.mark.asyncio
async def test_escalate_inline_upgrades_in_place_and_clears_turn_override(
    quick_ask_app, monkeypatch
):
    app, _state = quick_ask_app
    agent = _make_agent(
        agent_id='asst-inline',
        name='Assistant',
        owner_id='u1',
        llm=_make_llm('openai', 'gpt-5.4'),
    )
    await agent.save()

    async def fast_call(prompt, stream=True, tools=None):
        async def gen():
            yield LLMResponse(
                tool_calls=[{
                    'tool_call_id': 'tc-esc-1',
                    'name': 'escalate_to_agent',
                    'arguments': {'mode': 'inline', 'reason': 'Needs deep architecture tradeoff analysis'},
                }],
            )
        return gen()

    fake_fast = _FakeFastLLM(fast_call, llm_id='fast-llm-id')
    monkeypatch.setattr(qa, 'resolve_quick_ask_llm', lambda *a, **kw: (fake_fast, True))

    observed_overrides: list[Any] = []

    async def fake_session_call(self, message, ag, *, output=None, **kwargs):
        observed_overrides.append(providers_base.turn_llm_override.get())
        assert message == 'Compare Raft vs Paxos for our metadata store'
        # Verify synthetic escalate_to_agent was NOT saved to session.chat before upgrade!
        assert not any(
            'escalate_to_agent' in json.dumps(m, default=str) for m in (self.chat or [])
        )
        self.update_history({'role': 'User', 'type': 'text', 'content': message})
        self.update_history({'role': 'assistant', 'name': ag.name, 'type': 'text', 'content': 'Deep full comparison.'})
        await self.save()
        if output:
            await output({'type': 'generate', 'content': 'Deep full comparison.'})

    monkeypatch.setattr(Session, '__call__', fake_session_call)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp = await client.post(
            '/agents/asst-inline/quick-ask',
            json={'message': 'Compare Raft vs Paxos for our metadata store'},
        )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    ev_names = [ev for ev, _ in events]
    assert 'meta' in ev_names
    assert 'upgrading' in ev_names
    assert 'chunk' in ev_names
    assert 'done' in ev_names

    upgrading = next(p for ev, p in events if ev == 'upgrading')
    assert upgrading['reason'] == 'Needs deep architecture tradeoff analysis'
    assert upgrading['model'] == 'gpt-5.4'
    assert upgrading['session_id']

    chunks = ''.join(p['content'] for ev, p in events if ev == 'chunk')
    assert chunks == 'Deep full comparison.'

    done = next(p for ev, p in events if ev == 'done')
    assert done['escalated'] is True
    assert done['escalation_mode'] == 'inline'
    # turn_llm_override MUST have been cleared when running the full model.
    assert observed_overrides == [None]
    assert providers_base.turn_llm_override.get() is None


# ── 8. Background handoff survival + RunBusy handling ────────────────────────


@pytest.mark.asyncio
async def test_escalate_background_spawns_decoupled_run_and_survives_disconnect(
    quick_ask_app, monkeypatch
):
    app, _state = quick_ask_app
    agent = _make_agent(
        agent_id='asst-bg',
        name='Assistant',
        owner_id='u1',
        llm=_make_llm('openai', 'gpt-5.4'),
    )
    await agent.save()

    async def fast_call(prompt, stream=True, tools=None):
        async def gen():
            yield LLMResponse(
                tool_calls=[{
                    'tool_call_id': 'tc-bg-1',
                    'name': 'escalate_to_agent',
                    'arguments': {'mode': 'background', 'reason': 'Auditing PR #366 needs repo tools'},
                }],
            )
        return gen()

    fake_fast = _FakeFastLLM(fast_call, llm_id='fast-bg-id')
    monkeypatch.setattr(qa, 'resolve_quick_ask_llm', lambda *a, **kw: (fake_fast, True))

    bg_started = asyncio.Event()
    bg_release = asyncio.Event()

    async def fake_bg_session_call(self, message, ag, *, output=None, **kwargs):
        bg_started.set()
        await bg_release.wait()
        self.update_history({'role': 'User', 'type': 'text', 'content': message})
        self.update_history({'role': 'assistant', 'name': ag.name, 'type': 'text', 'content': 'PR #366 audit done.'})
        await self.save()
        if output:
            await output({'type': 'generate', 'content': 'PR #366 audit done.'})

    monkeypatch.setattr(Session, '__call__', fake_bg_session_call)

    transport = httpx.ASGITransport(app=app)
    received: list[tuple[str, dict[str, Any]]] = []
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        async with client.stream(
            'POST',
            '/agents/asst-bg/quick-ask',
            json={'message': 'Audit PR #366 and fix CI'},
        ) as resp:
            assert resp.status_code == 200
            cur_ev = 'message'
            async for line in resp.aiter_lines():
                if line.startswith('event:'):
                    cur_ev = line[len('event:'):].strip()
                elif line.startswith('data:'):
                    received.append((cur_ev, json.loads(line[len('data:'):].strip())))
                    if cur_ev == 'handoff':
                        # Simulate user pressing Esc immediately on handoff card.
                        break

    handoff = next(p for ev, p in received if ev == 'handoff')
    sid = handoff['session_id']
    run_id = handoff['run_id']
    assert handoff['agent_name'] == 'Assistant'
    assert 'Auditing PR #366' in handoff['summary']

    await asyncio.wait_for(bg_started.wait(), timeout=2.0)
    run = chat_runs.get_run('u1', sid)
    assert run is not None and run.run_id == run_id and run.running is True

    # While still running, a second background handoff on the SAME session handles RunBusy cleanly.
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp2 = await client.post(
            '/agents/asst-bg/quick-ask',
            json={'message': 'Also check lint', 'session_id': sid},
        )
    assert resp2.status_code == 200
    events2 = _parse_sse(resp2.text)
    # Steerable run -> cleanly steered into existing run without crashing!
    handoff2 = next(p for ev, p in events2 if ev == 'handoff')
    assert handoff2['run_id'] == run_id
    assert handoff2.get('steered') is True

    # Non-steerable RunBusy -> emits clean SSE error with code='run_busy'.
    run.steerable = False
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp3 = await client.post(
            '/agents/asst-bg/quick-ask',
            json={'message': 'Another request', 'session_id': sid},
        )
    assert resp3.status_code == 200
    events3 = _parse_sse(resp3.text)
    err3 = next(p for ev, p in events3 if ev == 'error')
    assert err3.get('code') == 'run_busy'

    bg_release.set()
    for _ in range(50):
        if not run.running:
            break
        await asyncio.sleep(0.02)
    assert run.status == 'complete'
    saved = await Session.get(sid)
    assert saved is not None
    assert any('PR #366 audit done.' in str(m.get('content', '')) for m in saved.chat)


# ── 9. Natural Skydive from Fast Triage & Templated Replies synergy ──────────


@pytest.mark.asyncio
async def test_natural_skydive_from_fast_triage_detaches_onto_chat_runs(
    quick_ask_app, fast_settle, monkeypatch
):
    app, _state = quick_ask_app
    agent = _make_agent(
        agent_id='asst-natsky',
        name='Assistant',
        owner_id='u1',
        tools=[_make_tool('Do In Window')],
    )
    await agent.save()

    async def fast_call(prompt, stream=True, tools=None):
        async def gen():
            yield LLMResponse(
                tool_calls=[{
                    'tool_call_id': 'tc-do-1',
                    'name': 'Do_In_Window',
                    'arguments': {'window_id': 321, 'goal': 'Click Download', 'computer': 'person'},
                }],
            )
        return gen()

    fake_fast = _FakeFastLLM(fast_call, llm_id='fast-nat-id')
    monkeypatch.setattr(qa, 'resolve_quick_ask_llm', lambda *a, **kw: (fake_fast, True))

    do_calls: list[dict[str, Any]] = []

    async def fake_do(window_id, goal, *, agent, computer='person'):
        do_calls.append({'window_id': window_id, 'goal': goal, 'computer': computer})
        return ToolOutcome.success('Clicked Download.')

    monkeypatch.setattr(qa, '_run_do_in_window', fake_do)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp = await client.post(
            '/agents/asst-natsky/quick-ask',
            json={
                'message': 'Click Download in Chrome',
                'target_window': {'window_id': 321, 'app': 'Chrome', 'title': 'Files'},
            },
        )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    started = next(p for ev, p in events if ev == 'computer_started')
    assert started['window_id'] == 321
    assert started['goal'] == 'Click Download'
    assert started['kind'] == 'do'

    run = chat_runs.get_run('u1', started['session_id'])
    assert run is not None
    for _ in range(50):
        if not run.running:
            break
        await asyncio.sleep(0.02)
    assert run.status == 'complete'
    assert do_calls == [{'window_id': 321, 'goal': 'Click Download', 'computer': 'person'}]


@pytest.mark.asyncio
async def test_fast_triage_preserves_templated_replies_synergy(quick_ask_app, monkeypatch):
    app, _state = quick_ask_app
    mem_tool = _make_tool('Memory')
    agent = _make_agent(
        agent_id='asst-tmpl',
        name='Assistant',
        owner_id='u1',
        tools=[mem_tool],
    )
    await agent.save()

    llm_calls = 0

    async def fast_call(prompt, stream=True, tools=None):
        nonlocal llm_calls
        llm_calls += 1

        async def gen():
            yield LLMResponse(
                tool_calls=[{
                    'tool_call_id': 'tc-mem-1',
                    'name': 'Memory',
                    'arguments': {'action': 'save', 'content': 'User prefers dark mode'},
                }],
            )
        return gen()

    fake_fast = _FakeFastLLM(fast_call, llm_id='fast-tmpl-id')
    monkeypatch.setattr(qa, 'resolve_quick_ask_llm', lambda *a, **kw: (fake_fast, True))

    async def fake_call_tools(self, tool_calls, interface='web'):
        return {
            'type': 'tool_calls_result',
            'result': [{
                'tool_call_id': 'tc-mem-1',
                'data': 'Memory saved (id m-1, global): User prefers dark mode',
                'success': True,
                'outcome': ToolOutcome.success('Memory saved (id m-1, global): User prefers dark mode').model_dump(),
            }],
        }

    monkeypatch.setattr(Agent, 'call_tools', fake_call_tools)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp = await client.post(
            '/agents/asst-tmpl/quick-ask',
            json={'message': 'Remember that I prefer dark mode'},
        )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    # Only ONE LLM round should have run: templated_replies short-circuited round 2!
    assert llm_calls == 1
    chunks = ''.join(p['content'] for ev, p in events if ev == 'chunk')
    assert 'Saved to memory' in chunks
    done = next(p for ev, p in events if ev == 'done')
    assert done.get('templated_reply') is True


@pytest.mark.asyncio
async def test_fast_fallback_applies_low_effort_and_fast_tier_speed_context(
    quick_ask_app, monkeypatch
):
    app, _state = quick_ask_app
    agent = _make_agent(
        agent_id='asst-fb',
        name='Assistant',
        owner_id='u1',
        llm=_make_llm('claude-code', 'claude-opus-5-5'),
    )
    await agent.save()

    # No direct-API small model usable -> resolve returns (agent.llm, False).
    monkeypatch.setattr(qa, 'resolve_quick_ask_llm', lambda ag, **kw: (ag.llm, False))

    observed_speed: list[tuple[Any, Any]] = []

    async def fake_session_call(self, message, ag, *, output=None, **kwargs):
        observed_speed.append((
            providers_base.turn_reasoning_effort.get(),
            providers_base.turn_service_tier.get(),
        ))
        if output:
            await output({'type': 'generate', 'content': 'Fallback answer'})

    monkeypatch.setattr(Session, '__call__', fake_session_call)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp = await client.post(
            '/agents/asst-fb/quick-ask',
            json={'message': 'What is 2 + 2?', 'mode': 'auto'},
        )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    assert observed_speed == [('low', 'fast')]
    done = next(p for ev, p in events if ev == 'done')
    assert done['path'] == 'fast_fallback'


# ── 10. GET /computer/quick-targets ──────────────────────────────────────────


def test_computer_quick_targets_lists_non_cognitrix_windows_and_foreground(
    quick_ask_app, monkeypatch
):
    app, _state = quick_ask_app

    class FakeBackend:
        def __init__(self, fg: int):
            self._fg = fg

        def foreground(self) -> int:
            return self._fg

    class FakeDriver:
        def __init__(self, fg: int):
            self.backend = FakeBackend(fg)

        def list_windows(self):
            return [
                WindowInfo(id=101, title='Cognitrix', app='cognitrix-desktop.exe', pid=10, own=True),
                WindowInfo(id=102, title='Cognitrix Helper', app='cognitrix.exe', pid=11, own=False),
                WindowInfo(id=201, title='GitHub — PR #366', app='chrome.exe', pid=20, own=False),
                WindowInfo(id=202, title='notes.txt - Notepad', app='notepad.exe', pid=21, own=False),
            ]

    import cognitrix.computer as computer_pkg

    monkeypatch.setattr(computer_pkg, 'get_driver', lambda: FakeDriver(fg=201))

    client = TestClient(app)
    res = client.get('/computer/quick-targets')
    assert res.status_code == 200, res.text
    body = res.json()
    assert body['available'] is True
    assert body['foreground_window_id'] == 201
    assert body['windows'] == [
        {'window_id': 201, 'app': 'chrome.exe', 'title': 'GitHub — PR #366'},
        {'window_id': 202, 'app': 'notepad.exe', 'title': 'notes.txt - Notepad'},
    ]

    # When Cognitrix itself is foreground, foreground_window_id is None.
    monkeypatch.setattr(computer_pkg, 'get_driver', lambda: FakeDriver(fg=101))
    res_own_fg = client.get('/computer/quick-targets')
    assert res_own_fg.status_code == 200
    assert res_own_fg.json()['foreground_window_id'] is None

    # When driver is unavailable, returns available: False gracefully.
    def _boom():
        raise computer_pkg.Unsupported('No driver')

    monkeypatch.setattr(computer_pkg, 'get_driver', _boom)
    res_unavail = client.get('/computer/quick-targets')
    assert res_unavail.status_code == 200
    assert res_unavail.json() == {'available': False, 'foreground_window_id': None, 'windows': []}


def test_computer_quick_targets_rejects_api_key_via_jwt_only(tmp_path):
    async def init_db():
        await DBMS.initialize_async('sqlite', database=str(tmp_path / 'qt_auth.db'))
        await _ensure_schema()

    asyncio.run(init_db())
    app = FastAPI()
    app.include_router(quick_ask_routes.quick_ask_api)

    api_key = SimpleNamespace(
        id='k1',
        scopes=['read', 'write', 'chat'],
        allowed_agents=None,
        allowed_teams=None,
        has_scope=lambda s: True,
        agent_allowed=lambda a: True,
    )
    app.dependency_overrides[get_auth_context] = lambda: _make_ctx('u1', api_key=api_key)

    client = TestClient(app)
    res = client.get('/computer/quick-targets')
    assert res.status_code == 403


# ── 11. Auth & session ownership parity on POST /agents/{id}/quick-ask ───────


def test_quick_ask_auth_and_ownership_parity(quick_ask_app, monkeypatch):
    app, state = quick_ask_app

    async def setup_agents():
        a1 = _make_agent(agent_id='a-u1', name='Assistant', owner_id='u1')
        a2 = _make_agent(agent_id='a-u2', name='Private', owner_id='u2')
        await a1.save()
        await a2.save()
        s2 = Session(id='sess-u2', agent_id='a-u1', user_id='u2')
        await s2.save()

    asyncio.run(setup_agents())
    client = TestClient(app)

    # 1. Missing agent -> 404.
    assert client.post('/agents/does-not-exist/quick-ask', json={'message': 'hi'}).status_code == 404

    # 2. Another user's private agent -> 404.
    assert client.post('/agents/a-u2/quick-ask', json={'message': 'hi'}).status_code == 404

    # 3. Empty/whitespace message -> 400.
    assert client.post('/agents/a-u1/quick-ask', json={'message': '   '}).status_code == 400

    # 4. Foreign / unbound session_id -> 404 (no Session-row oracle).
    assert client.post(
        '/agents/a-u1/quick-ask',
        json={'message': 'hello', 'session_id': 'sess-u2'},
    ).status_code == 404

    # 5. API key not allowed for this agent -> 403.
    restricted_key = SimpleNamespace(
        id='k-restricted',
        scopes=['chat'],
        allowed_agents=['other-agent'],
        allowed_teams=None,
        has_scope=lambda s: s == 'chat',
        agent_allowed=lambda aid: aid == 'other-agent',
    )
    state['ctx'] = _make_ctx('u1', api_key=restricted_key)
    assert client.post('/agents/a-u1/quick-ask', json={'message': 'hello'}).status_code == 403

    # 6. API key missing 'chat' scope -> 403.
    no_chat_key = SimpleNamespace(
        id='k-read-only',
        scopes=['read'],
        allowed_agents=None,
        allowed_teams=None,
        has_scope=lambda s: s == 'read',
        agent_allowed=lambda aid: True,
    )
    state['ctx'] = _make_ctx('u1', api_key=no_chat_key)
    assert client.post('/agents/a-u1/quick-ask', json={'message': 'hello'}).status_code == 403


# ── 12. Fast Q&A streaming, natural show, specialist auto vs fast, deep retry ─


@pytest.mark.asyncio
async def test_fast_qa_streams_persists_history_and_emits_timing(quick_ask_app, monkeypatch):
    app, _state = quick_ask_app
    agent = _make_agent(
        agent_id='asst-qa',
        name='Assistant',
        owner_id='u1',
        tools=[_make_tool('Memory'), _make_tool('Bash')],
    )
    await agent.save()
    orig_model = agent.llm.model
    orig_tools = [t.name for t in agent.tools]

    captured_prompts: list[Any] = []
    captured_tools: list[Any] = []

    async def fast_call(prompt, stream=True, tools=None):
        captured_prompts.append(prompt)
        captured_tools.append(tools)

        async def gen():
            yield LLMResponse(current_chunk='18% of 420 is ', llm_response='18% of 420 is ')
            yield LLMResponse(current_chunk='75.6.', llm_response='18% of 420 is 75.6.')
        return gen()

    fake_fast = _FakeFastLLM(fast_call, llm_id='fast-qa-id', provider='anthropic', model='claude-haiku-5-5')
    monkeypatch.setattr(qa, 'resolve_quick_ask_llm', lambda *a, **kw: (fake_fast, True))

    timings: list[dict[str, Any]] = []
    monkeypatch.setattr(timing_log, 'emit', lambda kind, **kw: timings.append({'kind': kind, **kw}))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp = await client.post(
            '/agents/asst-qa/quick-ask',
            json={
                'message': "What's 18% of 420?",
                'input_source': 'voice',
                'target_window': {'window_id': 88, 'app': 'Calc', 'title': 'Calculator'},
            },
        )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    meta = next(p for ev, p in events if ev == 'meta')
    assert meta['mode'] == 'fast'
    assert meta['model'] == 'claude-haiku-5-5'
    assert meta['provider'] == 'anthropic'
    assert ''.join(p['content'] for ev, p in events if ev == 'chunk') == '18% of 420 is 75.6.'

    # Curated tool schemas sent to fast model: Memory + escalate_to_agent, NEVER Bash.
    sent_tool_names = {t['function']['name'].lower() for t in (captured_tools[0] or [])}
    assert sent_tool_names == {'memory', 'escalate_to_agent'}
    # Lean prompt includes voice hint & active window line, <1000 tokens.
    sys_prompt = captured_prompts[0][0]['content']
    assert 'Active user window: Calc — "Calculator" (window_id=88)' in sys_prompt
    assert 'voice' in sys_prompt.lower()
    assert estimate_tokens(sys_prompt) < 1000

    # Saved agent was never mutated.
    reloaded = await Agent.find_one({'id': 'asst-qa'})
    assert reloaded is not None
    assert reloaded.llm.model == orig_model
    assert [t.name for t in reloaded.tools] == orig_tools

    # History persisted on session.
    saved = await Session.get(meta['session_id'])
    assert saved is not None
    assert any('75.6.' in str(m.get('content', '')) for m in saved.chat)

    qa_timing = next(r for r in timings if r['kind'] == 'quick_ask')
    assert qa_timing['path'] == 'fast'
    assert qa_timing['input_source'] == 'voice'
    assert qa_timing['provider'] == 'anthropic'
    assert qa_timing['model'] == 'claude-haiku-5-5'
    assert qa_timing['ttft_ms'] is not None
    assert qa_timing['elapsed_ms'] is not None
    assert qa_timing['escalated'] is False


@pytest.mark.asyncio
async def test_natural_skydive_show_on_screen_from_fast_triage(
    quick_ask_app, fast_settle, monkeypatch
):
    app, _state = quick_ask_app
    agent = _make_agent(
        agent_id='asst-natshow',
        name='Assistant',
        owner_id='u1',
        tools=[_make_tool('Show On Screen')],
    )
    await agent.save()

    async def fast_call(prompt, stream=True, tools=None):
        async def gen():
            yield LLMResponse(
                tool_calls=[{
                    'tool_call_id': 'tc-show-1',
                    'name': 'Show_On_Screen',
                    'arguments': {'kind': 'circle', 'x': 250, 'y': 140, 'label': 'Webhooks', 'window_id': 612},
                }],
            )
        return gen()

    fake_fast = _FakeFastLLM(fast_call, llm_id='fast-natshow-id')
    monkeypatch.setattr(qa, 'resolve_quick_ask_llm', lambda *a, **kw: (fake_fast, True))

    show_calls: list[dict[str, Any]] = []

    async def fake_show(*, parent, **kwargs):
        show_calls.append(kwargs)
        return ToolOutcome.success('Showing circle at (250, 140).')

    monkeypatch.setattr(qa, '_run_show_on_screen', fake_show)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp = await client.post(
            '/agents/asst-natshow/quick-ask',
            json={
                'message': 'Show me where Webhooks is',
                'target_window': {'window_id': 612, 'app': 'Chrome', 'title': 'Repo Settings'},
            },
        )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    started = next(p for ev, p in events if ev == 'computer_started')
    assert started['kind'] == 'show'
    assert started['window_id'] == 612

    run = chat_runs.get_run('u1', started['session_id'])
    assert run is not None
    for _ in range(50):
        if not run.running:
            break
        await asyncio.sleep(0.02)
    assert run.status == 'complete'
    assert show_calls == [{'kind': 'circle', 'x': 250, 'y': 140, 'label': 'Webhooks', 'window_id': 612}]


@pytest.mark.asyncio
async def test_specialist_defaults_to_full_model_and_retry_full_bypasses_fast(
    quick_ask_app, monkeypatch
):
    app, _state = quick_ask_app
    main_agent = _make_agent(agent_id='main-a', name='Assistant', owner_id='u1')
    main_agent.automation = {'standing': {'primary': True}}
    await main_agent.save()

    coder_agent = _make_agent(agent_id='spec-coder', name='Coder', owner_id='u1')
    await coder_agent.save()

    full_calls: list[str] = []

    async def fake_session_call(self, message, ag, *, output=None, **kwargs):
        full_calls.append(f'{ag.id}:{message}')
        if output:
            await output({'type': 'generate', 'content': f'Full reply from {ag.name}'})

    monkeypatch.setattr(Session, '__call__', fake_session_call)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        # Specialist in mode='auto' -> runs full model directly (no fast triage).
        resp_coder = await client.post(
            '/agents/spec-coder/quick-ask',
            json={'message': 'Refactor this function', 'mode': 'auto'},
        )
        assert resp_coder.status_code == 200
        ev_coder = _parse_sse(resp_coder.text)
        meta_coder = next(p for ev, p in ev_coder if ev == 'meta')
        assert meta_coder['mode'] == 'deep'
        assert meta_coder['fast'] is False
        done_coder = next(p for ev, p in ev_coder if ev == 'done')
        assert done_coder['path'] == 'deep'

        # Main assistant with retry_full=True -> runs full model directly on same session.
        resp_retry = await client.post(
            '/agents/main-a/quick-ask',
            json={'message': 'Go deeper on this', 'mode': 'fast', 'retry_full': True},
        )
        assert resp_retry.status_code == 200
        ev_retry = _parse_sse(resp_retry.text)
        meta_retry = next(p for ev, p in ev_retry if ev == 'meta')
        assert meta_retry['mode'] == 'deep'
        assert meta_retry['fast'] is False

    assert full_calls == [
        'spec-coder:Refactor this function',
        'main-a:Go deeper on this',
    ]


@pytest.mark.asyncio
async def test_run_direct_show_vision_locator_and_control_fallback(monkeypatch):
    from cognitrix.tools import computer as computer_tools

    agent = _make_agent(agent_id='asst-show-unit', name='Assistant', owner_id='u1')

    look_output = (
        "Window 42 'Settings', snapshot s1.\n"
        "Controls (2 of 2):\n"
        "[0] Button 'General' at (120,80)\n"
        "[1] Button 'Webhook Settings' at (420,210)\n"
    )
    monkeypatch.setattr(
        computer_tools,
        'look_at_window',
        lambda **kw: ToolOutcome.success(look_output),
    )

    shown_calls: list[dict[str, Any]] = []

    async def fake_show(*, parent, **kw):
        shown_calls.append(kw)
        return ToolOutcome.success('Showing highlight.')

    monkeypatch.setattr(qa, '_run_show_on_screen', fake_show)

    # 1. Fast vision locator returns structured JSON highlight coordinates.
    async def locator_handler(prompt, stream=False, tools=None):
        return LLMResponse(
            chunks=['{"kind":"highlight","x":380,"y":190,"width":140,"height":40,"label":"Webhooks","summary":"Here are the webhook settings."}']
        )

    out1 = await qa._run_direct_show(
        agent,
        42,
        'webhook settings',
        fast_llm=_FakeFastLLM(locator_handler),
    )
    assert out1.status == 'success'
    assert 'Here are the webhook settings.' in out1.text
    assert shown_calls[-1] == {
        'kind': 'highlight',
        'x': 380.0,
        'y': 190.0,
        'width': 140.0,
        'height': 40.0,
        'label': 'Webhooks',
        'window_id': 42,
    }

    # 2. When locator returns invalid output, falls back to matching control coordinates.
    async def bad_locator(prompt, stream=False, tools=None):
        return LLMResponse(chunks=['not json'])

    out2 = await qa._run_direct_show(
        agent,
        42,
        'webhook settings',
        fast_llm=_FakeFastLLM(bad_locator),
    )
    assert out2.status == 'success'
    assert shown_calls[-1]['kind'] == 'highlight'
    assert shown_calls[-1]['x'] == 360.0
    assert shown_calls[-1]['y'] == 188.0
    assert shown_calls[-1]['window_id'] == 42

