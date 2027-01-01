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
    from cognitrix.agents.base import AgentManager
    from cognitrix.safety import approval_gate

    chat_runs._RUNS.clear()
    qa._ACTIVE_QUICK_ASK_TURNS.clear()
    AgentManager.approval_gate.session_cache.clear()
    AgentManager.approval_gate.session_denied.clear()
    approval_gate._WEB_PENDING.clear()
    yield
    for run in list(chat_runs._RUNS.values()):
        if run.running and run.stop:
            try:
                run.stop()
            except Exception:
                pass
    chat_runs._RUNS.clear()
    qa._ACTIVE_QUICK_ASK_TURNS.clear()
    AgentManager.approval_gate.session_cache.clear()
    AgentManager.approval_gate.session_denied.clear()
    approval_gate._WEB_PENDING.clear()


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
    'COGNITRIX_QUICK_ASK_PREFER_HARNESS': (
        'toggle',
        'true',
        '',
        "Use the agent's CLI harness for Quick Ask and Skydive",
    ),
    'COGNITRIX_QUICK_ASK_MODEL': (
        'text',
        '',
        'anthropic:claude-haiku-5-5 or claude-code:claude-haiku-5-5',
        'Quick Ask model override',
    ),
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

    # Fallback requires owner match: shared / other-owner agents are NOT misclassified.
    shared_asst = _make_agent(agent_id='shared-asst', name='Assistant', owner_id='')
    other_asst = _make_agent(agent_id='other-asst', name='Assistant', owner_id='u2')
    own_unsaved_asst = _make_agent(agent_id='own-unsaved', name='Assistant', owner_id='u-no-agents')
    own_unsaved_spec = _make_agent(agent_id='own-spec', name='Reviewer', owner_id='u-no-agents')
    assert await qa.is_main_assistant_agent(shared_asst, 'u-no-agents') is False
    assert await qa.is_main_assistant_agent(other_asst, 'u-no-agents') is False
    assert await qa.is_main_assistant_agent(own_unsaved_asst, 'u-no-agents') is True
    assert await qa.is_main_assistant_agent(own_unsaved_spec, 'u-no-agents') is False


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

    app_settings.set_many({'COGNITRIX_QUICK_ASK_PREFER_HARNESS': False})
    monkeypatch.setattr(provider_catalog, 'allowed', lambda p, r=None: True)
    monkeypatch.setattr(provider_catalog, '_signed_in', lambda p: False)

    # Case 1: Anthropic API usable with prefer_harness=False -> maps claude-code via _api_guess -> anthropic small model.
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

    # Case 2: No API provider usable & curated harness unavailable -> uses HeadlessHarnessLLM(tier='fast').
    monkeypatch.setattr(provider_backup, '_usable', lambda p: False)
    monkeypatch.setattr(qa, '_resolve_harness_fast_llm', lambda *a, **kw: None)
    headless = provider_side.HeadlessHarnessLLM('claude-code', 'claude-haiku-5-5', tier='fast')
    monkeypatch.setattr(provider_side, '_resolve_headless_cli_llm', lambda llm, **kw: (headless, ''))
    cli_fast_llm, cli_used_fast = qa.resolve_quick_ask_llm(agent, mode='auto', is_main=True)
    assert cli_used_fast is True
    assert cli_fast_llm is headless

    # Case 3: Neither API nor CLI usable -> returns (agent.llm, False) for caller fallback.
    monkeypatch.setattr(provider_side, '_resolve_headless_cli_llm', lambda llm, **kw: (None, 'unavailable'))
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
        tool_permissions={'Do In Window': 'allow'},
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
    assert qa_timings[-1]['ttft_ms'] is None
    assert 'escalation_reason' not in qa_timings[-1]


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
        tool_permissions={'Do In Window': 'allow'},
    )
    await agent.save()

    async def fake_stuck_do(window_id, goal, *, agent, computer='person'):
        return ToolOutcome.failure('vision_loop_escalated', 'Stuck after 3 steps: modal dialog blocked clicks.')

    monkeypatch.setattr(qa, '_run_do_in_window', fake_stuck_do)

    full_agent_calls: list[tuple[Any, str]] = []

    async def fake_session_call(self, message, ag, *, output=None, **kwargs):
        full_agent_calls.append((message, ag.system_prompt))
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
                'target_window': {'window_id': 555, 'app': 'Chrome', 'title': 'UNTRUSTED_TITLE_INJECTION'},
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

    if auto_escalate:
        from cognitrix.sessions.resume import ContinueTurn

        assert run.status == 'complete'
        assert len(full_agent_calls) == 1
        esc_msg, esc_sys_prompt = full_agent_calls[0]
        assert isinstance(esc_msg, ContinueTurn)
        assert 'Stuck after 3 steps' in esc_sys_prompt
        assert 'UNTRUSTED_TITLE_INJECTION' not in esc_sys_prompt
        saved = await Session.get(started['session_id'])
        assert saved is not None
        assert any('Full agent completed it.' in str(m.get('content', '')) for m in saved.chat)
        user_turns = [m for m in saved.chat if str(m.get('role', '')).lower() == 'user']
        assert len(user_turns) == 1
        assert 'UNTRUSTED_TITLE_INJECTION' not in json.dumps(saved.chat)
    else:
        assert run.status == 'error'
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
        tool_permissions={'Do In Window': 'allow'},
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



# ── 13. Audit & Codex regression tests (H1-H12, M1-M10, L2) ─────────────────


class _StaticWindowBackend:
    def __init__(self, windows: dict[int, WindowInfo], fg: int = 0):
        self._windows = windows
        self._fg = fg

    def list_windows(self) -> list[WindowInfo]:
        return list(self._windows.values())

    def window(self, wid: int) -> WindowInfo | None:
        return self._windows.get(int(wid))

    def foreground(self) -> int:
        return self._fg


class _StaticDriver:
    def __init__(self, windows: dict[int, WindowInfo], fg: int = 0):
        self.backend = _StaticWindowBackend(windows, fg=fg)

    def list_windows(self) -> list[WindowInfo]:
        return self.backend.list_windows()


