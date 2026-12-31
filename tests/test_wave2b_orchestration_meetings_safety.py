"""Unit tests for Wave 2B (Swarms, Arena, Bench/Evals, Planning/Tasks,
Meetings, Artifacts, and Safety Action Reviewer) on CLI-only installs (zero API keys)."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from PIL import Image

from cognitrix.common.process_security import HostProcessMode
from cognitrix.providers import backup, harness, side
from cognitrix.providers.base import LLM
from cognitrix.utils.llm_response import LLMResponse


@pytest.fixture(autouse=True)
def _clean_backup_and_turn():
    backup.reset()
    rule_tok = backup.worker_rules.set(None)
    turn_tok = harness.turn.set(None)
    yield
    harness.turn.reset(turn_tok)
    backup.worker_rules.reset(rule_tok)
    backup.reset()


def _cli_only_env(monkeypatch, *installed_clis: str) -> None:
    """Configure zero API keys, trusted local host, and only ``installed_clis`` available."""
    from cognitrix.config import settings
    from cognitrix.usage import harness_limits

    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, _p: False)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, _p: '')
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr(harness, 'find_program', lambda k: f'/fake/{k}' if k in installed_clis else None)
    monkeypatch.setattr(harness_limits, 'snapshot', lambda local=True: {'clis': []})
    monkeypatch.setattr(harness_limits, 'blocking', lambda _k, _m: {'blocked': False, 'denied': False, 'back_at': None})
    monkeypatch.setattr(side, '_cached_live_models', lambda _p: [])

    # Guard: bare interactive harness.stream / respond must NEVER be called by detached callers.
    async def _forbid_interactive(*_a, **_kw):
        raise AssertionError('Detached caller must not invoke interactive harness.respond/stream')

    monkeypatch.setattr(harness, 'respond', _forbid_interactive)
    monkeypatch.setattr(harness, 'stream', _forbid_interactive)


def _record_headless(monkeypatch, reply_fn):
    """Mock ``harness.complete_headless`` and record every invocation."""
    calls: list[dict] = []

    async def fake_complete(provider, model, prompt, **kw):
        rec = {'provider': provider, 'model': model, 'prompt': prompt, **kw}
        calls.append(rec)
        out = reply_fn(rec)
        if isinstance(out, LLMResponse):
            return out
        return LLMResponse(chunks=[str(out)], error=None, finish_reason='stop')

    monkeypatch.setattr(harness, 'complete_headless', fake_complete)
    return calls


# =============================================================================
# 1. Swarms: _ask, _judge_llm, _judge, _digest, _resolve_review_models,
#    review_preflight_warning, _review
# =============================================================================

@pytest.mark.asyncio
async def test_swarms_ask_wraps_cli_harness_when_no_turn_info(monkeypatch):
    from cognitrix.swarms import service

    _cli_only_env(monkeypatch, 'codex')
    calls = _record_headless(monkeypatch, lambda _rec: 'Isolated headless reply')

    raw_cli = LLM(provider='codex', model='gpt-6.3-astra')
    out = await service._ask(raw_cli, 'Be strict.', 'Grade this output.')
    assert out == 'Isolated headless reply'
    assert len(calls) == 1
    assert calls[0]['provider'] == 'codex'
    assert calls[0]['model'] == 'gpt-6.3-astra'
    assert calls[0]['strict_tool_free'] is False

    # Already-wrapped HeadlessHarnessLLM passes through without re-wrapping.
    calls.clear()
    wrapped = side.HeadlessHarnessLLM('claude-code', 'claude-haiku-5-5', tier='fast', strict_tool_free=True)
    out2 = await service._ask(wrapped, 'Be fast.', 'Summarize.')
    assert out2 == 'Isolated headless reply'
    assert len(calls) == 1
    assert calls[0]['provider'] == 'claude-code'
    assert calls[0]['model'] == 'claude-haiku-5-5'
    assert calls[0]['strict_tool_free'] is True


@pytest.mark.asyncio
async def test_swarms_judge_llm_and_judge_prefer_strict_then_fallback_all_clis(tmp_path, monkeypatch):
    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmRun, SwarmWorker
    from tests.test_session_ownership_routes import _initialize_routes_db

    await _initialize_routes_db(tmp_path)
    for model in (SwarmRun, SwarmWorker):
        await model.create_table_async()

    lead = SimpleNamespace(id='lead1', name='Lead', llm=LLM(provider='codex', model='gpt-6.3-astra'))
    monkeypatch.setattr(service, '_reviewer_source_llm', lambda _s: _async_val(lead.llm))
    monkeypatch.setattr(service, '_helper_settings_and_rules', lambda _s: _async_val((None, {})))

    swarm = SwarmRun(user_id='u1', agent_id='lead1', title='Best Of', mode='best_of')
    await swarm.save()

    # 1. Both claude-code and codex installed -> strict_tool_free prefers claude-code flagship.
    _cli_only_env(monkeypatch, 'claude-code', 'codex')
    picked = await service._judge_llm(swarm)
    assert isinstance(picked, side.HeadlessHarnessLLM)
    assert picked.provider == 'claude-code'
    assert picked.tier == 'flagship'
    assert picked.strict_tool_free is True

    # 2. Only codex installed -> falls back to strict_tool_free=False codex flagship and _judge picks winner.
    _cli_only_env(monkeypatch, 'codex')
    calls = _record_headless(monkeypatch, lambda _rec: 'WINNER: b\nAttempt b is more accurate.')
    picked2 = await service._judge_llm(swarm)
    assert isinstance(picked2, side.HeadlessHarnessLLM)
    assert picked2.provider == 'codex'
    assert picked2.tier == 'flagship'
    assert picked2.strict_tool_free is False

    r1 = tmp_path / 'a.md'
    r2 = tmp_path / 'b.md'
    r1.write_text('First attempt', encoding='utf-8')
    r2.write_text('Second attempt (better)', encoding='utf-8')
    w1 = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='a', status='done', brief='solve x', result_path=str(r1))
    w2 = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='b', status='done', brief='solve x', result_path=str(r2))
    await service._judge(swarm, [w1, w2])
    assert swarm.judge['winner'] == 'b'
    assert len(calls) == 1
    assert calls[0]['provider'] == 'codex'


@pytest.mark.asyncio
async def test_swarms_digest_uses_fast_tier_headless_cli(tmp_path, monkeypatch):
    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmRun, SwarmWorker

    _cli_only_env(monkeypatch, 'codex')
    calls = _record_headless(monkeypatch, lambda _rec: '- Merged finding [w1, w2]')

    lead = SimpleNamespace(id='lead1', name='Lead', llm=LLM(provider='codex', model='gpt-6.3-astra'))
    monkeypatch.setattr(service, '_lead_agent', lambda _s: _async_val(lead))
    monkeypatch.setattr(service, '_helper_settings_and_rules', lambda _s: _async_val((None, {})))

    swarm = SwarmRun(user_id='u1', agent_id='lead1', title='Digest')
    w1 = SwarmWorker(swarm_id='s1', user_id='u1', name='w1', status='done', summary='Fact A')
    w2 = SwarmWorker(swarm_id='s1', user_id='u1', name='w2', status='done', summary='Fact B')

    digest = await service._digest(swarm, [w1, w2])
    assert 'Merged finding' in digest
    assert len(calls) == 1
    assert calls[0]['provider'] == 'codex'
    assert calls[0]['model'] == side.HARNESS_FAST_MODELS['codex'][0]


@pytest.mark.asyncio
@pytest.mark.parametrize('cli_provider', ['claude-code', 'opencode', 'codex', 'copilot-cli', 'antigravity-cli'])
async def test_swarms_review_and_preflight_support_all_five_clis(tmp_path, monkeypatch, cli_provider):
    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmRun, SwarmWorker
    from tests.test_session_ownership_routes import _initialize_routes_db

    await _initialize_routes_db(tmp_path)
    await SwarmRun.create_table_async()

    _cli_only_env(monkeypatch, cli_provider)
    calls = _record_headless(monkeypatch, lambda _rec: 'REVISE\n- Add concrete numbers.')

    lead = SimpleNamespace(id='lead1', name='Lead', llm=LLM(provider=cli_provider, model=''))
    monkeypatch.setattr(service, '_reviewer_source_llms', lambda _s: _async_val((lead.llm, None)))
    monkeypatch.setattr(service, '_helper_settings_and_rules', lambda _s: _async_val((None, {})))
    monkeypatch.setattr(service, 'get_settings', lambda _u: _async_val(None))

    warning = await service.review_preflight_warning('u1', lead, inline=True)
    assert warning == ''

    swarm = SwarmRun(user_id='u1', agent_id='lead1', title='All-CLI Review', review=True)
    await swarm.save()
    worker = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='w1', brief='report metrics')

    verdict, notes = await service._review(swarm, worker, 'Metrics looked fine.')
    assert verdict == 'revise'
    assert 'Add concrete numbers.' in notes
    assert len(calls) == 1
    assert calls[0]['provider'] == cli_provider
    assert calls[0]['strict_tool_free'] is (cli_provider in harness.STRICT_TOOL_FREE_HARNESSES)
    assert calls[0]['model'] == side.HARNESS_FLAGSHIP_MODELS[cli_provider][0]


@pytest.mark.asyncio
async def test_swarms_review_prefers_strict_tool_free_over_non_strict_cli(monkeypatch):
    from cognitrix.swarms import service

    _cli_only_env(monkeypatch, 'claude-code', 'codex')
    raw_llm = LLM(provider='codex', model='gpt-6.3-astra')
    fallback_llm = LLM(provider='claude-code', model='claude-sonnet-5-6')
    api_cands, _api_why, cli_target, cli_why = service._resolve_review_models(
        raw_llm, {}, None, fallback_llm=fallback_llm,
    )
    assert api_cands == []
    assert cli_why == ''
    assert cli_target is not None
    assert cli_target.provider == 'claude-code'

    # Without a strict tool-free fallback, falls back to isolated headless codex.
    _cli_only_env(monkeypatch, 'codex')
    api_cands2, _api_why2, cli_target2, cli_why2 = service._resolve_review_models(
        raw_llm, {}, None, fallback_llm=fallback_llm,
    )
    assert api_cands2 == []
    assert cli_why2 == ''
    assert cli_target2 is not None
    assert cli_target2.provider == 'codex'


# =============================================================================
# 2. Arena: _judge_llm and judge_round on CLI-only setups
# =============================================================================

@pytest.mark.asyncio
async def test_arena_judge_llm_prefers_strict_and_falls_back_to_non_strict_cli(monkeypatch):
    from cognitrix.agents import access as agent_access
    from cognitrix.arena import service as arena_service

    lead = SimpleNamespace(id='a1', name='Main', llm=LLM(provider='antigravity-cli', model='gemini-4-carbon-high'))
    monkeypatch.setattr(agent_access, 'find_visible_agent', lambda _u, **_kw: _async_val(None))
    monkeypatch.setattr(arena_service, '_default_agent', lambda _u: _async_val(lead))
    monkeypatch.setattr(arena_service, '_rules', lambda _u: _async_val({}))

    # Both opencode (strict) and antigravity-cli installed -> picks opencode strict flagship.
    _cli_only_env(monkeypatch, 'opencode', 'antigravity-cli')
    judge_strict, why_s = await arena_service._judge_llm('u1')
    assert why_s == '' and isinstance(judge_strict, side.HeadlessHarnessLLM)
    assert judge_strict.provider == 'opencode'
    assert judge_strict.tier == 'flagship'
    assert judge_strict.strict_tool_free is True

    # Only antigravity-cli installed -> falls back to strict_tool_free=False flagship.
    _cli_only_env(monkeypatch, 'antigravity-cli')
    judge_agy, why_a = await arena_service._judge_llm('u1')
    assert why_a == '' and isinstance(judge_agy, side.HeadlessHarnessLLM)
    assert judge_agy.provider == 'antigravity-cli'
    assert judge_agy.tier == 'flagship'
    assert judge_agy.strict_tool_free is False
    assert judge_agy.model == 'gemini-4-carbon-high'


# =============================================================================
# 3. Bench (agents/bench.py) & Swarms Evals (swarms/evals.py)
# =============================================================================

@pytest.mark.asyncio
async def test_bench_grade_and_run_route_cli_through_isolated_headless_flagship(tmp_path, monkeypatch):
    from cognitrix.agents import bench
    from tests.test_session_ownership_routes import _initialize_routes_db

    await _initialize_routes_db(tmp_path)
    for model in bench.MODELS:
        await model.create_table_async()

    _cli_only_env(monkeypatch, 'codex')
    calls = _record_headless(monkeypatch, lambda _rec: 'SCORE: 9\nAccurate and complete.')

    # Even if an outer interactive TurnInfo exists, untrusted graded output must use isolated headless.
    tok = harness.turn.set(harness.TurnInfo(session_id='s-live', folders=(), host_process_mode=HostProcessMode.TRUSTED_LOCAL))
    try:
        case = await bench.add_case('u1', 'a1', 'What is 2+2?', 'Says 4.')
        score, note = await bench.grade(LLM(provider='codex', model=''), case, 'The answer is 4.')
        assert score == 9.0
        assert 'Accurate' in note
        assert len(calls) == 1
        assert calls[0]['provider'] == 'codex'
        assert calls[0]['model'] == side.HARNESS_FLAGSHIP_MODELS['codex'][0]

        # bench.run wraps agent.llm automatically.
        calls.clear()
        agent = SimpleNamespace(
            id='a1',
            llm=LLM(provider='codex', model='gpt-6.3-astra'),
            system_prompt='Be helpful.',
        )
        row = bench.BenchRun(user_id='u1', agent_id='a1', started=bench.now_str(), proposed='{}', results='[]')
        await row.save()
        row = (await bench.runs_for('u1', 'a1'))[0]

        async def fake_run_one(_uid, _which, c):
            return {'case_id': str(c.id), 'session_id': 's', 'error': '', 'tokens': 5, 'seconds': 0.2, 'answer': '4'}

        done = await bench.run(row, agent, [case], {}, run_one=fake_run_one)
        parsed = json.loads(done.results)
        assert parsed[0]['score'] == 9.0
        assert parsed[0]['passed'] is True
        assert len(calls) == 1
        assert calls[0]['model'] == 'gpt-6.3-astra'
    finally:
        harness.turn.reset(tok)


@pytest.mark.asyncio
async def test_swarms_evals_judge_and_run_route_cli_through_isolated_headless(monkeypatch):
    from cognitrix.swarms import evals

    _cli_only_env(monkeypatch, 'claude-code')
    calls = _record_headless(monkeypatch, lambda _rec: 'SCORE: 8\nGood coverage.')

    job = evals.JOBS[-1]
    score, note = await evals.judge(LLM(provider='claude-code', model=''), job, 'Canberra.')
    assert score == 8.0
    assert 'Good coverage.' in note
    assert len(calls) == 1
    assert calls[0]['provider'] == 'claude-code'
    assert calls[0]['strict_tool_free'] is True
    assert calls[0]['model'] == side.HARNESS_FLAGSHIP_MODELS['claude-code'][0]

    # evals.run wraps agent.llm automatically.
    calls.clear()
    agent = SimpleNamespace(id='a1', name='Lead', llm=LLM(provider='claude-code', model='claude-sonnet-5-6'))

    async def fake_run_job(_u, _a, j, *, swarm, timeout=1200.0):
        return {'job': j.id, 'kind': j.kind, 'swarm': swarm, 'session_id': 's1', 'error': '',
                'answer': 'Canberra.', 'workers': 0, 'workers_done': 0, 'tokens': 10, 'seconds': 0.1}

    monkeypatch.setattr(evals, 'run_job', fake_run_job)
    report = await evals.run('u1', agent, [job], log=lambda _msg: None)
    assert report['rows'][0]['score'] == 8.0
    assert len(calls) == 1
    assert calls[0]['model'] == 'claude-sonnet-5-6'


# =============================================================================
# 4. Planning & Task Orchestration: StructuredPlanner, _planner_plan,
#    _assign_agents, _evaluation_llm, evaluate_step, _synthesize_step_results
# =============================================================================

@pytest.mark.asyncio
async def test_structured_planner_and_orchestrator_planning_assignment_eval_synthesis(monkeypatch):
    from cognitrix.planning.structured_planner import StructuredPlanner
    from cognitrix.tasks import evaluation, orchestrator
    from cognitrix.tasks.results import StepResult, UsageSummary

    _cli_only_env(monkeypatch, 'claude-code')

    plan_json = json.dumps({
        'steps': [
            {
                'step_number': 1,
                'title': 'Gather data',
                'description': 'Collect source facts.',
                'expected_output': 'Fact list',
                'assigned_agent': 'auto',
                'required_tools': [],
                'dependencies': [],
                'verification_criteria': 'Facts listed',
            },
            {
                'step_number': 2,
                'title': 'Write report',
                'description': 'Draft final summary.',
                'expected_output': 'Report',
                'assigned_agent': 'auto',
                'required_tools': [],
                'dependencies': [1],
                'verification_criteria': 'Clear report',
            },
        ],
    })

    # 4a. StructuredPlanner.create_plan
    calls = _record_headless(monkeypatch, lambda _rec: f'```json\n{plan_json}\n```')
    leader = SimpleNamespace(
        name='Lead',
        system_prompt='Lead planner',
        llm=LLM(provider='claude-code', model=''),
        tools=[],
    )
    writer = SimpleNamespace(name='Writer', system_prompt='Writes reports', llm=leader.llm, tools=[])
    planner = StructuredPlanner(leader.llm)
    task_plan = await planner.create_plan('Produce report', [leader, writer], [])
    assert len(task_plan.steps) == 2
    assert task_plan.steps[0].title == 'Gather data'
    assert len(calls) == 1
    assert calls[0]['json_mode'] is True
    assert calls[0]['strict_tool_free'] is True
    assert calls[0]['model'] == side.HARNESS_FLAGSHIP_MODELS['claude-code'][0]

    # 4b. orchestrator._planner_plan
    calls.clear()
    task = SimpleNamespace(id='t1', title='Quarterly Report', description='Produce report', done_when='')
    steps = await orchestrator._planner_plan(task, [leader, writer], leader)
    assert len(steps) == 2 and steps[1]['dependencies'] == [0]
    assert len(calls) == 1 and calls[0]['json_mode'] is True

    # 4c. orchestrator._assign_agents
    calls = _record_headless(monkeypatch, lambda _rec: '{"0": "Lead", "1": "Writer"}')
    await orchestrator._assign_agents(steps, [leader, writer], leader)
    assert [s['agent_name'] for s in steps] == ['Lead', 'Writer']
    assert len(calls) == 1
    assert calls[0]['json_mode'] is True
    assert calls[0]['provider'] == 'claude-code'

    # 4d. orchestrator._evaluation_llm & evaluation.evaluate_step
    monkeypatch.setattr(
        orchestrator,
        'instantiate_runtime',
        lambda _snap, tool_resolver=None: SimpleNamespace(llm=LLM(provider='claude-code', model='claude-sonnet-5-6')),
    )
    eval_llm = orchestrator._evaluation_llm(SimpleNamespace())
    assert isinstance(eval_llm, side.HeadlessHarnessLLM)
    assert eval_llm.tier == 'flagship'
    assert eval_llm.response_format == {'type': 'json_object'}

    calls = _record_headless(monkeypatch, lambda _rec: '{"finalscore": 9, "suggestions": []}')
    # Also test passing a raw CLI LLM directly to evaluate_step!
    verdict = await evaluation.evaluate_step(
        LLM(provider='codex', model='gpt-6.3-astra'),
        'Write summary',
        'Complete summary with facts.',
        'Must be clear and complete.',
    )
    assert verdict.passed is True
    assert verdict.finalscore == 9.0
    assert len(calls) == 1
    assert calls[0]['provider'] == 'codex'
    assert calls[0]['json_mode'] is True
    assert '<UNTRUSTED_EVALUATION_DATA_JSON>' in calls[0]['prompt']

    # 4e. orchestrator._synthesize_step_results
    calls = _record_headless(monkeypatch, lambda _rec: 'Final synthesized report.')
    step_res = [
        StepResult(text='Step 1 output', usage=UsageSummary(prompt_tokens=10, completion_tokens=5, llm_calls=1)),
        StepResult(text='Step 2 output', usage=UsageSummary(prompt_tokens=20, completion_tokens=10, llm_calls=1)),
    ]
    synthesized = await orchestrator._synthesize_step_results(task, step_res, SimpleNamespace())
    assert synthesized.text == 'Final synthesized report.'
    assert len(calls) == 1
    assert calls[0]['provider'] == 'claude-code'
    assert calls[0]['model'] == 'claude-sonnet-5-6'


# =============================================================================
# 5. Meetings: notes (_ask, write_notes, process), live (compose_answer,
#    _phrase, _live_notes), callpage (describe_slide with image staging)
# =============================================================================

@pytest.mark.asyncio
async def test_meetings_notes_live_and_describe_slide_route_cli_headless(tmp_path, monkeypatch):
    from cognitrix.meetings import callpage, live, notes
    from tests.test_session_ownership_routes import _initialize_routes_db

    await _initialize_routes_db(tmp_path)
    await notes.MeetingNote.create_table_async()

    _cli_only_env(monkeypatch, 'codex')
    cli_llm = LLM(provider='codex', model='gpt-6.3-astra')

    # 5a. notes._ask, notes.write_notes, notes.process -> flagship tier
    note_md = (
        '## Summary\nWe agreed on the release plan.\n\n'
        '## Decisions\n- Ship on Friday.\n\n'
        '## Action items\n- **Amos** - Publish release notes.\n\n'
        '## Discussion\nReviewed readiness.'
    )
    calls = _record_headless(monkeypatch, lambda _rec: note_md)

    transcript = 'Amos: Let us ship the release on Friday and I will publish the release notes right after.'
    written = await notes.write_notes(cli_llm, transcript, title='Release Sync')
    assert '## Summary' in written
    assert len(calls) == 1
    assert calls[0]['provider'] == 'codex'
    assert calls[0]['model'] == 'gpt-6.3-astra'

    # notes.process end-to-end from saved transcript
    calls.clear()
    row = notes.MeetingNote(user_id='u1', title='Release Sync', transcript=transcript, status=notes.QUEUED)
    await row.save()
    monkeypatch.setattr(notes, '_agent_llm', lambda _u, _aid: _async_val(SimpleNamespace(id='a1', llm=cli_llm)))
    await notes.process(str(row.id), None)
    saved = await notes.MeetingNote.get(str(row.id))
    assert saved.status == notes.DONE
    assert 'Ship on Friday.' in saved.notes
    assert saved.action_items == [{'owner': 'Amos', 'what': 'Publish release notes.'}]
    assert len(calls) == 1 and calls[0]['model'] == 'gpt-6.3-astra'

    # 5b. live.compose_answer -> fast tier
    calls = _record_headless(monkeypatch, lambda _rec: 'Yes, the release is scheduled for Friday.')
    kind, reply = await live.compose_answer(
        cli_llm, agent='Assistant', owner='Amos', name='Assistant', platform='meet',
        mode='chat', lines=['Kofi: Assistant, when is the release?'],
    )
    assert (kind, reply) == ('say', 'Yes, the release is scheduled for Friday.')
    assert len(calls) == 1
    assert calls[0]['model'] == side.HARNESS_FAST_MODELS['codex'][0]

    # 5c. live._phrase & live._live_notes -> fast tier
    calls = _record_headless(monkeypatch, lambda _rec: 'Could we also confirm the QA owner?')
    fake_call = object.__new__(live._Call)
    fake_call.id = str(row.id)
    fake_call.agent = SimpleNamespace(name='Assistant', llm=cli_llm)
    fake_call.owner = 'Amos'
    fake_call.row = SimpleNamespace(reply_mode='chat', bot_name='Assistant')
    phrased = await fake_call._phrase('Ask who owns QA')
    assert phrased == 'Could we also confirm the QA owner?'
    assert len(calls) == 1
    assert calls[0]['model'] == side.HARNESS_FAST_MODELS['codex'][0]

    calls = _record_headless(monkeypatch, lambda _rec: '**So far**\nDiscussed Friday release.')
    saved_updates: list[dict] = []
    monkeypatch.setattr(live, '_set', lambda _mid, **kw: _async_val(saved_updates.append(kw)))
    await fake_call._live_notes(['Amos: Ship on Friday.'])
    assert saved_updates and 'Friday release' in saved_updates[0]['live_notes']
    assert len(calls) == 1
    assert calls[0]['model'] == side.HARNESS_FAST_MODELS['codex'][0]

    # 5d. callpage.describe_slide -> fast tier + PIL image encoded as PNG bytes for staging
    calls = _record_headless(monkeypatch, lambda _rec: 'Slide: Q4 Launch Timeline — Ship Friday.')
    img = Image.new('RGB', (64, 64), color=(12, 34, 56))
    desc = await callpage.describe_slide(cli_llm, img, ['Amos: Here is the launch timeline.'])
    assert 'Q4 Launch Timeline' in desc
    assert len(calls) == 1
    assert calls[0]['provider'] == 'codex'
    assert calls[0]['model'] == side.HARNESS_FAST_MODELS['codex'][0]
    assert calls[0]['images'] and len(calls[0]['images']) == 1
    assert isinstance(calls[0]['images'][0], bytes)
    assert calls[0]['images'][0].startswith(b'\x89PNG\r\n\x1a\n')


# =============================================================================
# 6. Artifacts: comments._answer & api/routes/artifact_pages._ask
# =============================================================================

@pytest.mark.asyncio
async def test_artifact_comments_answer_and_bridge_ask_use_fast_headless_cli(monkeypatch):
    from cognitrix.agents import access as agent_access
    from cognitrix.api.routes import artifact_pages as artifact_routes
    from cognitrix.artifact_pages import comments, store
    from cognitrix.meetings import notes as meeting_notes

    _cli_only_env(monkeypatch, 'opencode')
    cli_agent = SimpleNamespace(
        id='a1', name='Assistant', llm=LLM(provider='opencode', model='anthropic/claude-sonnet-5-6'),
    )

    # 6a. artifact_pages/comments.py:_answer
    calls = _record_headless(monkeypatch, lambda _rec: 'The table shows Q4 revenue is $1.2M.')
    page = SimpleNamespace(id='p1', owner_id='u1', agent_id='a1', title='Q4 Brief', version=1)
    comment = SimpleNamespace(
        id='c1', thread_id='', author_id='viewer1', author_name='Ama',
        body='@agent What is Q4 revenue?', anchor={},
    )
    posted: list[dict] = []

    monkeypatch.setattr(agent_access, 'find_visible_agent', lambda _u, **_kw: _async_val(cli_agent))
    monkeypatch.setattr(store, 'get_page', lambda _pid: _async_val(page))
    monkeypatch.setattr(store, 'role_of', lambda _p, _u: 'view')
    monkeypatch.setattr(store, 'can_edit', lambda _r: False)
    monkeypatch.setattr(store, 'viewer_version_resolved', lambda _p, _r: _async_val((1, SimpleNamespace(id='v1'))))
    monkeypatch.setattr(store, 'read_source_async', lambda _p, _v, version_id='': _async_val('Q4 revenue: $1.2M'))
    monkeypatch.setattr(comments, 'thread_rows', lambda _pid: _async_val([comment]))
    monkeypatch.setattr(comments, 'viewer_questions_on', lambda: True)
    monkeypatch.setattr(comments, 'add', lambda _p, **kw: _async_val(posted.append(kw)))

    await comments._answer(page, comment)
    assert len(posted) == 1
    assert posted[0]['body'] == 'The table shows Q4 revenue is $1.2M.'
    assert len(calls) == 1
    assert calls[0]['provider'] == 'opencode'
    assert calls[0]['strict_tool_free'] is True
    assert calls[0]['model'] == side.HARNESS_FAST_MODELS['opencode'][0]

    # 6b. api/routes/artifact_pages.py:_ask
    calls = _record_headless(monkeypatch, lambda _rec: '42')
    monkeypatch.setattr(meeting_notes, '_agent_llm', lambda _u, _aid: _async_val(cli_agent))
    answer = await artifact_routes._ask(page, 'u1', 'What is 6 * 7?')
    assert answer == '42'
    assert len(calls) == 1
    assert calls[0]['provider'] == 'opencode'
    assert calls[0]['strict_tool_free'] is True
    assert calls[0]['model'] == side.HARNESS_FAST_MODELS['opencode'][0]


# =============================================================================
# 7. Safety Action Reviewer: _load_reviewer_llm, _ask, review_action
# =============================================================================

@pytest.mark.asyncio
async def test_action_reviewer_routes_cli_via_flagship_headless_when_no_turn_info(monkeypatch):
    from cognitrix.safety import action_reviewer as ar
    from cognitrix.safety.destructive_ops import RiskAssessment, RiskLevel

    _cli_only_env(monkeypatch, 'claude-code')
    monkeypatch.setenv('COGNITRIX_REVIEWER', 'unattended')
    monkeypatch.setenv('COGNITRIX_REVIEWER_PROVIDER', 'claude-code')
    monkeypatch.delenv('COGNITRIX_REVIEWER_MODEL', raising=False)
    monkeypatch.setattr(LLM, 'load_llm', staticmethod(lambda provider: LLM(provider=provider, model='')))

    # Unattended task: harness.turn.get() is None -> loads strict_tool_free HeadlessHarnessLLM(tier='flagship').
    loaded = ar._load_reviewer_llm()
    assert isinstance(loaded, side.HeadlessHarnessLLM)
    assert loaded.provider == 'claude-code'
    assert loaded.tier == 'flagship'
    assert loaded.strict_tool_free is True
    assert loaded.model == side.HARNESS_FLAGSHIP_MODELS['claude-code'][0]
    assert loaded.harness_mode == 'read_only'
    assert loaded.response_format == {'type': 'json_object'}

    # review_action returns real ALLOW verdict for strict tool-free harnesses.
    calls = _record_headless(
        monkeypatch,
        lambda _rec: '```json\n{"decision": "allow", "reason": "Matches the stated task goal."}\n```',
    )
    risk = RiskAssessment(RiskLevel.MEDIUM, ['file_overwrite'], 'Overwrites report.md')
    verdict = await ar.review_action('Write', {'path': 'report.md'}, risk, goal='Update report.md')
    assert verdict.decision == ar.ALLOW
    assert verdict.reason == 'Matches the stated task goal.'
    assert verdict.model == f"claude-code/{side.HARNESS_FLAGSHIP_MODELS['claude-code'][0]}"
    assert len(calls) == 1
    assert calls[0]['json_mode'] is True
    assert calls[0]['strict_tool_free'] is True
    assert calls[0]['provider'] == 'claude-code'

    # Direct _ask(raw_cli_llm, prompt) with harness.turn.get() is None wraps strict harnesses cleanly.
    calls = _record_headless(
        monkeypatch,
        lambda _rec: '{"decision": "block", "reason": "Unrelated deletion."}',
    )
    raw_resp = await ar._ask(
        LLM(provider='opencode', model=''),
        ar.build_review_prompt('Delete', {'path': '/etc/hosts'}, risk, 'Write report'),
    )
    parsed = ar.parse_verdict(raw_resp.llm_response)
    assert parsed.decision == ar.BLOCK
    assert len(calls) == 1
    assert calls[0]['provider'] == 'opencode'
    assert calls[0]['strict_tool_free'] is True
    assert calls[0]['model'] == side.HARNESS_FLAGSHIP_MODELS['opencode'][0]
    assert calls[0]['json_mode'] is True


@pytest.mark.asyncio
@pytest.mark.parametrize('unsafe_cli', ['codex', 'copilot-cli', 'antigravity-cli'])
async def test_untrusted_artifact_and_safety_callers_fail_closed_on_non_strict_clis(monkeypatch, unsafe_cli):
    from cognitrix.agents import access as agent_access
    from cognitrix.api.routes import artifact_pages as artifact_routes
    from cognitrix.artifact_pages import comments, store
    from cognitrix.meetings import notes as meeting_notes
    from cognitrix.safety import action_reviewer as ar
    from cognitrix.safety.destructive_ops import RiskAssessment, RiskLevel

    _cli_only_env(monkeypatch, unsafe_cli)
    calls = _record_headless(monkeypatch, lambda _rec: 'SHOULD NEVER RUN')

    # 1. Safety action reviewer: _load_reviewer_llm enforces strict_tool_free=True, review_action returns ASK, _ask errors.
    monkeypatch.setenv('COGNITRIX_REVIEWER', 'unattended')
    monkeypatch.setenv('COGNITRIX_REVIEWER_PROVIDER', unsafe_cli)
    monkeypatch.delenv('COGNITRIX_REVIEWER_MODEL', raising=False)
    monkeypatch.setattr(LLM, 'load_llm', staticmethod(lambda provider: LLM(provider=provider, model='')))
    loaded_unsafe = ar._load_reviewer_llm()
    assert isinstance(loaded_unsafe, side.HeadlessHarnessLLM)
    assert loaded_unsafe.strict_tool_free is True

    risk = RiskAssessment(RiskLevel.MEDIUM, ['file_overwrite'], 'Overwrites file')
    verdict = await ar.review_action('Write', {'path': 'a.txt'}, risk, goal='test')
    assert verdict.decision == ar.ASK
    ask_resp = await ar._ask(LLM(provider=unsafe_cli, model=''), ar.build_review_prompt('Write', {}, risk, 'test'))
    assert ask_resp.error
    assert calls == []

    # 2. Artifact page comments._answer fails closed without posting or invoking the CLI.
    cli_agent = SimpleNamespace(id='a1', name='Assistant', llm=LLM(provider=unsafe_cli, model=''))
    page = SimpleNamespace(id='p1', owner_id='u1', agent_id='a1', title='Shared Page', version=1)
    comment = SimpleNamespace(id='c1', thread_id='', author_id='viewer1', author_name='Ama', body='@agent hi', anchor={})
    posted: list[dict] = []
    monkeypatch.setattr(agent_access, 'find_visible_agent', lambda _u, **_kw: _async_val(cli_agent))
    monkeypatch.setattr(comments, 'add', lambda _p, **kw: _async_val(posted.append(kw)))
    await comments._answer(page, comment)
    assert posted == []
    assert calls == []

    # 3. Artifact page bridge _ask fails closed with PageError without invoking the CLI.
    monkeypatch.setattr(meeting_notes, '_agent_llm', lambda _u, _aid: _async_val(cli_agent))
    with pytest.raises(store.PageError):
        await artifact_routes._ask(page, 'u1', 'Summarize this page')
    assert calls == []


async def _async_val(val):
    return val
