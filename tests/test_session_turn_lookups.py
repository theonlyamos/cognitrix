"""Concurrent pre-call lookups in Session._run_turn (sessions/base.py).

Verifies that independent turn-setup and pre-call context lookups run at the
same time via asyncio.gather(..., return_exceptions=True), propagate ContextVar
updates back onto the turn task, isolate individual lookup failures, and keep
exact tool ordering/dedup and incognito/guest/public-link/task behavior.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

import cognitrix.agents  # noqa: F401  (attaches AgentManager methods)
import cognitrix.tools  # noqa: F401  (registers built-in tools)
from cognitrix.models import Agent
from cognitrix.models.tool import Tool
from cognitrix.providers.base import LLM
from cognitrix.sessions.base import Session
from cognitrix.tools.utils import ToolExecutionContext
from cognitrix.utils.llm_response import LLMResponse


def _llm(*, supports_tool_use: bool = True) -> LLM:
    return LLM(
        provider='openai',
        base_url='http://localhost:9/v1',
        api_key='sk-test',
        model='gpt-test',
        supports_tool_use=supports_tool_use,
    )


def _agent(*, tools: list[Tool] | None = None, supports_tool_use: bool = True, **kw: Any) -> Agent:
    defaults: dict[str, Any] = dict(
        id='agent-1',
        name='Lead',
        llm=_llm(supports_tool_use=supports_tool_use),
        system_prompt='You are {name}.',
        tools=list(tools or []),
        owner_id='u1',
        permission_level='allow',
    )
    defaults.update(kw)
    return Agent(**defaults)


def _session(**kw: Any) -> Session:
    defaults: dict[str, Any] = dict(
        id='sess-1',
        agent_id='agent-1',
        user_id='u1',
    )
    defaults.update(kw)
    return Session(**defaults)


async def _noop_output(*_args: Any, **_kwargs: Any) -> None:
    return None


def _barrier(count: int):
    """Async rendezvous that only completes once ``count`` coroutines enter it."""
    started = 0
    ready = asyncio.Event()

    async def arrive() -> None:
        nonlocal started
        started += 1
        if started >= count:
            ready.set()
        await asyncio.wait_for(ready.wait(), timeout=2.0)

    return arrive


def _stub_turn_environment(monkeypatch, *, llm_capture: dict[str, Any] | None = None):
    """Stub out DB/side-effect helpers so _run_turn can be exercised in isolation."""
    from cognitrix.file_changes import turns as file_snapshots
    from cognitrix.providers import harness as _harness
    from cognitrix.tools import code_mode as _code_mode

    async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
        if llm_capture is not None:
            from cognitrix.board.service import board_note_ctx
            from cognitrix.providers.base import stable_system_prefix
            from cognitrix.skills.personal import personal_skills_ctx
            from cognitrix.tools.swarm import swarm_rules

            llm_capture['prompt'] = prompt
            llm_capture['tools'] = tools
            llm_capture['swarm_rules'] = swarm_rules.get()
            llm_capture['board_note'] = board_note_ctx.get()
            llm_capture['personal_skills'] = personal_skills_ctx.get()
            llm_capture['stable_prefix'] = stable_system_prefix.get()
        resp = LLMResponse()
        resp.add_chunk('ok')
        return resp

    async def noop_async(*_a, **_k):
        return None

    async def fake_build_prompt(self, agent, session):
        from cognitrix.providers.base import stable_system_prefix

        stable_system_prefix.set('STABLE_AGENT_PREFIX')
        return [
            {'role': 'system', 'type': 'text', 'content': 'BASE_SYSTEM'},
            {'role': 'user', 'type': 'text', 'content': 'hello'},
        ]

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))
    monkeypatch.setattr('cognitrix.memory.hybrid_context.HybridContextManager.build_prompt', fake_build_prompt)
    monkeypatch.setattr(Session, 'set_ran_on', noop_async)
    monkeypatch.setattr(Session, '_checkpoint', noop_async)
    monkeypatch.setattr(Session, '_save_default_folders', noop_async)
    monkeypatch.setattr(Session, 'save', noop_async)
    monkeypatch.setattr(Session, '_turn_sandbox', lambda self, a, i, ctx=None: False)
    monkeypatch.setattr(file_snapshots, 'start', noop_async)
    monkeypatch.setattr(_harness, '_wait_exited', noop_async)
    monkeypatch.setattr(_code_mode, 'turn_tools', lambda _a: [])
    monkeypatch.setattr('cognitrix.computer.sandbox.client.sandbox_mode', lambda: '')


def _patch_default_lookups(monkeypatch):
    """Default no-DB stubs for all turn-setup and context lookups."""
    import importlib

    from cognitrix.agents import right_now
    from cognitrix.artifact_pages import guidance as art_guidance
    from cognitrix.board import service as board_service
    from cognitrix.browser import act as browser_act
    from cognitrix.memory import saved as memory_saved
    from cognitrix.payments import service as payments_service
    from cognitrix.skills import personal as personal_skills
    from cognitrix.swarms import service as swarms_service
    from cognitrix.tools import agent_mail

    swarm_tools = importlib.import_module('cognitrix.tools.swarm')

    async def _swarm_rules(_u):
        return None

    async def _mem_settings(_u):
        return SimpleNamespace(enabled=False, history_enabled=False)

    async def _pay(_u, _a):
        return False

    async def _mail(_u, _a):
        return False

    async def _swarm_settings(_u):
        return SimpleNamespace(enabled=False)

    async def _board_settings(_u):
        return SimpleNamespace(enabled=False)

    async def _board_digest(*_a, **_k):
        return ''

    async def _latest_swarm(_u, _s):
        return None

    async def _personal(_u):
        return ()

    async def _usable_browsers(_u):
        return []

    async def _artifacts(*_a, **_k):
        return ''

    async def _right_now(*_a, **_k):
        return ''

    monkeypatch.setattr(swarm_tools, 'load_swarm_rules', _swarm_rules)
    monkeypatch.setattr(memory_saved, 'get_settings', _mem_settings)
    monkeypatch.setattr(payments_service, 'agent_may_ask', _pay)
    monkeypatch.setattr(agent_mail, 'agent_has_address', _mail)
    monkeypatch.setattr(swarms_service, 'get_settings', _swarm_settings)
    monkeypatch.setattr(swarms_service, 'latest_for_chat', _latest_swarm)
    monkeypatch.setattr(board_service, 'get_settings', _board_settings)
    monkeypatch.setattr(board_service, 'digest', _board_digest)
    monkeypatch.setattr(personal_skills, 'summaries', _personal)
    monkeypatch.setattr(browser_act, 'usable_browsers', _usable_browsers)
    monkeypatch.setattr(art_guidance, 'context_block', _artifacts)
    monkeypatch.setattr(right_now, 'note', _right_now)


@pytest.mark.asyncio
async def test_setup_lookups_run_concurrently_and_apply_context_and_tools(monkeypatch):
    import importlib

    from cognitrix.board import service as board_service
    from cognitrix.browser import act as browser_act
    from cognitrix.memory import saved as memory_saved
    from cognitrix.payments import service as payments_service
    from cognitrix.skills import personal as personal_skills
    from cognitrix.swarms import service as swarms_service
    from cognitrix.tools import agent_mail
    from cognitrix.tools.base import ToolManager

    swarm_tools = importlib.import_module('cognitrix.tools.swarm')

    capture: dict[str, Any] = {}
    _stub_turn_environment(monkeypatch, llm_capture=capture)
    _patch_default_lookups(monkeypatch)

    # All 7 independent setup lookups must reach the barrier concurrently
    # (swarm_rules and swarm_category share one swarms.service.get_settings call).
    arrive = _barrier(7)
    swarm_settings_calls = 0

    async def fake_mem_settings(user_key: str):
        await arrive()
        return SimpleNamespace(enabled=True, history_enabled=True)

    async def fake_agent_may_ask(user_key: str, agent_id: str):
        await arrive()
        return True

    async def fake_agent_has_address(user_key: str, agent_id: str):
        await arrive()
        return True

    async def fake_swarm_settings(user_key: str):
        nonlocal swarm_settings_calls
        swarm_settings_calls += 1
        await arrive()
        return SimpleNamespace(enabled=True, blocked_providers=['groq'], admin_providers=[])

    async def fake_board_settings(user_key: str):
        await arrive()
        return SimpleNamespace(enabled=True)

    async def fake_board_digest(*_a, **_k):
        return 'BOARD_DIGEST'

    async def fake_personal_summaries(user_key: str):
        await arrive()
        return ({'name': 'weekly-report', 'description': 'Write weekly report'},)

    async def fake_usable_browsers(user_key: str):
        await arrive()
        return []

    monkeypatch.setattr(memory_saved, 'get_settings', fake_mem_settings)
    monkeypatch.setattr(payments_service, 'agent_may_ask', fake_agent_may_ask)
    monkeypatch.setattr(agent_mail, 'agent_has_address', fake_agent_has_address)
    monkeypatch.setattr(swarms_service, 'get_settings', fake_swarm_settings)
    monkeypatch.setattr(board_service, 'get_settings', fake_board_settings)
    monkeypatch.setattr(board_service, 'digest', fake_board_digest)
    monkeypatch.setattr(personal_skills, 'summaries', fake_personal_summaries)
    monkeypatch.setattr(browser_act, 'usable_browsers', fake_usable_browsers)

    # Give the agent one window tool so usable_browsers is eligible, plus a
    # pre-existing memory tool to verify deduplication.
    win_tool = ToolManager.get_by_name('look_at_window') or Tool(name='Look At Window', description='w', parameters={})
    mem_tool = ToolManager.get_by_name('memory') or Tool(name='Memory', description='m', parameters={})
    agent = _agent(tools=[win_tool, mem_tool])
    session = _session()
    ctx = ToolExecutionContext(user_id='u1', session_id='sess-1', agent_id='agent-1')

    req_tok = swarm_tools.swarm_requested.set(True)
    rules_tok = swarm_tools.swarm_rules.set(None)
    board_tok = board_service.board_note_ctx.set('')
    skills_tok = personal_skills.personal_skills_ctx.set(())
    try:
        await session._run_turn('hello', agent, interface='web', stream=False, output=_noop_output,
                                save_history=False, tool_context=ctx)
    finally:
        swarm_tools.swarm_requested.reset(req_tok)
        swarm_tools.swarm_rules.reset(rules_tok)
        board_service.board_note_ctx.reset(board_tok)
        personal_skills.personal_skills_ctx.reset(skills_tok)

    # Shared swarm settings fetched only once across swarm_rules and swarm_category.
    assert swarm_settings_calls == 1
    # ContextVars propagated onto the turn task and visible to the LLM call.
    assert capture['swarm_rules'] == {'blocked': ['groq'], 'only': []}
    assert capture['board_note'] == 'BOARD_DIGEST'
    assert capture['personal_skills'] == ({'name': 'weekly-report', 'description': 'Write weekly report'},)

    # Tools attached without duplicates and in deterministic order.
    tool_names = [t['function']['name'].lower().replace('_', ' ') for t in (capture['tools'] or [])]
    assert len(tool_names) == len(set(tool_names))
    for expected in ('memory', 'search chats', 'read chat', 'request payment', 'send email', 'spawn workers', 'board'):
        assert expected in tool_names
    assert (
        tool_names.index('memory')
        < tool_names.index('request payment')
        < tool_names.index('send email')
        < tool_names.index('spawn workers')
        < tool_names.index('board')
    )


@pytest.mark.asyncio
async def test_board_turn_sub_digests_run_concurrently_and_keep_order(monkeypatch):
    from cognitrix.board import service as board_service
    from cognitrix.swarms import service as swarms_service

    arrive = _barrier(3)

    async def fake_board_settings(_u):
        return SimpleNamespace(enabled=True)

    async def fake_latest_for_chat(_u, _sid):
        return SimpleNamespace(id='sw-1', status='running')

    async def fake_digest(_u, _aid, _aname, *, board='agents', worker='', chat_id='', thread=''):
        await arrive()
        if board == 'agents':
            return 'AGENTS_NOTE'
        if board.startswith('project:'):
            return 'PROJECT_NOTE'
        return 'SWARM_NOTE'

    monkeypatch.setattr(board_service, 'get_settings', fake_board_settings)
    monkeypatch.setattr(board_service, 'digest', fake_digest)
    monkeypatch.setattr(swarms_service, 'latest_for_chat', fake_latest_for_chat)

    session = _session(project_id='proj-1')
    agent = _agent()
    ctx = ToolExecutionContext(user_id='u1', session_id='sess-1', agent_id='agent-1')

    enabled, note = await session._board_turn_data(agent, 'u1', ctx)
    assert enabled is True
    assert note == 'AGENTS_NOTE\n\nPROJECT_NOTE\n\nSWARM_NOTE'

    # Failure in project channel digest stays isolated from agents and swarm lead digests.
    async def partial_digest(_u, _aid, _aname, *, board='agents', worker='', chat_id='', thread=''):
        if board.startswith('project:'):
            raise RuntimeError('project board down')
        return 'AGENTS_NOTE' if board == 'agents' else 'SWARM_NOTE'

    monkeypatch.setattr(board_service, 'digest', partial_digest)
    enabled, note = await session._board_turn_data(agent, 'u1', ctx)
    assert enabled is True
    assert note == 'AGENTS_NOTE\n\nSWARM_NOTE'


@pytest.mark.asyncio
async def test_context_phase_lookups_run_concurrently_and_preserve_stable_prefix(monkeypatch):
    from cognitrix.agents import right_now
    from cognitrix.artifact_pages import guidance as art_guidance
    from cognitrix.providers.base import stable_system_prefix
    from cognitrix.sessions import base as session_base

    capture: dict[str, Any] = {}
    _stub_turn_environment(monkeypatch, llm_capture=capture)
    _patch_default_lookups(monkeypatch)

    # All 4 independent pre-call prompt/context lookups must run concurrently.
    arrive = _barrier(4)

    async def fake_artifacts(*_a, **_k):
        await arrive()
        return 'ARTIFACT_GUIDANCE_BLOCK'

    async def fake_team_note(_agent):
        await arrive()
        return 'PROJECT_TEAM_NOTE'

    async def fake_right_now(*_a, **_k):
        await arrive()
        return '<right-now>RIGHT_NOW_NOTE</right-now>'

    async def fake_build_prompt(self, agent, session):
        await arrive()
        stable_system_prefix.set('CACHED_STABLE_PREFIX')
        return [
            {'role': 'system', 'type': 'text', 'content': 'SYSTEM_HEAD'},
            {'role': 'user', 'type': 'text', 'content': 'hello'},
        ]

    monkeypatch.setattr(art_guidance, 'context_block', fake_artifacts)
    monkeypatch.setattr(session_base, '_team_note', fake_team_note)
    monkeypatch.setattr(right_now, 'note', fake_right_now)
    monkeypatch.setattr('cognitrix.memory.hybrid_context.HybridContextManager.build_prompt', fake_build_prompt)

    session = _session(project_id='proj-1', project_team=True)
    agent = _agent()
    ctx = ToolExecutionContext(user_id='u1', session_id='sess-1', agent_id='agent-1')

    prefix_tok = stable_system_prefix.set('')
    try:
        await session._run_turn('hello', agent, interface='web', stream=False, output=_noop_output,
                                save_history=False, tool_context=ctx)
    finally:
        stable_system_prefix.reset(prefix_tok)

    assert capture['stable_prefix'] == 'CACHED_STABLE_PREFIX'
    system_msg = capture['prompt'][0]['content']
    assert 'ARTIFACT_GUIDANCE_BLOCK' in system_msg
    assert 'PROJECT_TEAM_NOTE' in system_msg
    assert system_msg.index('ARTIFACT_GUIDANCE_BLOCK') < system_msg.index('PROJECT_TEAM_NOTE')
    assert '<right-now>RIGHT_NOW_NOTE</right-now>' in capture['prompt'][-1]['content']


@pytest.mark.asyncio
async def test_individual_lookup_failures_stay_isolated(monkeypatch):
    import importlib

    from cognitrix.agents import right_now
    from cognitrix.artifact_pages import guidance as art_guidance
    from cognitrix.board import service as board_service
    from cognitrix.memory import saved as memory_saved
    from cognitrix.payments import service as payments_service
    from cognitrix.sessions import base as session_base
    from cognitrix.skills import personal as personal_skills
    from cognitrix.swarms import service as swarms_service
    from cognitrix.tools import agent_mail

    swarm_tools = importlib.import_module('cognitrix.tools.swarm')

    capture: dict[str, Any] = {}
    _stub_turn_environment(monkeypatch, llm_capture=capture)
    _patch_default_lookups(monkeypatch)

    async def boom(*_a, **_k):
        raise RuntimeError('lookup exploded')

    async def ok_mem(_u):
        return SimpleNamespace(enabled=True, history_enabled=False)

    async def ok_mail(_u, _a):
        return True

    async def ok_swarm(_u):
        return SimpleNamespace(enabled=True)

    async def ok_skills(_u):
        return ({'name': 'surviving-skill', 'description': 'Still works'},)

    async def ok_team_note(_agent):
        return 'SURVIVING_TEAM_NOTE'

    def boom_sync(*_a, **_k):
        raise RuntimeError('lookup exploded')

    # Fail several lookups across both phases; the rest must still succeed.
    monkeypatch.setattr(swarms_service, 'provider_rules', boom_sync)
    monkeypatch.setattr(payments_service, 'agent_may_ask', boom)
    monkeypatch.setattr(board_service, 'get_settings', boom)
    monkeypatch.setattr(art_guidance, 'context_block', boom)
    monkeypatch.setattr(right_now, 'note', boom)

    monkeypatch.setattr(memory_saved, 'get_settings', ok_mem)
    monkeypatch.setattr(agent_mail, 'agent_has_address', ok_mail)
    monkeypatch.setattr(swarms_service, 'get_settings', ok_swarm)
    monkeypatch.setattr(personal_skills, 'summaries', ok_skills)
    monkeypatch.setattr(session_base, '_team_note', ok_team_note)

    session = _session(project_id='proj-1', project_team=True)
    agent = _agent()
    ctx = ToolExecutionContext(user_id='u1', session_id='sess-1', agent_id='agent-1')

    req_tok = swarm_tools.swarm_requested.set(True)
    board_tok = board_service.board_note_ctx.set('STALE_BOARD')
    skills_tok = personal_skills.personal_skills_ctx.set(())
    try:
        await session._run_turn('hello', agent, interface='web', stream=False, output=_noop_output,
                                save_history=False, tool_context=ctx)
    finally:
        swarm_tools.swarm_requested.reset(req_tok)
        board_service.board_note_ctx.reset(board_tok)
        personal_skills.personal_skills_ctx.reset(skills_tok)

    assert capture['prompt'] is not None
    assert capture['board_note'] == ''
    assert capture['personal_skills'] == ({'name': 'surviving-skill', 'description': 'Still works'},)
    assert 'SURVIVING_TEAM_NOTE' in capture['prompt'][0]['content']
    tool_names = {t['function']['name'].lower().replace('_', ' ') for t in (capture['tools'] or [])}
    assert 'memory' in tool_names
    assert 'send email' in tool_names
    assert 'spawn workers' in tool_names
    assert 'board' not in tool_names
    assert 'pay' not in tool_names


@pytest.mark.asyncio
async def test_paired_pc_and_project_repo_lookups_run_concurrently(monkeypatch):
    from cognitrix.browser import act as browser_act
    from cognitrix.common import agents_md
    from cognitrix.computer.paired import turn as paired_turn
    from cognitrix.memory import saved as memory_saved
    from cognitrix.projects import context as project_context
    from cognitrix.projects import repos as project_repos

    capture: dict[str, Any] = {}
    _stub_turn_environment(monkeypatch, llm_capture=capture)
    _patch_default_lookups(monkeypatch)

    arrive = _barrier(3)
    browser_called = []

    async def fake_mem(_u):
        await arrive()
        return SimpleNamespace(enabled=True, history_enabled=False)

    async def fake_chat_device(_session, _user):
        return {'id': 'pc-1', 'name': 'Workstation', 'folders': [{'path': '/repo', 'writable': True}],
                'powers': [], 'online': True}

    async def fake_pc_instructions(_device):
        await arrive()
        return ('/repo/AGENTS.md', 'PC rules')

    async def fake_chat_browser(_session, _user):
        browser_called.append(True)
        return None

    async def fake_prime_token(_owner):
        await arrive()
        return 'ghp_test'

    monkeypatch.setattr(memory_saved, 'get_settings', fake_mem)
    monkeypatch.setattr(paired_turn, 'chat_device', fake_chat_device)
    monkeypatch.setattr(agents_md, 'pc_instructions', fake_pc_instructions)
    monkeypatch.setattr(browser_act, 'chat_browser', fake_chat_browser)
    monkeypatch.setattr(project_repos, 'prime_token', fake_prime_token)

    project = SimpleNamespace(id='proj-1', name='App', user_id='u1', repos=[{'repo': 'owner/app'}],
                              instructions='', knowledge=[], folders=[], shared_sandbox=False)
    proj_tok = project_context.set_project(project)
    try:
        session = _session(computer='pc-1', project_id='proj-1')
        agent = _agent()
        ctx = ToolExecutionContext(user_id='u1', session_id='sess-1', agent_id='agent-1')
        await session._run_turn('hello', agent, interface='web', stream=False, output=_noop_output,
                                save_history=False, tool_context=ctx)
    finally:
        project_context.reset(proj_tok)

    assert not browser_called
    assert capture['prompt'] is not None
    assert 'PC rules' in capture['prompt'][0]['content']
    tool_names = {t['function']['name'].lower().replace('_', ' ') for t in (capture['tools'] or [])}
    assert 'open project repo' in tool_names


@pytest.mark.asyncio
async def test_team_ready_lookup_runs_concurrently_with_other_setup_lookups(monkeypatch):
    from cognitrix.memory import saved as memory_saved
    from cognitrix.sessions import base as session_base
    from cognitrix.swarms import service as swarms_service

    capture: dict[str, Any] = {}
    _stub_turn_environment(monkeypatch, llm_capture=capture)
    _patch_default_lookups(monkeypatch)

    arrive = _barrier(2)

    async def fake_mem(_u):
        await arrive()
        return SimpleNamespace(enabled=False, history_enabled=False)

    async def fake_team_ready():
        await arrive()
        return True

    async def fake_swarm_settings(_u):
        return SimpleNamespace(enabled=True)

    monkeypatch.setattr(memory_saved, 'get_settings', fake_mem)
    monkeypatch.setattr(session_base, '_team_ready', fake_team_ready)
    monkeypatch.setattr(swarms_service, 'get_settings', fake_swarm_settings)

    session = _session(project_id='proj-1', project_team=True)
    agent = _agent(can_create_sub_agents=False)
    ctx = ToolExecutionContext(user_id='u1', session_id='sess-1', agent_id='agent-1')
    await session._run_turn('hello', agent, interface='web', stream=False, output=_noop_output,
                            save_history=False, tool_context=ctx)

    tool_names = {t['function']['name'].lower().replace('_', ' ') for t in (capture['tools'] or [])}
    assert 'spawn workers' in tool_names


@pytest.mark.asyncio
async def test_gather_named_propagates_cancelled_error():
    from cognitrix.sessions.base import _gather_named

    async def cancelled():
        raise asyncio.CancelledError()

    async def ok():
        return 'ok'

    with pytest.raises(asyncio.CancelledError):
        await _gather_named({'a': cancelled(), 'b': ok()})


@pytest.mark.asyncio
async def test_incognito_guest_public_link_and_task_semantics_preserved(monkeypatch):
    from cognitrix.board import service as board_service
    from cognitrix.memory import saved as memory_saved
    from cognitrix.payments import service as payments_service
    from cognitrix.safety.permissions import guest_run
    from cognitrix.skills import personal as personal_skills
    from cognitrix.swarms import service as swarms_service
    from cognitrix.tools import agent_mail
    from cognitrix.tools.base import ToolManager

    calls: list[str] = []
    capture: dict[str, Any] = {}
    _stub_turn_environment(monkeypatch, llm_capture=capture)
    _patch_default_lookups(monkeypatch)

    async def rec_mem(_u):
        calls.append('memory')
        return SimpleNamespace(enabled=True, history_enabled=True)

    async def rec_pay(_u, _a):
        calls.append('payments')
        return True

    async def rec_mail(_u, _a):
        calls.append('mail')
        return True

    async def rec_swarm(_u):
        calls.append('swarm')
        return SimpleNamespace(enabled=True)

    async def rec_board(_u):
        calls.append('board')
        return SimpleNamespace(enabled=True)

    async def rec_skills(_u):
        calls.append('skills')
        return ({'name': 'mine', 'description': 'Personal'},)

    monkeypatch.setattr(memory_saved, 'get_settings', rec_mem)
    monkeypatch.setattr(payments_service, 'agent_may_ask', rec_pay)
    monkeypatch.setattr(agent_mail, 'agent_has_address', rec_mail)
    monkeypatch.setattr(swarms_service, 'get_settings', rec_swarm)
    monkeypatch.setattr(board_service, 'get_settings', rec_board)
    monkeypatch.setattr(personal_skills, 'summaries', rec_skills)

    ctx = ToolExecutionContext(user_id='u1', session_id='sess-1', agent_id='agent-1')

    # 1. Incognito: strips memory tools, skips board/swarm/propose_skill, keeps personal skills.
    calls.clear()
    capture.clear()
    mem_tool = ToolManager.get_by_name('memory') or Tool(name='Memory', description='m', parameters={})
    await _session(incognito=True)._run_turn(
        'hi', _agent(tools=[mem_tool]), interface='web', stream=False, output=_noop_output,
        save_history=False, tool_context=ctx,
    )
    assert 'memory' in calls and 'skills' in calls
    assert 'board' not in calls and 'swarm' not in calls
    names = {t['function']['name'].lower().replace('_', ' ') for t in (capture['tools'] or [])}
    assert 'memory' not in names and 'board' not in names and 'propose skill' not in names

    # 2. Guest run: skips board and personal.summaries; clears both ContextVars.
    calls.clear()
    capture.clear()
    guest_tok = guest_run.set(True)
    board_tok = board_service.board_note_ctx.set('OLD')
    skills_tok = personal_skills.personal_skills_ctx.set(({'name': 'old', 'description': 'x'},))
    try:
        await _session()._run_turn(
            'hi', _agent(), interface='web', stream=False, output=_noop_output,
            save_history=False, tool_context=ctx,
        )
    finally:
        guest_run.reset(guest_tok)
        board_service.board_note_ctx.reset(board_tok)
        personal_skills.personal_skills_ctx.reset(skills_tok)
    assert 'board' not in calls and 'skills' not in calls
    assert capture['board_note'] == ''
    assert capture['personal_skills'] == []

    # 3. Public link: skips board and switch_model.
    calls.clear()
    capture.clear()
    await _session(public_link_id='pub-1')._run_turn(
        'hi', _agent(), interface='web', stream=False, output=_noop_output,
        save_history=False, tool_context=ctx,
    )
    assert 'board' not in calls
    names = {t['function']['name'].lower().replace('_', ' ') for t in (capture['tools'] or [])}
    assert 'board' not in names and 'switch model' not in names

    # 4. Task run: skips memory, swarm, load_skill, set_theme, propose_skill; keeps payments, mail, board, skills.
    calls.clear()
    capture.clear()
    await _session(task_id='task-1')._run_turn(
        'hi', _agent(), interface='task', stream=False, output=_noop_output,
        save_history=False, tool_context=ctx,
    )
    assert 'memory' not in calls and 'swarm' not in calls
    assert {'payments', 'mail', 'board', 'skills'} <= set(calls)
    names = {t['function']['name'].lower().replace('_', ' ') for t in (capture['tools'] or [])}
    assert 'load skill' not in names and 'set theme' not in names and 'propose skill' not in names
    assert 'board' in names and 'send email' in names


@pytest.mark.asyncio
async def test_ran_on_sequenced_before_default_folders_and_parallel_with_context_lookups(monkeypatch):
    from cognitrix.agents import right_now
    from cognitrix.artifact_pages import guidance as art_guidance
    from cognitrix.sessions import base as session_base

    capture: dict[str, Any] = {}
    _stub_turn_environment(monkeypatch, llm_capture=capture)
    _patch_default_lookups(monkeypatch)

    events: list[str] = []
    # Metadata coroutine runs concurrently with build_prompt, artifacts, team_note, right_now.
    arrive = _barrier(5)

    async def fake_set_ran_on(self, place):
        events.append('ran_on_start')
        await arrive()
        await asyncio.sleep(0.01)
        events.append('ran_on_end')

    async def fake_save_default_folders(self):
        events.append('folders_start')
        await asyncio.sleep(0.01)
        events.append('folders_end')

    async def fake_artifacts(*_a, **_k):
        await arrive()
        return 'ARTS'

    async def fake_team_note(_agent):
        await arrive()
        return 'TEAM'

    async def fake_right_now(*_a, **_k):
        await arrive()
        return ''

    async def fake_build_prompt(self, agent, session):
        await arrive()
        return [
            {'role': 'system', 'type': 'text', 'content': 'SYS'},
            {'role': 'user', 'type': 'text', 'content': 'hello'},
        ]

    monkeypatch.setattr(Session, 'set_ran_on', fake_set_ran_on)
    monkeypatch.setattr(Session, '_save_default_folders', fake_save_default_folders)
    monkeypatch.setattr(art_guidance, 'context_block', fake_artifacts)
    monkeypatch.setattr(session_base, '_team_note', fake_team_note)
    monkeypatch.setattr(right_now, 'note', fake_right_now)
    monkeypatch.setattr('cognitrix.memory.hybrid_context.HybridContextManager.build_prompt', fake_build_prompt)

    session = _session(project_id='proj-1', project_team=True, folders=None)
    agent = _agent()
    ctx = ToolExecutionContext(user_id='u1', session_id='sess-1', agent_id='agent-1')
    await session._run_turn('hello', agent, interface='web', stream=False, output=_noop_output,
                            save_history=True, tool_context=ctx)

    assert events == ['ran_on_start', 'ran_on_end', 'folders_start', 'folders_end']

    # Failure in set_ran_on must not stop _save_default_folders from running, and vice versa.
    ran_calls: list[str] = []

    async def failing_ran_on(self, place):
        ran_calls.append('ran_on_boom')
        raise RuntimeError('ran_on failed')

    async def failing_folders(self):
        ran_calls.append('folders_boom')
        raise RuntimeError('folders failed')

    monkeypatch.setattr(Session, 'set_ran_on', failing_ran_on)
    monkeypatch.setattr(Session, '_save_default_folders', failing_folders)
    monkeypatch.setattr(art_guidance, 'context_block', lambda *_a, **_k: asyncio.sleep(0, result=''))
    monkeypatch.setattr(session_base, '_team_note', lambda _a: asyncio.sleep(0, result=''))
    monkeypatch.setattr(right_now, 'note', lambda *_a, **_k: asyncio.sleep(0, result=''))
    monkeypatch.setattr(
        'cognitrix.memory.hybrid_context.HybridContextManager.build_prompt',
        lambda self, a, s: asyncio.sleep(0, result=[
            {'role': 'system', 'type': 'text', 'content': 'SYS'},
            {'role': 'user', 'type': 'text', 'content': 'hello'},
        ]),
    )

    session2 = _session(folders=None)
    await session2._run_turn('hello', _agent(), interface='web', stream=False, output=_noop_output,
                             save_history=True, tool_context=ctx)
    assert ran_calls == ['ran_on_boom', 'folders_boom']


@pytest.mark.asyncio
async def test_first_turn_preserves_chat_index_ran_on_when_default_folders_saved(tmp_path, monkeypatch):
    from cognitrix.session_ownership import claim_new
    from cognitrix.sessions.index import ChatIndex
    from tests.test_session_ownership_routes import _initialize_routes_db

    await _initialize_routes_db(tmp_path)
    _patch_default_lookups(monkeypatch)

    async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
        resp = LLMResponse()
        resp.add_chunk('done')
        return resp

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))

    session = Session(agent_id='agent-1', user_id='u1', folders=None)
    await session.save()
    await claim_new(str(session.id), 'u1', 'agent-1')

    # Slow down set_ran_on slightly so an unsequenced _save_default_folders would
    # have read ran_on=None and clobbered ChatIndex.ran_on back to None.
    orig_set_ran_on = Session.set_ran_on

    async def slow_set_ran_on(self, place):
        await asyncio.sleep(0.02)
        await orig_set_ran_on(self, place)

    monkeypatch.setattr(Session, 'set_ran_on', slow_set_ran_on)

    ctx = ToolExecutionContext(user_id='u1', session_id=str(session.id), agent_id='agent-1')
    await session('hello', _agent(), interface='web', stream=False, output=_noop_output, tool_context=ctx)

    stored = await Session.get(str(session.id))
    row = await ChatIndex.find_one({'session_id': str(session.id)})
    assert stored is not None and stored.ran_on is not None and stored.ran_on['kind'] == 'server'
    assert stored.folders is not None and len(stored.folders) >= 1
    assert row is not None and row.ran_on is not None and row.ran_on['kind'] == 'server'


@pytest.mark.asyncio
async def test_swarm_settings_deduplicated_across_rules_category_and_team_note(monkeypatch):
    import importlib

    from cognitrix.projects import context as project_context
    from cognitrix.projects import team as project_team
    from cognitrix.swarms import service as swarms_service

    swarm_tools = importlib.import_module('cognitrix.tools.swarm')

    capture: dict[str, Any] = {}
    _stub_turn_environment(monkeypatch, llm_capture=capture)
    _patch_default_lookups(monkeypatch)

    calls: list[str] = []

    async def counted_get_settings(user_key: str):
        calls.append(user_key)
        await asyncio.sleep(0.01)
        return SimpleNamespace(enabled=True, blocked_providers=['groq'], admin_providers=['anthropic'])

    teammate = _agent(id='agent-2', name='Reviewer')
    lead = _agent(id='agent-1', name='Lead')

    async def fake_team_agents(_project, _owner):
        return [lead, teammate]

    monkeypatch.setattr(swarms_service, 'get_settings', counted_get_settings)
    monkeypatch.setattr(project_team, 'team_agents', fake_team_agents)

    project = SimpleNamespace(
        id='proj-1', name='App', user_id='u1', repos=[], instructions='',
        knowledge=[], folders=[], shared_sandbox=False, team_lead='agent-1',
        agents=['agent-1', 'agent-2'],
    )
    proj_tok = project_context.set_project(project)
    req_tok = swarm_tools.swarm_requested.set(True)
    rules_tok = swarm_tools.swarm_rules.set(None)
    try:
        ctx = ToolExecutionContext(user_id='u1', session_id='sess-1', agent_id='agent-1')
        await _session(project_id='proj-1', project_team=True)._run_turn(
            'build feature', lead, interface='web', stream=False, output=_noop_output,
            save_history=False, tool_context=ctx,
        )
    finally:
        swarm_tools.swarm_rules.reset(rules_tok)
        swarm_tools.swarm_requested.reset(req_tok)
        project_context.reset(proj_tok)

    # One single DB read across _lookup_swarm_rules, _lookup_swarm_category, and _team_note.
    assert calls == ['u1']
    assert capture['swarm_rules'] == {'blocked': ['groq'], 'only': ['anthropic']}
    tool_names = {t['function']['name'].lower().replace('_', ' ') for t in (capture['tools'] or [])}
    assert 'spawn workers' in tool_names
    assert 'Reviewer' in capture['prompt'][0]['content']

    # Different project owner still fetches that project owner's settings separately.
    calls.clear()
    capture.clear()
    other_project = SimpleNamespace(
        id='proj-2', name='Other', user_id='u2', repos=[], instructions='',
        knowledge=[], folders=[], shared_sandbox=False, team_lead='agent-1',
        agents=['agent-1', 'agent-2'],
    )
    proj_tok = project_context.set_project(other_project)
    req_tok = swarm_tools.swarm_requested.set(True)
    rules_tok = swarm_tools.swarm_rules.set(None)
    try:
        ctx = ToolExecutionContext(user_id='u1', session_id='sess-1', agent_id='agent-1')
        await _session(project_id='proj-2', project_team=True)._run_turn(
            'build feature', lead, interface='web', stream=False, output=_noop_output,
            save_history=False, tool_context=ctx,
        )
    finally:
        swarm_tools.swarm_rules.reset(rules_tok)
        swarm_tools.swarm_requested.reset(req_tok)
        project_context.reset(proj_tok)

    assert calls == ['u1', 'u2']

    # Transient failure in get_settings stays isolated and is not cached across turns.
    calls.clear()
    capture.clear()

    async def failing_get_settings(user_key: str):
        calls.append(user_key)
        raise RuntimeError('db blip')

    monkeypatch.setattr(swarms_service, 'get_settings', failing_get_settings)
    req_tok = swarm_tools.swarm_requested.set(True)
    rules_tok = swarm_tools.swarm_rules.set(None)
    try:
        ctx = ToolExecutionContext(user_id='u1', session_id='sess-1', agent_id='agent-1')
        await _session()._run_turn(
            'hi', _agent(), interface='web', stream=False, output=_noop_output,
            save_history=False, tool_context=ctx,
        )
    finally:
        swarm_tools.swarm_rules.reset(rules_tok)
        swarm_tools.swarm_requested.reset(req_tok)

    assert calls == ['u1']
    assert capture['prompt'] is not None
    assert capture['swarm_rules'] is None


@pytest.mark.asyncio
async def test_minimal_agent_without_llm_or_tools_does_not_crash_turn_setup(monkeypatch):
    _patch_default_lookups(monkeypatch)
    seen = []

    class Context:
        async def build_prompt(self, _agent, current):
            seen.append(list(current.chat))
            raise RuntimeError('reached build_prompt')

    minimal_agent = SimpleNamespace(
        process_prompt=lambda prompt: {'role': 'User', 'type': 'text', 'content': prompt},
        get_context_manager=lambda: Context(),
    )
    session = Session(agent_id='agent-1')
    with pytest.raises(RuntimeError, match='reached build_prompt'):
        await session._run_turn('hi', minimal_agent, interface='cli', save_history=False)
    assert len(seen) == 1