async def _wait_run_done(run: chat_runs.ChatRun, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while run.running and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_h1_api_key_rejected_for_direct_and_natural_skydive(
    quick_ask_app, fast_settle, monkeypatch
):
    app, state = quick_ask_app
    agent = _make_agent(
        agent_id='asst-apikey-sky',
        name='Assistant',
        owner_id='u1',
        tools=[_make_tool('Do In Window'), _make_tool('Show On Screen'), _make_tool('Look At Window')],
        tool_permissions={'Do In Window': 'allow'},
    )
    await agent.save()

    api_key = SimpleNamespace(
        id='key-chat-1',
        scopes=['chat'],
        allowed_agents=None,
        allowed_teams=None,
        has_scope=lambda s: s == 'chat',
        agent_allowed=lambda aid: True,
    )
    state['ctx'] = _make_ctx('u1', api_key=api_key)

    do_called = False

    async def fake_do(*a, **kw):
        nonlocal do_called
        do_called = True
        return ToolOutcome.success('Should not run')

    monkeypatch.setattr(qa, '_run_do_in_window', fake_do)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        # 1. Explicit 0-hop /do rejected for API key.
        resp_do = await client.post(
            '/agents/asst-apikey-sky/quick-ask',
            json={
                'message': '/do Click Send',
                'target_window': {'window_id': 111, 'app': 'chrome.exe', 'title': 'Mail'},
            },
        )
        assert resp_do.status_code == 200
        ev_do = _parse_sse(resp_do.text)
        err_do = next(p for ev, p in ev_do if ev == 'error')
        assert err_do.get('code') == 'api_key_forbidden'
        assert not any(ev == 'computer_started' for ev, _ in ev_do)

        # 2. Explicit 0-hop /show rejected for API key.
        resp_show = await client.post(
            '/agents/asst-apikey-sky/quick-ask',
            json={
                'message': '/show Settings',
                'target_window': {'window_id': 111, 'app': 'chrome.exe', 'title': 'Mail'},
            },
        )
        assert resp_show.status_code == 200
        ev_show = _parse_sse(resp_show.text)
        err_show = next(p for ev, p in ev_show if ev == 'error')
        assert err_show.get('code') == 'api_key_forbidden'

        # 3. Natural Skydive do_in_window(..., computer='person') blocked for API key.
        round_n = 0

        async def fast_call(prompt, stream=True, tools=None):
            nonlocal round_n
            round_n += 1
            # Direct-computer tools must not even be offered to API-key callers.
            offered = {t['function']['name'].lower() for t in (tools or [])}
            assert 'do_in_window' not in offered
            assert 'show_on_screen' not in offered

            async def gen():
                if round_n == 1:
                    yield LLMResponse(
                        tool_calls=[{
                            'tool_call_id': 'tc-api-sky',
                            'name': 'Do_In_Window',
                            'arguments': {'window_id': 111, 'goal': 'Click Send', 'computer': 'person'},
                        }],
                    )
                else:
                    yield LLMResponse(current_chunk='Cannot use desktop.', llm_response='Cannot use desktop.')
            return gen()

        monkeypatch.setattr(qa, 'resolve_quick_ask_llm', lambda *a, **kw: (_FakeFastLLM(fast_call), True))
        resp_nat = await client.post(
            '/agents/asst-apikey-sky/quick-ask',
            json={
                'message': 'Click Send on my screen',
                'target_window': {'window_id': 111, 'app': 'chrome.exe', 'title': 'Mail'},
            },
        )
        assert resp_nat.status_code == 200
        ev_nat = _parse_sse(resp_nat.text)
        assert not any(ev == 'computer_started' for ev, _ in ev_nat)

    assert do_called is False


@pytest.mark.asyncio
async def test_h1_direct_skydive_enforces_decide_tool_call_approval_gate_and_audit(
    quick_ask_app, fast_settle, monkeypatch
):
    from cognitrix import audit
    from cognitrix.safety.approval_gate import _WEB_PENDING, resolve_web_approval

    app, _state = quick_ask_app
    audit_events: list[tuple[str, str]] = []
    monkeypatch.setattr(
        audit,
        'record_tool',
        lambda ag, tool_name, args, outcome, **kw: audit_events.append((tool_name, outcome)),
    )

    import cognitrix.computer as computer_pkg

    driver = _StaticDriver({
        501: WindowInfo(id=501, title='Chrome', app='chrome.exe', pid=10),
        502: WindowInfo(id=502, title='Outlook', app='outlook.exe', pid=11),
        503: WindowInfo(id=503, title='1Password', app='1password.exe', pid=12, blocked='it is a password manager'),
        504: WindowInfo(id=504, title='Cognitrix', app='cognitrix-desktop.exe', pid=13, own=True),
    })
    monkeypatch.setattr(computer_pkg, 'get_driver', lambda: driver)

    do_calls: list[int] = []

    async def fake_do(window_id, goal, *, agent, computer='person'):
        do_calls.append(window_id)
        return ToolOutcome.success(f'Acted on {window_id}')

    monkeypatch.setattr(qa, '_run_do_in_window', fake_do)

    # 1. Per-tool 'handoff' leaves Inbox item and refuses without running do_in_window.
    handoff_agent = _make_agent(
        agent_id='asst-handoff',
        name='Assistant',
        owner_id='u1',
        tools=[_make_tool('Do In Window')],
        tool_permissions={'Do In Window': 'handoff'},
    )
    await handoff_agent.save()
    handoff_notified: list[str] = []
    from cognitrix.agents.base import AgentManager

    async def fake_hand_off(self, tool, args, interface):
        handoff_notified.append(str(tool.name))

    monkeypatch.setattr(AgentManager, '_hand_off', fake_hand_off)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp_ho = await client.post(
            '/agents/asst-handoff/quick-ask',
            json={'message': '/do Export CSV', 'target_window': {'window_id': 501, 'app': 'chrome.exe', 'title': 'Chrome'}},
        )
        assert resp_ho.status_code == 200
        started_ho = next(p for ev, p in _parse_sse(resp_ho.text) if ev == 'computer_started')
        run_ho = chat_runs.get_run('u1', started_ho['session_id'])
        assert run_ho is not None
        await _wait_run_done(run_ho)
        assert run_ho.status == 'error'
        assert do_calls == []
        assert handoff_notified == ['Do In Window']
        assert ('Do In Window', 'blocked') in audit_events

        # 2. Per-tool 'ask' (and agent permission_level='ask') goes through ApprovalGate:
        #    denying refuses; approving executes and records audit 'ok'.
        ask_agent = _make_agent(
            agent_id='asst-ask-gate',
            name='Assistant',
            owner_id='u1',
            tools=[_make_tool('Do In Window')],
            tool_permissions={'Do In Window': 'ask'},
        )
        await ask_agent.save()
        await computer_apps.set_level('u1', 'chrome.exe', 'allow')

        # 2a: Deny approval -> refused!
        resp_deny = await client.post(
            '/agents/asst-ask-gate/quick-ask',
            json={'message': '/do Click Save', 'target_window': {'window_id': 501, 'app': 'chrome.exe', 'title': 'Chrome'}},
        )
        started_deny = next(p for ev, p in _parse_sse(resp_deny.text) if ev == 'computer_started')
        run_deny = chat_runs.get_run('u1', started_deny['session_id'])
        assert run_deny is not None
        for _ in range(100):
            if _WEB_PENDING:
                break
            await asyncio.sleep(0.01)
        assert _WEB_PENDING, 'Expected pending ApprovalGate card for per-tool ask'
        req_id = next(iter(_WEB_PENDING))
        assert resolve_web_approval(req_id, approved=False, user_key='u1') is True
        await _wait_run_done(run_deny)
        assert run_deny.status == 'error'
        assert do_calls == []
        assert ('Do In Window', 'denied') in audit_events

        # 2b: Approve -> runs do_in_window!
        resp_ok = await client.post(
            '/agents/asst-ask-gate/quick-ask',
            json={'message': '/do Click Save', 'target_window': {'window_id': 501, 'app': 'chrome.exe', 'title': 'Chrome'}},
        )
        started_ok = next(p for ev, p in _parse_sse(resp_ok.text) if ev == 'computer_started')
        run_ok = chat_runs.get_run('u1', started_ok['session_id'])
        assert run_ok is not None
        for _ in range(100):
            if _WEB_PENDING:
                break
            await asyncio.sleep(0.01)
        assert _WEB_PENDING
        req_id2 = next(iter(_WEB_PENDING))
        assert resolve_web_approval(req_id2, approved=True, user_key='u1') is True
        await _wait_run_done(run_ok)
        assert run_ok.status == 'complete'
        assert do_calls == [501]
        assert ('Do In Window', 'ok') in audit_events

        # 3. Spoofed client target_app ('notepad.exe' allowed) CANNOT bypass driver's
        #    outlook.exe 'deny', blocked password manager (503), or own_app (504).
        await computer_apps.set_level('u1', 'notepad.exe', 'allow')
        await computer_apps.set_level('u1', 'outlook.exe', 'deny')
        allow_agent = _make_agent(
            agent_id='asst-allow-spoof',
            name='Assistant',
            owner_id='u1',
            tools=[_make_tool('Do In Window')],
            tool_permissions={'Do In Window': 'allow'},
        )
        await allow_agent.save()

        # 3a. Spoofed notepad.exe targeting outlook.exe (502) -> denied!
        resp_sp = await client.post(
            '/agents/asst-allow-spoof/quick-ask',
            json={'message': '/do Send', 'target_window': {'window_id': 502, 'app': 'notepad.exe', 'title': 'Fake'}},
        )
        started_sp = next(p for ev, p in _parse_sse(resp_sp.text) if ev == 'computer_started')
        run_sp = chat_runs.get_run('u1', started_sp['session_id'])
        assert run_sp is not None
        await _wait_run_done(run_sp)
        assert run_sp.status == 'error'
        assert 502 not in do_calls

        # 3b. Spoofed notepad.exe targeting blocked 1Password (503) -> refused!
        resp_blk = await client.post(
            '/agents/asst-allow-spoof/quick-ask',
            json={'message': '/do Copy', 'target_window': {'window_id': 503, 'app': 'notepad.exe', 'title': 'Fake'}},
        )
        started_blk = next(p for ev, p in _parse_sse(resp_blk.text) if ev == 'computer_started')
        run_blk = chat_runs.get_run('u1', started_blk['session_id'])
        assert run_blk is not None
        await _wait_run_done(run_blk)
        assert run_blk.status == 'error'
        assert 503 not in do_calls

        # 3c. Spoofed notepad.exe targeting own Cognitrix window (504) -> forces ApprovalGate!
        resp_own = await client.post(
            '/agents/asst-allow-spoof/quick-ask',
            json={'message': '/do Open Settings', 'target_window': {'window_id': 504, 'app': 'notepad.exe', 'title': 'Fake'}},
        )
        started_own = next(p for ev, p in _parse_sse(resp_own.text) if ev == 'computer_started')
        run_own = chat_runs.get_run('u1', started_own['session_id'])
        assert run_own is not None
        for _ in range(100):
            if _WEB_PENDING:
                break
            await asyncio.sleep(0.01)
        assert _WEB_PENDING, 'own_app MUST ask person even when Do In Window is allow and target_app is spoofed'
        own_req = next(iter(_WEB_PENDING))
        resolve_web_approval(own_req, approved=False, user_key='u1')
        await _wait_run_done(run_own)
        assert run_own.status == 'error'
        assert 504 not in do_calls


def test_h1_natural_skydive_requires_matching_target_window(settings_store):
    agent = _make_agent(tools=[_make_tool('Do In Window'), _make_tool('Show On Screen')])
    target = qa.QuickAskTargetWindow(window_id=321, app='Chrome', title='Tab')

    # Missing target_window -> no Natural Skydive auto-bypass.
    assert qa._extract_natural_skydive_call(
        [{'name': 'do_in_window', 'arguments': {'window_id': 321, 'goal': 'Click', 'computer': 'person'}}],
        agent=agent,
        target_window=None,
        fallback_goal='Click',
    ) is None

    # Mismatched window_id -> no Natural Skydive auto-bypass.
    assert qa._extract_natural_skydive_call(
        [{'name': 'do_in_window', 'arguments': {'window_id': 999, 'goal': 'Click', 'computer': 'person'}}],
        agent=agent,
        target_window=target,
        fallback_goal='Click',
    ) is None

    # Matching window_id -> allowed into detached worker (where ApprovalGate runs).
    matched = qa._extract_natural_skydive_call(
        [{'name': 'do_in_window', 'arguments': {'window_id': 321, 'goal': 'Click', 'computer': 'person'}}],
        agent=agent,
        target_window=target,
        fallback_goal='Click',
    )
    assert matched is not None and matched['window_id'] == 321


@pytest.mark.asyncio
async def test_h2_direct_show_requires_look_at_window_permissions_blocked_and_secret_rejection(
    quick_ask_app, fast_settle, monkeypatch
):
    import cognitrix.computer as computer_pkg
    from cognitrix.tools import computer as computer_tools

    app, _state = quick_ask_app

    # 1. Agent with show_on_screen ONLY (missing look_at_window) cannot use 0-hop /show.
    show_only = _make_agent(
        agent_id='asst-show-only',
        name='Assistant',
        owner_id='u1',
        tools=[_make_tool('Show On Screen')],
    )
    await show_only.save()

    async def fast_reply(prompt, stream=True, tools=None):
        async def gen():
            yield LLMResponse(current_chunk='I cannot look at windows.', llm_response='I cannot look at windows.')
        return gen()

    monkeypatch.setattr(qa, 'resolve_quick_ask_llm', lambda *a, **kw: (_FakeFastLLM(fast_reply), True))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp_no_look = await client.post(
            '/agents/asst-show-only/quick-ask',
            json={'message': '/show Webhook', 'target_window': {'window_id': 701, 'app': 'chrome.exe', 'title': 'Settings'}},
        )
        assert resp_no_look.status_code == 200
        assert not any(ev == 'computer_started' for ev, _ in _parse_sse(resp_no_look.text))

        # 2. Agent with look_at_window='handoff' or blocked/denied window refuses BEFORE look_at_window.
        look_called = False

        def fake_look(**kw):
            nonlocal look_called
            look_called = True
            return ToolOutcome.success('Should not be called')

        monkeypatch.setattr(computer_tools, 'look_at_window', fake_look)
        driver = _StaticDriver({
            701: WindowInfo(id=701, title='Chrome', app='chrome.exe', pid=1),
            702: WindowInfo(id=702, title='1Password', app='1password.exe', pid=2, blocked='it is a password manager'),
            703: WindowInfo(id=703, title='Outlook', app='outlook.exe', pid=3),
        })
        monkeypatch.setattr(computer_pkg, 'get_driver', lambda: driver)
        await computer_apps.set_level('u1', 'outlook.exe', 'deny')

        ho_show = _make_agent(
            agent_id='asst-show-ho',
            name='Assistant',
            owner_id='u1',
            tools=[_make_tool('Show On Screen'), _make_tool('Look At Window')],
            tool_permissions={'Look At Window': 'handoff'},
        )
        await ho_show.save()
        resp_ho = await client.post(
            '/agents/asst-show-ho/quick-ask',
            json={'message': '/show Button', 'target_window': {'window_id': 701, 'app': 'chrome.exe', 'title': 'Chrome'}},
        )
        started_ho = next(p for ev, p in _parse_sse(resp_ho.text) if ev == 'computer_started')
        run_ho = chat_runs.get_run('u1', started_ho['session_id'])
        assert run_ho is not None
        await _wait_run_done(run_ho)
        assert run_ho.status == 'error'
        assert look_called is False

        ok_show = _make_agent(
            agent_id='asst-show-checks',
            name='Assistant',
            owner_id='u1',
            tools=[_make_tool('Show On Screen'), _make_tool('Look At Window')],
        )
        await ok_show.save()

        # 2b. win.blocked window refused before look_at_window.
        resp_blk = await client.post(
            '/agents/asst-show-checks/quick-ask',
            json={'message': '/show Vault', 'target_window': {'window_id': 702, 'app': 'chrome.exe', 'title': 'Fake'}},
        )
        started_blk = next(p for ev, p in _parse_sse(resp_blk.text) if ev == 'computer_started')
        run_blk = chat_runs.get_run('u1', started_blk['session_id'])
        assert run_blk is not None
        await _wait_run_done(run_blk)
        assert run_blk.status == 'error'
        assert look_called is False

        # 2c. Per-app 'deny' refused before look_at_window.
        resp_deny = await client.post(
            '/agents/asst-show-checks/quick-ask',
            json={'message': '/show Inbox', 'target_window': {'window_id': 703, 'app': 'chrome.exe', 'title': 'Fake'}},
        )
        started_deny = next(p for ev, p in _parse_sse(resp_deny.text) if ev == 'computer_started')
        run_deny = chat_runs.get_run('u1', started_deny['session_id'])
        assert run_deny is not None
        await _wait_run_done(run_deny)
        assert run_deny.status == 'error'
        assert look_called is False

    # 3. _run_direct_show rejects {{ secret:... }} before calling look_at_window or locator_llm.
    locator_called = False

    async def fail_locator(*a, **kw):
        nonlocal locator_called
        locator_called = True
        return LLMResponse(chunks=['{}'])

    out_secret = await qa._run_direct_show(
        ok_show,
        701,
        'Highlight {{ secret:BANK.password }} field',
        fast_llm=_FakeFastLLM(fail_locator),
    )
    assert out_secret.status != 'success'
    assert out_secret.error is not None and out_secret.error.code == 'sign_in'
    assert look_called is False
    assert locator_called is False


@pytest.mark.asyncio
async def test_h3_h4_fast_triage_and_full_turn_bind_memory_guard_and_web_turn_ctx(
    quick_ask_app, monkeypatch
):
    from cognitrix.memory import guard as memory_guard
    from cognitrix.safety.approval_gate import web_turn_ctx

    app, _state = quick_ask_app
    search_tool = _make_tool('Search')
    search_tool.category = 'web'
    agent = _make_agent(
        agent_id='asst-ctx',
        name='Assistant',
        owner_id='u1',
        tools=[search_tool],
    )
    await agent.save()

    observed_fast: dict[str, Any] = {}
    round_n = 0

    async def fast_call(prompt, stream=True, tools=None):
        nonlocal round_n
        round_n += 1

        async def gen():
            if round_n == 1:
                yield LLMResponse(
                    tool_calls=[{'tool_call_id': 'tc-s1', 'name': 'Search', 'arguments': {'arg': 'news'}}],
                )
            else:
                observed_fast['reads_after_tool'] = memory_guard.untrusted_reads()
                yield LLMResponse(current_chunk='Here is the news.', llm_response='Here is the news.')
        return gen()

    monkeypatch.setattr(qa, 'resolve_quick_ask_llm', lambda *a, **kw: (_FakeFastLLM(fast_call), True))

    async def spy_call_tools(self, tool_calls, interface='web'):
        memory_guard.note_tool(search_tool)
        observed_fast['web_ctx'] = dict(web_turn_ctx.get(None) or {})
        observed_fast['guard_active'] = memory_guard._turn.get() is not None
        return {
            'type': 'tool_calls_result',
            'result': [{'tool_call_id': 'tc-s1', 'data': 'Search result', 'success': True}],
        }

    monkeypatch.setattr(Agent, 'call_tools', spy_call_tools)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp = await client.post('/agents/asst-ctx/quick-ask', json={'message': 'Latest news?'})
    assert resp.status_code == 200
    assert observed_fast['guard_active'] is True
    assert 'Search' in observed_fast['reads_after_tool']
    assert observed_fast['web_ctx']['user_key'] == 'u1'
    assert observed_fast['web_ctx']['agent_name'] == 'Assistant'
    assert observed_fast['web_ctx']['bypass'] is False
    assert callable(observed_fast['web_ctx']['emit'])
    assert memory_guard._turn.get() is None
    assert web_turn_ctx.get(None) is None

    # Full session turn (deep mode) also binds and resets web_turn_ctx.
    monkeypatch.setattr(qa, 'resolve_quick_ask_llm', lambda ag, **kw: (ag.llm, False))
    observed_full: dict[str, Any] = {}

    async def fake_session_call(self, message, ag, *, output=None, **kwargs):
        observed_full['web_ctx'] = dict(web_turn_ctx.get(None) or {})
        if output:
            await output({'type': 'generate', 'content': 'Deep reply'})

    monkeypatch.setattr(Session, '__call__', fake_session_call)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp2 = await client.post('/agents/asst-ctx/quick-ask', json={'message': 'Go deep', 'mode': 'deep'})
    assert resp2.status_code == 200
    assert observed_full['web_ctx']['user_key'] == 'u1'
    assert observed_full['web_ctx']['bypass'] is False
    assert callable(observed_full['web_ctx']['emit'])
    assert web_turn_ctx.get(None) is None


@pytest.mark.asyncio
async def test_h6_direct_skydive_scrubs_saved_secrets_and_placeholder_variants(
    quick_ask_app, fast_settle, monkeypatch
):
    from cognitrix import credentials

    app, _state = quick_ask_app
    agent = _make_agent(
        agent_id='asst-scrub',
        name='Assistant',
        owner_id='u1',
        tools=[_make_tool('Do In Window')],
        tool_permissions={'Do In Window': 'allow'},
    )
    await agent.save()

    async def fake_redaction_map(owner: str):
        return {'SuperSecretValue99': 'BANK.password'}

    monkeypatch.setattr(credentials, 'redaction_map_for', fake_redaction_map)

    status_labels: list[str] = []
    monkeypatch.setattr(overlay, 'emit_status', lambda **kw: status_labels.append(str(kw.get('label', ''))), raising=False)
    monkeypatch.setattr(overlay, 'clear_status', lambda **kw: None, raising=False)
    monkeypatch.setattr(qa, '_run_do_in_window', lambda *a, **kw: ToolOutcome.success('Done with SuperSecretValue99'))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp = await client.post(
            '/agents/asst-scrub/quick-ask',
            json={
                'message': '/do Enter SuperSecretValue99 and {{ secret:BANK.password }} and {{ SECRET:API.key }}',
                'target_window': {'window_id': 808, 'app': 'chrome.exe', 'title': 'Login'},
            },
        )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    started = next(p for ev, p in events if ev == 'computer_started')
    assert 'SuperSecretValue99' not in started['goal']
    assert 'BANK.password' not in started['goal']
    assert 'API.key' not in started['goal']

    run = chat_runs.get_run('u1', started['session_id'])
    assert run is not None
    await _wait_run_done(run)
    assert 'SuperSecretValue99' not in run.prompt
    assert 'BANK.password' not in run.prompt
    assert all('SuperSecretValue99' not in lbl and 'BANK.password' not in lbl for lbl in status_labels)
    assert all('SuperSecretValue99' not in json.dumps(ev) for ev in run.events)


@pytest.mark.asyncio
async def test_h10_sse_disconnect_full_queue_no_deadlock_and_detached_tracking(
    quick_ask_app, monkeypatch
):
    app, state = quick_ask_app
    agent = _make_agent(agent_id='asst-h10', name='Assistant', owner_id='u1')
    await agent.save()

    # 1. Flood >512 events so the bounded queue fills, then close the SSE generator mid-stream.
    #    Must NOT deadlock on producer finally `queue.put(None)` or on full queue emit.
    queue_full_reached = asyncio.Event()
    cancelled_evt = asyncio.Event()

    async def flood_turn(**kwargs):
        emit = kwargs['emit']
        try:
            for i in range(600):
                if i == 513:
                    queue_full_reached.set()
                await emit('chunk', {'content': f'c{i}'})
        except asyncio.CancelledError:
            cancelled_evt.set()
            raise

    monkeypatch.setattr(quick_ask_routes, 'run_quick_ask_turn', flood_turn)

    req_scope = {'type': 'http', 'method': 'POST', 'path': '/agents/asst-h10/quick-ask', 'headers': []}
    from starlette.requests import Request as StarletteRequest

    fake_req = StarletteRequest(req_scope)
    sse_resp = await quick_ask_routes.quick_ask(
        agent_id='asst-h10',
        request=fake_req,
        body=quick_ask_routes.QuickAskRequest(message='flood'),
        ctx=state['ctx'],
    )
    gen = sse_resp.body_iterator
    # Pull the first chunk so the async generator enters its try/finally block,
    # then stop consuming while the producer fills all 512 queue slots and blocks.
    first_chunk = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
    assert 'c0' in json.dumps(first_chunk)
    await asyncio.wait_for(queue_full_reached.wait(), timeout=2.0)
    # Give producer one tick to block on the 514th item while queue is at maxsize=512.
    await asyncio.sleep(0.02)
    # Closing the SSE stream MUST unwind cleanly without deadlocking!
    await asyncio.wait_for(gen.aclose(), timeout=2.0)
    await asyncio.wait_for(cancelled_evt.wait(), timeout=2.0)

    # 2. Detached task is tracked in _DETACHED_TASKS, never blocks on emit after disconnect,
    #    and is discarded from _DETACHED_TASKS upon completion.
    release_detached = asyncio.Event()
    detached_started = asyncio.Event()

    async def detached_turn(**kwargs):
        kwargs['mark_detached']()
        await kwargs['emit']('handoff', {'session_id': kwargs['session'].id, 'run_id': 'r-det'})
        detached_started.set()
        await release_detached.wait()
        # Emitting after SSE close must be a non-blocking no-op even for >600 events.
        for i in range(600):
            await kwargs['emit']('chunk', {'content': f'post-{i}'})

    monkeypatch.setattr(quick_ask_routes, 'run_quick_ask_turn', detached_turn)

    sse_resp2 = await quick_ask_routes.quick_ask(
        agent_id='asst-h10',
        request=fake_req,
        body=quick_ask_routes.QuickAskRequest(message='detach'),
        ctx=state['ctx'],
    )
    gen2 = sse_resp2.body_iterator
    first_item = await asyncio.wait_for(gen2.__anext__(), timeout=2.0)
    assert 'r-det' in json.dumps(first_item)
    await asyncio.wait_for(detached_started.wait(), timeout=2.0)
    await asyncio.wait_for(gen2.aclose(), timeout=2.0)
    assert len(quick_ask_routes._DETACHED_TASKS) >= 1

    release_detached.set()
    for _ in range(100):
        if not quick_ask_routes._DETACHED_TASKS:
            break
        await asyncio.sleep(0.01)
    assert len(quick_ask_routes._DETACHED_TASKS) == 0


@pytest.mark.asyncio
async def test_h11_mutual_exclusion_and_no_dangling_tool_calls_on_cancel(
    quick_ask_app, monkeypatch
):
    app, _state = quick_ask_app
    agent = _make_agent(
        agent_id='asst-h11',
        name='Assistant',
        owner_id='u1',
        tools=[_make_tool('Memory')],
    )
    await agent.save()

    # Create a session owned by u1 via an initial quick-ask or direct helper.
    from cognitrix.session_ownership import claim_new

    sess = Session(id='sess-h11', agent_id='asst-h11', user_id='u1', chat=[{'role': 'User', 'type': 'text', 'content': 'init'}])
    await sess.save()
    await claim_new('sess-h11', 'u1', 'asst-h11')

    # 1. Active non-steerable chat_runs run blocks BOTH fast and deep Quick Ask paths with run_busy.
    busy_run = chat_runs.start_run('u1', 'asst-h11', 'sess-h11', prompt='existing')
    assert busy_run.running is True

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        for mode in ('auto', 'deep'):
            resp = await client.post(
                '/agents/asst-h11/quick-ask',
                json={'message': 'Should be busy', 'session_id': 'sess-h11', 'mode': mode},
            )
            assert resp.status_code == 200
            err = next(p for ev, p in _parse_sse(resp.text) if ev == 'error')
            assert err.get('code') == 'run_busy'

    busy_run.finish({'type': 'turn_complete', 'content': '', 'session_id': 'sess-h11'})
    reloaded = await Session.get('sess-h11')
    assert reloaded is not None and len(reloaded.chat) == 1

    # 2. Mid-tool cancellation must NOT persist a dangling assistant tool_calls entry.
    tool_entered = asyncio.Event()

    async def fast_tool_call(prompt, stream=True, tools=None):
        async def gen():
            yield LLMResponse(
                tool_calls=[{'tool_call_id': 'tc-hang', 'name': 'Memory', 'arguments': {'arg': 'x'}}],
            )
        return gen()

    async def hanging_call_tools(self, tool_calls, interface='web'):
        tool_entered.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(qa, 'resolve_quick_ask_llm', lambda *a, **kw: (_FakeFastLLM(fast_tool_call), True))
    monkeypatch.setattr(Agent, 'call_tools', hanging_call_tools)

    emitted: list[tuple[str, dict[str, Any]]] = []

    async def _emit(ev: str, payload: dict[str, Any]):
        emitted.append((ev, payload))

    task = asyncio.create_task(
        qa.run_quick_ask_turn(
            session=reloaded,
            agent=agent,
            message='Save something',
            user_key='u1',
            owner_key='u1',
            tool_context=None,
            emit=_emit,
            mark_detached=lambda: None,
        )
    )
    await asyncio.wait_for(tool_entered.wait(), timeout=2.0)

    # Concurrent Quick Ask on same session while non-detached turn is active -> run_busy!
    emitted2: list[tuple[str, dict[str, Any]]] = []
    await qa.run_quick_ask_turn(
        session=reloaded,
        agent=agent,
        message='Concurrent turn',
        user_key='u1',
        owner_key='u1',
        tool_context=None,
        emit=lambda ev, p: asyncio.sleep(0, result=emitted2.append((ev, p))),
        mark_detached=lambda: None,
    )
    assert any(ev == 'error' and p.get('code') == 'run_busy' for ev, p in emitted2)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await reloaded.save()
    final_sess = await Session.get('sess-h11')
    assert final_sess is not None
    assert not any(m.get('type') == 'tool_calls' for m in final_sess.chat)


@pytest.mark.asyncio
async def test_h12_list_agents_no_n_plus_one_queries(quick_ask_app, monkeypatch):
    app, _state = quick_ask_app

    main_a = _make_agent(agent_id='m-1', name='Assistant', owner_id='u1')
    main_a.automation = {'standing': {'primary': True}}
    await main_a.save()
    for idx in range(5):
        a = _make_agent(agent_id=f'spec-{idx}', name=f'Specialist {idx}', owner_id='u1')
        await a.save()

    all_calls = 0
    orig_all = Agent.all

    async def counted_all(*args, **kwargs):
        nonlocal all_calls
        all_calls += 1
        return await orig_all(*args, **kwargs)

    monkeypatch.setattr(Agent, 'all', counted_all)

    ctx = _make_ctx('u1', 'admin')
    light_views = await agent_routes.list_agents(ctx, light=True)
    assert all_calls == 0, f'Expected 0 Agent.all() queries for light=True, got {all_calls}'
    by_id_light = {v['id']: v['is_main_assistant'] for v in light_views}
    assert by_id_light['m-1'] is True
    assert all(by_id_light[f'spec-{i}'] is False for i in range(5))

    full_views = await agent_routes.list_agents(ctx, light=False)
    assert all_calls == 1, f'Expected 1 Agent.all() query for light=False, got {all_calls}'
    by_id_full = {v['id']: v['is_main_assistant'] for v in full_views}
    assert by_id_full['m-1'] is True
    assert all(by_id_full[f'spec-{i}'] is False for i in range(5))


@pytest.mark.asyncio
async def test_m1_fast_triage_stream_timeout_and_direct_show_locator_timeout(
    quick_ask_app, monkeypatch
):
    from cognitrix.tools import computer as computer_tools

    app, _state = quick_ask_app
    agent = _make_agent(agent_id='asst-m1', name='Assistant', owner_id='u1')
    await agent.save()

    # 1. Stream consumption hangs inside async for -> bounded by timeout.
    async def slow_stream(prompt, stream=True, tools=None):
        async def gen():
            yield LLMResponse(current_chunk='Start...', llm_response='Start...')
            await asyncio.sleep(5.0)
            yield LLMResponse(current_chunk='Never', llm_response='Start...Never')
        return gen()

    monkeypatch.setattr(qa, 'resolve_quick_ask_llm', lambda *a, **kw: (_FakeFastLLM(slow_stream), True))
    sess = Session(id='sess-m1', agent_id='asst-m1', user_id='u1')
    emitted: list[tuple[str, dict[str, Any]]] = []

    with pytest.raises(TimeoutError):
        await qa.run_quick_ask_turn(
            session=sess,
            agent=agent,
            message='Stream slowly',
            user_key='u1',
            owner_key='u1',
            tool_context=None,
            emit=lambda ev, p: asyncio.sleep(0, result=emitted.append((ev, p))),
            mark_detached=lambda: None,
            timeout=0.05,
        )

    # 2. _run_direct_show locator LLM hangs -> times out and falls back to control matching.
    monkeypatch.setattr(
        computer_tools,
        'look_at_window',
        lambda **kw: ToolOutcome.success("Window 42 'App', snapshot s1.\n[0] Button 'Export' at (200,100)\n"),
    )
    shown: list[dict[str, Any]] = []

    async def fake_show(*, parent, **kw):
        shown.append(kw)
        return ToolOutcome.success('Showing highlight.')

    monkeypatch.setattr(qa, '_run_show_on_screen', fake_show)

    async def hanging_locator(prompt, stream=False, tools=None):
        await asyncio.sleep(5.0)
        return LLMResponse(chunks=['{}'])

    out = await qa._run_direct_show(
        agent,
        42,
        'Export',
        fast_llm=_FakeFastLLM(hanging_locator),
        timeout=0.05,
    )
    assert out.status == 'success'
    assert shown and shown[-1]['x'] == 140.0 and shown[-1]['y'] == 78.0


@pytest.mark.asyncio
async def test_m2_multi_round_escalate_saves_round0_and_does_not_duplicate_user_or_persist_brief(
    quick_ask_app, monkeypatch
):
    from cognitrix.sessions.resume import ContinueTurn

    app, _state = quick_ask_app
    agent = _make_agent(
        agent_id='asst-m2',
        name='Assistant',
        owner_id='u1',
        tools=[_make_tool('Memory')],
    )
    await agent.save()

    for esc_mode in ('inline', 'background'):
        round_n = 0

        async def fast_two_rounds(prompt, stream=True, tools=None, *, _esc_mode=esc_mode):
            nonlocal round_n
            round_n += 1

            async def gen():
                if round_n == 1:
                    yield LLMResponse(
                        tool_calls=[{'tool_call_id': 'tc-r0', 'name': 'Memory', 'arguments': {'arg': 'lookup'}}],
                    )
                else:
                    yield LLMResponse(
                        tool_calls=[{
                            'tool_call_id': 'tc-esc',
                            'name': 'escalate_to_agent',
                            'arguments': {
                                'mode': _esc_mode,
                                'reason': 'Needs deeper analysis',
                                'brief': 'INTERNAL_BRIEF_NEVER_USER',
                            },
                        }],
                    )
            return gen()

        async def fake_call_tools(self, tool_calls, interface='web'):
            return {
                'type': 'tool_calls_result',
                'result': [{'tool_call_id': 'tc-r0', 'data': 'Round 0 result', 'success': True}],
            }

        monkeypatch.setattr(qa, 'resolve_quick_ask_llm', lambda *a, **kw: (_FakeFastLLM(fast_two_rounds), True))
        monkeypatch.setattr(Agent, 'call_tools', fake_call_tools)

        captured_full: list[tuple[Any, str, int]] = []

        async def fake_session_call(self, message, ag, *, output=None, _captured=captured_full, **kwargs):
            persisted = await Session.get(self.id)
            _captured.append((message, ag.system_prompt, len(persisted.chat) if persisted else 0))
            self.update_history({'role': 'assistant', 'name': ag.name, 'type': 'text', 'content': 'Full done.'})
            await self.save()
            if output:
                await output({'type': 'generate', 'content': 'Full done.'})

        monkeypatch.setattr(Session, '__call__', fake_session_call)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
            resp = await client.post(
                '/agents/asst-m2/quick-ask',
                json={'message': 'Original user prompt'},
            )
        assert resp.status_code == 200
        events = _parse_sse(resp.text)
        sid = next(p['session_id'] for ev, p in events if ev == 'meta')
        if esc_mode == 'background':
            run = chat_runs.get_run('u1', sid)
            assert run is not None
            await _wait_run_done(run)

        assert len(captured_full) == 1
        passed_msg, passed_sys_prompt, persisted_len_at_start = captured_full[0]
        assert isinstance(passed_msg, ContinueTurn)
        assert 'INTERNAL_BRIEF_NEVER_USER' in passed_sys_prompt
        # Round-0 tool history (user + tool_calls + tool result) was saved BEFORE handoff!
        assert persisted_len_at_start >= 3

        saved = await Session.get(sid)
        assert saved is not None
        user_msgs = [m for m in saved.chat if str(m.get('role', '')).lower() == 'user']
        assert len(user_msgs) == 1
        assert user_msgs[0]['content'] == 'Original user prompt'
        assert 'INTERNAL_BRIEF_NEVER_USER' not in json.dumps(saved.chat)


def test_m3_quick_targets_excludes_blocked_clears_missing_fg_and_guards_multi_user(
    quick_ask_app, monkeypatch
):
    import cognitrix.computer as computer_pkg

    app, state = quick_ask_app
    driver = _StaticDriver(
        {
            10: WindowInfo(id=10, title='Cognitrix', app='cognitrix-desktop.exe', pid=1, own=True),
            11: WindowInfo(id=11, title='1Password', app='1password.exe', pid=2, blocked='it is a password manager'),
            12: WindowInfo(id=12, title='Docs', app='chrome.exe', pid=3),
        },
        fg=11,  # Blocked window is foreground -> must be cleared to None!
    )
    monkeypatch.setattr(computer_pkg, 'get_driver', lambda: driver)
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)

    client = TestClient(app)

    # 1. Admin receives only non-own, non-blocked windows and fg=None since fg(11) was excluded.
    state['ctx'] = _make_ctx('u1', role='admin')
    res = client.get('/computer/quick-targets')
    assert res.status_code == 200
    body = res.json()
    assert body['windows'] == [{'window_id': 12, 'app': 'chrome.exe', 'title': 'Docs'}]
    assert body['foreground_window_id'] is None

    # 2. Foreground id not present in returned windows -> cleared to None.
    driver.backend._fg = 9999
    res_missing = client.get('/computer/quick-targets')
    assert res_missing.status_code == 200
    assert res_missing.json()['foreground_window_id'] is None

    # 3. Non-admin member on multi-user server -> 403.
    state['ctx'] = _make_ctx('u2', role='member')
    res_member = client.get('/computer/quick-targets')
    assert res_member.status_code == 403

    # 4. Local desktop mode (COGNITRIX_DESKTOP=1) -> allowed even without admin role.
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    res_desktop = client.get('/computer/quick-targets')
    assert res_desktop.status_code == 200
    assert len(res_desktop.json()['windows']) == 1


@pytest.mark.asyncio
async def test_m4_natural_show_coords_normalized_validation_and_safe_direct_show_coercion(
    quick_ask_app, fast_settle, monkeypatch
):
    from cognitrix.tools import computer as computer_tools
    from cognitrix.tools import misc as misc_tools

    app, _state = quick_ask_app
    agent = _make_agent(
        agent_id='asst-m4',
        name='Assistant',
        owner_id='u1',
        tools=[_make_tool('Show On Screen')],
    )
    await agent.save()
    target = qa.QuickAskTargetWindow(window_id=612, app='Chrome', title='Page')

    # 1. arguments_error skips Natural Skydive.
    assert qa._extract_natural_skydive_call(
        [{'name': 'show_on_screen', 'arguments': {'kind': 'circle', 'x': 10, 'y': 20}, 'arguments_error': 'bad json'}],
        agent=agent,
        target_window=target,
        fallback_goal='Show',
    ) is None

    # 2. Invalid/unknown kwargs rejected by validate_parameters; 'parent' stripped cleanly.
    assert qa._extract_natural_skydive_call(
        [{'name': 'show_on_screen', 'arguments': {'kind': 'circle', 'x': 10, 'y': 20, 'bogus_kw': 1}}],
        agent=agent,
        target_window=target,
        fallback_goal='Show',
    ) is None

    valid_with_parent = qa._extract_natural_skydive_call(
        [{'name': 'show_on_screen', 'arguments': {'kind': 'circle', 'x': 500, 'y': 300, 'window_id': 612, 'parent': 'evil'}}],
        agent=agent,
        target_window=target,
        fallback_goal='Show',
    )
    assert valid_with_parent is not None
    assert 'parent' not in valid_with_parent['show_args']

    # 3. Gemini fast_llm propagates coords_normalized=True into _direct_skydive_worker!
    async def gemini_fast_call(prompt, stream=True, tools=None):
        async def gen():
            yield LLMResponse(
                tool_calls=[{
                    'tool_call_id': 'tc-gem-show',
                    'name': 'Show_On_Screen',
                    'arguments': {'kind': 'circle', 'x': 500, 'y': 500, 'label': 'Center', 'window_id': 612},
                }],
            )
        return gen()

    gemini_fast = _FakeFastLLM(gemini_fast_call, provider='google', model='gemini-3.5-flash-lite')
    monkeypatch.setattr(qa, 'resolve_quick_ask_llm', lambda *a, **kw: (gemini_fast, True))

    observed_norm: list[bool] = []

    async def spy_show(*, parent, **kwargs):
        observed_norm.append(misc_tools.coords_normalized.get())
        return ToolOutcome.success('Shown.')

    monkeypatch.setattr(qa, '_run_show_on_screen', spy_show)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp = await client.post(
            '/agents/asst-m4/quick-ask',
            json={'message': 'Show center', 'target_window': {'window_id': 612, 'app': 'Chrome', 'title': 'Page'}},
        )
    assert resp.status_code == 200
    started = next(p for ev, p in _parse_sse(resp.text) if ev == 'computer_started')
    run = chat_runs.get_run('u1', started['session_id'])
    assert run is not None
    await _wait_run_done(run)
    assert run.status == 'complete'
    assert observed_norm == [True]

    # 4. _run_direct_show safely coerces bad numeric coords (no ValueError crash).
    monkeypatch.setattr(
        computer_tools,
        'look_at_window',
        lambda **kw: ToolOutcome.success("Window 42 'App', snapshot s1.\n[0] Button 'Save' at (150,90)\n"),
    )
    shown_direct: list[dict[str, Any]] = []
    monkeypatch.setattr(qa, '_run_show_on_screen', lambda *, parent, **kw: asyncio.sleep(0, result=(shown_direct.append(kw) or ToolOutcome.success('OK'))))

    async def bad_coords_locator(prompt, stream=False, tools=None):
        return LLMResponse(chunks=['{"kind":"highlight","x":"not-a-num","y":"NaN","width":"bad","label":"Save"}'])

    out = await qa._run_direct_show(agent, 42, 'Save', fast_llm=_FakeFastLLM(bad_coords_locator))
    assert out.status == 'success'
    assert shown_direct and shown_direct[-1]['x'] == 90.0 and shown_direct[-1]['y'] == 68.0


@pytest.mark.asyncio
async def test_m5_direct_skydive_stopped_vs_failed_terminal_status(
    quick_ask_app, fast_settle, monkeypatch
):
    app, _state = quick_ask_app
    agent = _make_agent(
        agent_id='asst-m5',
        name='Assistant',
        owner_id='u1',
        tools=[_make_tool('Do In Window')],
        tool_permissions={'Do In Window': 'allow'},
    )
    await agent.save()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        # vision_loop_blocked -> terminal 'error' (run.status == 'error')
        monkeypatch.setattr(qa, '_run_do_in_window', lambda *a, **kw: asyncio.sleep(0, result=ToolOutcome.failure('vision_loop_blocked', 'Blocked by safety')))
        resp_b = await client.post(
            '/agents/asst-m5/quick-ask',
            json={'message': '/do Delete all', 'target_window': {'window_id': 91, 'app': 'chrome.exe', 'title': 'App'}},
        )
        sid_b = next(p['session_id'] for ev, p in _parse_sse(resp_b.text) if ev == 'computer_started')
        run_b = chat_runs.get_run('u1', sid_b)
        assert run_b is not None
        await _wait_run_done(run_b)
        assert run_b.status == 'error'
        assert run_b.events[-1]['type'] == 'error'

        # vision_loop_stopped -> terminal 'turn_stopped' (run.status == 'stopped')
        monkeypatch.setattr(qa, '_run_do_in_window', lambda *a, **kw: asyncio.sleep(0, result=ToolOutcome.failure('vision_loop_stopped', 'User clicked Stop')))
        resp_s = await client.post(
            '/agents/asst-m5/quick-ask',
            json={'message': '/do Click', 'target_window': {'window_id': 92, 'app': 'chrome.exe', 'title': 'App'}},
        )
        sid_s = next(p['session_id'] for ev, p in _parse_sse(resp_s.text) if ev == 'computer_started')
        run_s = chat_runs.get_run('u1', sid_s)
        assert run_s is not None
        await _wait_run_done(run_s)
        assert run_s.status == 'stopped'
        assert run_s.events[-1]['type'] == 'turn_stopped'


@pytest.mark.asyncio
async def test_m6_caller_limit_steering_and_request_payload_bounds(
    quick_ask_app, fast_settle, monkeypatch
):
    app, _state = quick_ask_app
    agent = _make_agent(
        agent_id='asst-m6',
        name='Assistant',
        owner_id='u1',
        tools=[_make_tool('Do In Window')],
        tool_permissions={'Do In Window': 'allow'},
    )
    await agent.save()

    # 1. start_background_handoff checks existing.can_steer_report(caller_limit).
    sess = Session(id='sess-m6', agent_id='asst-m6', user_id='u1')
    existing = chat_runs.start_run('u1', 'asst-m6', 'sess-m6', prompt='first')
    existing.steerable = True
    existing.caller_limit = ''  # Unrestricted run owned by person

    with pytest.raises(chat_runs.RunBusy):
        qa.start_background_handoff(
            user_key='u1',
            agent=agent,
            session=sess,
            message='Restricted follow-up',
            tool_context=SimpleNamespace(api_key_id='k-restricted'),
        )
    existing.finish({'type': 'turn_complete', 'content': '', 'session_id': 'sess-m6'})

    # 2. start_direct_skydive sets run.caller_limit.
    monkeypatch.setattr(qa, '_run_do_in_window', lambda *a, **kw: asyncio.sleep(0, result=ToolOutcome.success('OK')))
    sess2 = Session(id='sess-m6-sky', agent_id='asst-m6', user_id='u1', caller_limit='channel:slack')
    run_sky = qa.start_direct_skydive(
        user_key='u1',
        agent=agent,
        session=sess2,
        tool_context=None,
        window_id=77,
        goal='Click OK',
    )
    assert run_sky.caller_limit == 'channel:slack'
    await _wait_run_done(run_sky)

    # 3. Pydantic bounds (window_id <= 0, oversized message/app/title) and MAX_CHAT_PAYLOAD_BYTES.
    client = TestClient(app)
    assert client.post(
        '/agents/asst-m6/quick-ask',
        json={'message': 'hi', 'target_window': {'window_id': 0, 'app': 'Chrome', 'title': 'Tab'}},
    ).status_code == 422
    assert client.post(
        '/agents/asst-m6/quick-ask',
        json={'message': 'hi', 'target_window': {'window_id': -5, 'app': 'Chrome', 'title': 'Tab'}},
    ).status_code == 422
    assert client.post(
        '/agents/asst-m6/quick-ask',
        json={'message': 'x' * (qa.MAX_QUICK_ASK_MESSAGE_CHARS + 1)},
    ).status_code == 422
    assert client.post(
        '/agents/asst-m6/quick-ask',
        json={'message': 'hi', 'target_window': {'window_id': 5, 'app': 'a' * 300, 'title': 'Tab'}},
    ).status_code == 422
    assert client.post(
        '/agents/asst-m6/quick-ask',
        json={'message': 'hi', 'target_window': {'window_id': 5, 'app': 'Chrome', 'title': 't' * 600}},
    ).status_code == 422

    # Body > MAX_CHAT_PAYLOAD_BYTES (256 KiB) -> 413 Payload Too Large.
    oversized = json.dumps({'message': 'a' * (agent_routes.MAX_CHAT_PAYLOAD_BYTES + 1024)})
    assert client.post(
        '/agents/asst-m6/quick-ask',
        content=oversized,
        headers={'content-type': 'application/json'},
    ).status_code == 413


@pytest.mark.asyncio
async def test_m7_side_models_independent_and_none_llm_id_invokes_fast_llm(
    settings_store, quick_ask_app, monkeypatch
):
    # 1. COGNITRIX_SIDE_MODELS=False does NOT disable Quick Ask fast model!
    app_settings.set_many({
        'COGNITRIX_SIDE_MODELS': False,
        'COGNITRIX_QUICK_ASK_FAST_MODEL': True,
    })
    base_llm = _make_llm('openai', 'gpt-5.4', reasoning_effort='high')
    agent = _make_agent(agent_id='asst-m7', name='Assistant', owner_id='u1', llm=base_llm)
    resolved, used_fast = qa.resolve_quick_ask_llm(agent, mode='auto', is_main=True)
    assert used_fast is True
    assert resolved is not base_llm
    assert resolved.model == provider_side.SMALL_MODELS['openai']
    assert resolved.reasoning_effort == 'low'
    assert resolved.text_verbosity == 'low'

    # 2. When agent.llm.id is None, run_quick_ask_turn invokes fast_llm directly (NOT agent.llm).
    agent.llm.id = None
    fast_called = False

    async def fast_handler(prompt, stream=True, tools=None):
        nonlocal fast_called
        fast_called = True

        async def gen():
            yield LLMResponse(current_chunk='Fast reply!', llm_response='Fast reply!')
        return gen()

    async def slow_handler(*a, **kw):
        raise AssertionError('agent.llm must NOT be called when fast_llm is resolved and agent.llm.id is None')

    monkeypatch.setattr(LLM, '__call__', slow_handler)
    monkeypatch.setattr(qa, 'resolve_quick_ask_llm', lambda *a, **kw: (_FakeFastLLM(fast_handler), True))

    sess = Session(id='sess-m7', agent_id='asst-m7', user_id='u1')
    emitted: list[tuple[str, dict[str, Any]]] = []
    outcome = await qa.run_quick_ask_turn(
        session=sess,
        agent=agent,
        message='Quick question',
        user_key='u1',
        owner_key='u1',
        tool_context=None,
        emit=lambda ev, p: asyncio.sleep(0, result=emitted.append((ev, p))),
        mark_detached=lambda: None,
    )
    assert fast_called is True
    assert outcome.path == 'fast'
    assert ''.join(p['content'] for ev, p in emitted if ev == 'chunk') == 'Fast reply!'


@pytest.mark.asyncio
async def test_l2_max_fast_tool_rounds_exhaustion_and_unmocked_tool_denial(
    quick_ask_app, monkeypatch
):
    app, _state = quick_ask_app
    # Agent owns Bash and Memory; Bash is NOT in Quick Ask allowlist.
    agent = _make_agent(
        agent_id='asst-l2',
        name='Assistant',
        owner_id='u1',
        tools=[_make_tool('Memory'), _make_tool('Bash')],
    )
    await agent.save()

    # 1. Unmocked agent_copy.call_tools denies hallucinated Bash call.
    seen_tool_results: list[str] = []
    round_n = 0

    async def hallucinate_bash(prompt, stream=True, tools=None):
        nonlocal round_n
        round_n += 1
        if round_n == 2:
            for msg in prompt:
                if msg.get('role') == 'tool':
                    seen_tool_results.append(str(msg.get('content', '')))

        async def gen():
            if round_n == 1:
                yield LLMResponse(
                    tool_calls=[{'tool_call_id': 'tc-bash', 'name': 'Bash', 'arguments': {'command': 'whoami'}}],
                )
            else:
                yield LLMResponse(current_chunk='Denied.', llm_response='Denied.')
        return gen()

    monkeypatch.setattr(qa, 'resolve_quick_ask_llm', lambda *a, **kw: (_FakeFastLLM(hallucinate_bash), True))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp_bash = await client.post('/agents/asst-l2/quick-ask', json={'message': 'Run whoami'})
    assert resp_bash.status_code == 200
    assert any('not assigned' in r.lower() for r in seen_tool_results)

    # 2. Exhausting MAX_FAST_TOOL_ROUNDS without plain text emits clear fallback error.
    async def infinite_tools(prompt, stream=True, tools=None):
        async def gen():
            yield LLMResponse(
                tool_calls=[{'tool_call_id': 'tc-loop', 'name': 'Bash', 'arguments': {'command': 'echo hi'}}],
            )
        return gen()

    monkeypatch.setattr(qa, 'resolve_quick_ask_llm', lambda *a, **kw: (_FakeFastLLM(infinite_tools), True))
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        resp_loop = await client.post('/agents/asst-l2/quick-ask', json={'message': 'Loop forever'})
    assert resp_loop.status_code == 200
    events_loop = _parse_sse(resp_loop.text)
    err_loop = next(p for ev, p in events_loop if ev == 'error')
    assert err_loop.get('code') == 'max_tool_rounds'
