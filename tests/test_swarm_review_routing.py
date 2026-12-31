# ruff: noqa: F811  (pytest fixtures imported from test_swarms)
"""Focused tests for automatic swarm review routing, failover, CLI support, and visibility."""
from __future__ import annotations

import json

import pytest

from cognitrix import app_settings
from cognitrix.providers import backup, harness
from cognitrix.providers.base import LLM
from cognitrix.swarms import service
from cognitrix.swarms.models import SwarmRun, SwarmWorker
from cognitrix.tools.utils import HostProcessMode
from tests.test_swarms import AGENTS, BOSS, _agent, _call, _lead, _settle, db, world  # noqa: F401


@pytest.fixture(autouse=True)
def _reset_backup_state():
    backup.reset()
    token = backup.worker_rules.set(None)
    yield
    backup.worker_rules.reset(token)
    backup.reset()


def _set_keys(monkeypatch, *providers: str) -> None:
    from cognitrix.config import settings

    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in providers)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: f'sk-{p}' if p in providers else '')


def test_outside_worker_explicitly_sets_and_resets_worker_rules():
    stale = {'blocked': ['openai'], 'only': []}
    swarm_rules = {'blocked': ['groq', 'openrouter'], 'only': []}
    outer = backup.worker_rules.set(stale)
    try:
        with service._outside_worker():
            assert backup.worker_rules.get() is None
        assert backup.worker_rules.get() == stale

        with service._outside_worker(swarm_rules):
            assert backup.worker_rules.get() == swarm_rules
        assert backup.worker_rules.get() == stale
    finally:
        backup.worker_rules.reset(outer)


async def test_review_enforces_blocked_providers_and_fails_fast_without_touching_blocked(db, world, monkeypatch):
    """Reproduces the swarm a11c261d failure mode: antigravity-cli Reviewer,
    google/anthropic depleted, openai/openrouter/groq blocked. Blocked providers
    must NEVER be called, both allowed providers fail over in one review call,
    and subsequent workers fail fast with 0 calls."""
    _set_keys(monkeypatch, 'google', 'anthropic', 'openai', 'openrouter', 'groq')
    monkeypatch.setattr(harness, 'find_program', lambda _k: None)
    reviewer = _agent('a-rev', 'Reviewer')
    reviewer.llm = LLM(provider='antigravity-cli', model='gemini-4-carbon-high')
    monkeypatch.setitem(AGENTS, reviewer.id, reviewer)
    await service.save_settings('u1', {
        'blocked_providers': ['openrouter', 'ollama', 'bedrock', 'cerebras', 'openai', 'chatgpt', 'groq'],
    })

    called: list[str] = []

    async def fake_ask(llm, system, prompt, failed=None):
        called.append(llm.provider)
        assert backup.active() is True
        if llm.provider == 'google':
            if failed is not None:
                failed.append('Response error: Error code: 402')
            return ''
        if llm.provider == 'anthropic':
            if failed is not None:
                failed.append('Response error: Your credit balance is too low to access the Anthropic API.')
            return ''
        raise AssertionError(f'Blocked provider {llm.provider} must never be called')

    cli_called: list[str] = []

    async def fake_cli(llm, messages, *, timeout=300.0, guard=None, reject_on_error=False):
        assert reject_on_error is True
        cli_called.append(llm.provider)
        return 'PASS'

    monkeypatch.setattr(service, '_ask', fake_ask)
    monkeypatch.setattr(harness, 'background_summarize', fake_cli)

    swarm = SwarmRun(user_id='u1', agent_id=BOSS.id, title='Audit', review=True)
    await swarm.save()
    w1 = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='w1', brief='audit PR')
    w2 = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='w2', brief='audit tests')

    verdict1, notes1 = await service._review(swarm, w1, 'Summary: done')
    assert verdict1 == 'failed'
    assert called == ['google', 'anthropic']
    assert cli_called == []
    assert 'Google' in notes1 and 'Anthropic' in notes1
    assert 'Antigravity CLI' in notes1
    assert 'worker_models' in notes1

    # Second worker immediately afterward: both allowed providers are already cooled down -> 0 calls.
    verdict2, notes2 = await service._review(swarm, w2, 'Summary: done')
    assert verdict2 == 'failed'
    assert called == ['google', 'anthropic']
    assert 'Google is out of credit' in notes2
    assert 'Anthropic is out of credit' in notes2
    assert 'blocked by provider rules' in notes2


async def test_review_multi_candidate_failover_succeeds_in_one_call_and_caches_down_providers(db, world, monkeypatch):
    """Multiple depleted API providers fail over within ONE _review() call
    instead of burning one worker per depleted provider."""
    _set_keys(monkeypatch, 'google', 'anthropic', 'openai', 'openrouter')
    reviewer = _agent('a-rev', 'Reviewer')
    reviewer.llm = LLM(provider='antigravity-cli', model='gemini-4-carbon-high')
    monkeypatch.setitem(AGENTS, reviewer.id, reviewer)

    calls: list[tuple[str, str]] = []

    async def fake_ask(llm, system, prompt, failed=None):
        calls.append((llm.provider, llm.model))
        if llm.provider == 'google':
            failed.append('Response error: Error code: 402')
            return ''
        if llm.provider == 'anthropic':
            failed.append('Response error: Your credit balance is too low to access the Anthropic API.')
            return ''
        if llm.provider == 'openai':
            # Stringified 429 zero-credit error must trip account-wide CREDIT cooldown.
            failed.append('Response error: Error code: 429 - You have no credits remaining')
            return ''
        if llm.provider == 'openrouter':
            return 'PASS'
        return ''

    monkeypatch.setattr(service, '_ask', fake_ask)

    swarm = SwarmRun(user_id='u1', agent_id=BOSS.id, title='Failover', review=True)
    await swarm.save()
    w1 = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='w1', brief='part 1')
    w2 = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='w2', brief='part 2')

    verdict1, notes1 = await service._review(swarm, w1, 'Summary: good')
    assert verdict1 == 'pass' and notes1 == ''
    assert [p for p, _ in calls] == ['google', 'anthropic', 'openai', 'openrouter']
    # OpenAI 429 zero-credit put the entire OpenAI key on CREDIT cooldown (sibling model also down).
    assert backup.known_down(LLM(provider='openai', model='gpt-5.4-mini', api_key='sk-openai')) == backup.CREDIT

    # Second worker skips google/anthropic/openai and goes straight to openrouter.
    calls.clear()
    verdict2, notes2 = await service._review(swarm, w2, 'Summary: good')
    assert verdict2 == 'pass' and notes2 == ''
    assert [p for p, _ in calls] == ['openrouter']


async def test_review_honors_preferred_worker_models_review_when_allowed(db, world, monkeypatch):
    _set_keys(monkeypatch, 'google', 'anthropic', 'openrouter', 'groq')
    reviewer = _agent('a-rev', 'Reviewer')
    reviewer.llm = LLM(provider='antigravity-cli', model='gemini-4-carbon-high')
    monkeypatch.setitem(AGENTS, reviewer.id, reviewer)
    await service.save_settings('u1', {
        'worker_models': {'review': 'anthropic/claude-haiku-5-5'},
        'blocked_providers': ['groq'],
    })

    seen: list[tuple[str, str]] = []

    async def fake_ask(llm, system, prompt, failed=None):
        seen.append((llm.provider, llm.model))
        return 'REVISE\n- Add edge-case test.'

    monkeypatch.setattr(service, '_ask', fake_ask)
    swarm = SwarmRun(user_id='u1', agent_id=BOSS.id, title='Preferred', review=True)
    await swarm.save()
    worker = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='w1', brief='implement feature')

    verdict, notes = await service._review(swarm, worker, 'Summary: done')
    assert verdict == 'revise' and 'Add edge-case test.' in notes
    assert seen == [('anthropic', 'claude-haiku-5-5')]

    # If worker_models['review'] names a blocked provider, it is rejected in favor of allowed providers.
    seen.clear()
    await service.save_settings('u1', {
        'worker_models': {'review': 'groq/openai/gpt-oss-120b'},
        'blocked_providers': ['groq'],
    })
    verdict2, _ = await service._review(swarm, worker, 'Summary: done')
    assert verdict2 == 'revise'
    assert seen and seen[0][0] != 'groq'


async def test_review_preserves_reviewer_credentials_for_same_provider_preferences(db, world, monkeypatch):
    """Same-provider worker_models['review'] reuses Reviewer's LLM on model match,
    copies its agent-specific key/endpoint for another model, and never leaks them cross-provider."""
    _set_keys(monkeypatch, 'openai', 'anthropic')
    # Mark the global OpenAI key depleted while the Reviewer has its own healthy key & endpoint.
    backup.mark_down(LLM(provider='openai', model='gpt-6.2-astra', api_key='sk-openai'), backup.CREDIT)

    reviewer = _agent('a-rev', 'Reviewer')
    reviewer.llm = LLM(
        provider='openai',
        model='gpt-6.2-astra',
        api_key='sk-reviewer-private',
        base_url='https://reviewer-gateway.example/v1',
    )
    monkeypatch.setitem(AGENTS, reviewer.id, reviewer)

    seen_llms: list[LLM] = []

    async def fake_ask(llm, system, prompt, failed=None):
        seen_llms.append(llm)
        return 'PASS'

    monkeypatch.setattr(service, '_ask', fake_ask)
    swarm = SwarmRun(user_id='u1', agent_id=BOSS.id, title='Cred Preservation', review=True)
    await swarm.save()
    worker = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='w1', brief='verify credentials')

    # 1. Same provider + same model: reuses reviewer.llm directly despite depleted global OpenAI key.
    await service.save_settings('u1', {'worker_models': {'review': 'openai/gpt-6.2-astra'}})
    verdict1, notes1 = await service._review(swarm, worker, 'Summary: done')
    assert verdict1 == 'pass' and notes1 == ''
    assert len(seen_llms) == 1
    assert seen_llms[0] is reviewer.llm
    assert seen_llms[0].api_key == 'sk-reviewer-private'
    assert seen_llms[0].base_url == 'https://reviewer-gateway.example/v1'

    # 2. Same provider + different model (with no global keys at all): copies key & endpoint without mutating Reviewer.
    seen_llms.clear()
    _set_keys(monkeypatch)
    await service.save_settings('u1', {'worker_models': {'review': 'openai/gpt-5.4-mini'}})
    verdict2, notes2 = await service._review(swarm, worker, 'Summary: done')
    assert verdict2 == 'pass' and notes2 == ''
    assert len(seen_llms) == 1
    assert seen_llms[0] is not reviewer.llm
    assert (seen_llms[0].provider, seen_llms[0].model) == ('openai', 'gpt-5.4-mini')
    assert seen_llms[0].api_key == 'sk-reviewer-private'
    assert seen_llms[0].base_url == 'https://reviewer-gateway.example/v1'
    assert reviewer.llm.model == 'gpt-6.2-astra'

    # 3. Cross-provider preference: uses global Anthropic credentials, never Reviewer's OpenAI key/endpoint.
    seen_llms.clear()
    _set_keys(monkeypatch, 'anthropic')
    await service.save_settings('u1', {'worker_models': {'review': 'anthropic/claude-haiku-5-5'}})
    verdict3, notes3 = await service._review(swarm, worker, 'Summary: done')
    assert verdict3 == 'pass' and notes3 == ''
    assert len(seen_llms) == 1
    assert (seen_llms[0].provider, seen_llms[0].model) == ('anthropic', 'claude-haiku-5-5')
    assert seen_llms[0].api_key == 'sk-anthropic'
    assert seen_llms[0].base_url != 'https://reviewer-gateway.example/v1'


@pytest.mark.parametrize('cli_provider', ['claude-code', 'opencode'])
async def test_review_falls_back_to_tool_free_headless_cli_when_no_api_available(db, world, monkeypatch, cli_provider):
    _set_keys(monkeypatch)  # zero API keys
    monkeypatch.setattr(harness, 'find_program', lambda k: f'/fake/{k}')
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    reviewer = _agent('a-rev', 'Reviewer')
    reviewer.llm = LLM(provider=cli_provider, model='claude-sonnet-5-5')
    monkeypatch.setitem(AGENTS, reviewer.id, reviewer)

    cli_calls: list[tuple[str, list[dict], str | None]] = []

    async def fake_cli(llm, messages, *, timeout=300.0, guard=None, reject_on_error=False):
        assert reject_on_error is True
        cli_calls.append((llm.provider, messages, guard))
        return 'REVISE\n- Missing citation.'

    monkeypatch.setattr(harness, 'background_summarize', fake_cli)

    swarm = SwarmRun(user_id='u1', agent_id=BOSS.id, title='CLI Review', review=True)
    await swarm.save()
    worker = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='w1', brief='cite sources')

    verdict, notes = await service._review(swarm, worker, 'Summary: claim without source')
    assert verdict == 'revise' and 'Missing citation.' in notes
    assert len(cli_calls) == 1 and cli_calls[0][0] == cli_provider
    assert any('cite sources' in m['content'] for m in cli_calls[0][1])
    assert not any('do not write a summary' in m['content'].lower() for m in cli_calls[0][1])
    review_guard = cli_calls[0][2]
    assert review_guard is not None
    assert 'Do not call any tools' in review_guard
    assert 'PASS' in review_guard and 'REVISE' in review_guard
    assert 'summary' not in review_guard.lower()

    # Respects provider_rules: when admin_providers excludes the CLI, it must NOT run.
    cli_calls.clear()
    await service.save_settings('u1', {'admin_providers': ['google']}, admin=True)
    verdict_blocked, notes_blocked = await service._review(swarm, worker, 'Summary: claim')
    assert verdict_blocked == 'failed' and cli_calls == []
    assert 'blocked by provider rules' in notes_blocked


async def test_review_falls_back_to_leads_tool_free_cli_and_bare_cli_preference(db, world, monkeypatch):
    """When Reviewer is on an unsupported CLI (antigravity-cli) and no API keys exist,
    a tool-free CLI on the lead (or named bare in worker_models['review']) can run the review."""
    from cognitrix.tools.swarm import spawn_workers

    _set_keys(monkeypatch)
    monkeypatch.setattr(harness, 'find_program', lambda k: f'/fake/{k}')
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    reviewer = _agent('a-rev', 'Reviewer')
    reviewer.llm = LLM(provider='antigravity-cli', model='gemini-4-carbon-high')
    lead_agent = _agent('a-cli-lead', 'Lead')
    lead_agent.llm = LLM(provider='claude-code', model='claude-sonnet-5-5')
    monkeypatch.setitem(AGENTS, reviewer.id, reviewer)
    monkeypatch.setitem(AGENTS, lead_agent.id, lead_agent)

    cli_providers: list[str] = []
    cli_guards: list[str | None] = []

    async def fake_cli(llm, messages, *, timeout=300.0, guard=None, reject_on_error=False):
        assert reject_on_error is True
        cli_providers.append(llm.provider)
        cli_guards.append(guard)
        return 'PASS'

    monkeypatch.setattr(harness, 'background_summarize', fake_cli)

    # Preflight sees the lead's tool-free CLI, so no warning is emitted.
    assert await service.review_preflight_warning('u1', lead_agent) == ''

    swarm = SwarmRun(user_id='u1', agent_id=lead_agent.id, title='Lead CLI Fallback', review=True)
    await swarm.save()
    worker = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='w1', brief='verify')
    verdict, notes = await service._review(swarm, worker, 'Summary: verified')
    assert verdict == 'pass' and notes == ''
    assert cli_providers == ['claude-code']
    assert len(cli_guards) == 1 and cli_guards[0] is not None
    assert 'PASS' in cli_guards[0] and 'REVISE' in cli_guards[0]
    assert 'summary' not in cli_guards[0].lower()

    # Bare CLI harness name in worker_models['review'] is parsed as a CLI target, not a model on antigravity-cli.
    cli_providers.clear()
    cli_guards.clear()
    await service.save_settings('u1', {'worker_models': {'review': 'opencode'}})
    verdict2, notes2 = await service._review(swarm, worker, 'Summary: verified')
    assert verdict2 == 'pass' and notes2 == ''
    assert cli_providers == ['opencode']
    assert len(cli_guards) == 1 and cli_guards[0] is not None
    assert 'PASS' in cli_guards[0] and 'REVISE' in cli_guards[0]
    assert 'summary' not in cli_guards[0].lower()

    # Also verify spawn_workers preflight produces no warning when a tool-free CLI preference is set.
    from dataclasses import replace

    from cognitrix.tools.utils import current_execution_context, set_execution_context

    await _lead()
    set_execution_context(replace(current_execution_context(), host_process_mode=HostProcessMode.TRUSTED_LOCAL))
    outcome = await _call(spawn_workers, title='Bare CLI Pref', review=True, workers=[{'name': 'w2', 'brief': 'check'}])
    assert outcome.status == 'success'
    assert 'Warning: automatic review is enabled' not in outcome.text
    await _settle()


async def test_spawn_workers_review_preflight_warns_when_no_usable_reviewer(db, world, monkeypatch):
    from cognitrix.tools.swarm import spawn_workers

    _set_keys(monkeypatch, 'groq')
    monkeypatch.setattr(harness, 'find_program', lambda _k: None)
    reviewer = _agent('a-rev', 'Reviewer')
    reviewer.llm = LLM(provider='antigravity-cli', model='gemini-4-carbon-high')
    monkeypatch.setitem(AGENTS, reviewer.id, reviewer)
    await service.save_settings('u1', {'blocked_providers': ['groq']})

    await _lead()
    outcome = await _call(spawn_workers, title='Preflight', review=True, workers=[{'name': 'w1', 'brief': 'check'}])
    assert outcome.status == 'success'
    assert 'Warning: automatic review is enabled, but no usable reviewer is available right now.' in outcome.text
    assert 'Antigravity CLI' in outcome.text
    await _settle()

    # No warning when a healthy allowed API reviewer exists.
    _set_keys(monkeypatch, 'google', 'groq')
    outcome_ok = await _call(spawn_workers, title='Preflight OK', review=True, workers=[{'name': 'w2', 'brief': 'check'}])
    assert outcome_ok.status == 'success'
    assert 'Warning: automatic review is enabled' not in outcome_ok.text
    await _settle()


def test_review_verdicts_and_notes_surface_in_board_public_worker_and_artifact_markdown():
    from cognitrix.artifact_pages.guidance import _swarm_markdown

    swarm = SwarmRun(user_id='u1', title='Release Audit', review=True)
    w_fail = SwarmWorker(
        swarm_id=str(swarm.id), user_id='u1', name='w-fail', role='Coder', status='done', position=1,
        brief='check api', summary='Found 2 bugs.',
        review={'verdict': 'failed', 'notes': 'The review could not run: Google is out of credit.', 'rounds': 1},
    )
    w_revise = SwarmWorker(
        swarm_id=str(swarm.id), user_id='u1', name='w-revise', role='Tester', status='done', position=2,
        brief='check tests', summary='Ran tests.',
        review={'verdict': 'revise', 'notes': 'Missing edge case.', 'rounds': 2},
    )
    w_pass = SwarmWorker(
        swarm_id=str(swarm.id), user_id='u1', name='w-pass', role='Reviewer', status='done', position=3,
        brief='check docs', summary='Docs look good.',
        review={'verdict': 'pass', 'notes': '', 'rounds': 1},
    )

    board = service.board_text(swarm, [w_fail, w_revise, w_pass])
    assert 'review failed: The review could not run: Google is out of credit.' in board
    assert 'review: revise (Missing edge case.)' in board
    assert 'reviewed: pass' in board

    pub_fail = service.public_worker(w_fail)
    assert pub_fail['review'] == 'failed'
    assert pub_fail['review_notes'] == 'The review could not run: Google is out of credit.'
    assert service.public_worker(w_pass)['review_notes'] == ''

    md = _swarm_markdown(swarm, [w_fail, w_revise, w_pass])
    assert '_Review failed: The review could not run: Google is out of credit._' in md
    assert '_Review requested revisions: Missing edge case._' in md
    # Passed worker does not emit a warning line.
    assert '## w-pass (Reviewer)\nDocs look good.' in md


def test_background_summary_stdin_default_and_custom_guard():
    """Default guard keeps compaction summary wording; custom guard replaces it."""
    messages = [
        {'role': 'system', 'content': 'Follow the instructions.'},
        {'role': 'user', 'content': 'Payload text.'},
    ]

    default_stdin = harness._background_summary_stdin(messages)
    assert 'Do not call any tools, read or modify any files, or run any commands.' in default_stdin
    assert 'output only the summary' in default_stdin
    assert 'Follow the instructions.' in default_stdin
    assert 'Payload text.' in default_stdin

    custom_guard = (
        'Do not call any tools, read or modify any files, or run any commands. '
        'Rely only on the text provided below and reply strictly in the requested PASS / REVISE format.'
    )
    custom_stdin = harness._background_summary_stdin(messages, guard=custom_guard)
    assert custom_guard in custom_stdin
    assert 'Follow the instructions.' in custom_stdin
    assert 'Payload text.' in custom_stdin
    assert 'output only the summary' not in custom_stdin


@pytest.mark.parametrize(
    'cli_provider,event_payload',
    [
        (
            'claude-code',
            {'type': 'result', 'subtype': 'success', 'result': 'REVISE\n- Missing rollback step.'},
        ),
        (
            'opencode',
            {'type': 'text', 'sessionID': 'tmp-review', 'part': {'text': 'REVISE\n- Missing rollback step.'}},
        ),
    ],
)
async def test_review_headless_cli_sends_review_neutral_stdin(
    db, world, monkeypatch, cli_provider, event_payload,
):
    """End-to-end headless CLI review sends a tool-free PASS/REVISE prompt on stdin
    without the contradictory compaction summary guard."""
    _set_keys(monkeypatch)
    monkeypatch.setattr(harness, 'find_program', lambda k: f'/fake/{k}')
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr(
        harness,
        'can_background_summarize',
        lambda provider: (True, f'/fake/{provider}') if provider == cli_provider else (False, 'unsupported'),
    )

    reviewer = _agent('a-rev', 'Reviewer')
    reviewer.llm = LLM(provider=cli_provider, model='claude-sonnet-5-5')
    monkeypatch.setitem(AGENTS, reviewer.id, reviewer)

    captured_stdin: list[str] = []

    class _FakeProc:
        stderr_lines: list[str] = []
        detached: bool = False

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def fake_spawn(argv, stdin_text, cwd, env_extra, loop, queue, *, keep_open=False):
        captured_stdin.append(stdin_text or '')
        queue.put_nowait(json.dumps(event_payload) + '\n')
        queue.put_nowait(None)
        return _FakeProc()

    monkeypatch.setattr(harness, '_spawn', fake_spawn)

    swarm = SwarmRun(user_id='u1', agent_id=BOSS.id, title='Headless Stdin Check', review=True)
    await swarm.save()
    worker = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='w1', brief='write migration with rollback')

    verdict, notes = await service._review(swarm, worker, 'Added up migration only.')
    assert verdict == 'revise'
    assert 'Missing rollback step.' in notes
    assert len(captured_stdin) == 1
    stdin_text = captured_stdin[0]
    assert 'Do not call any tools, read or modify any files, or run any commands.' in stdin_text
    assert 'PASS' in stdin_text and 'REVISE' in stdin_text
    assert 'write migration with rollback' in stdin_text
    assert 'Added up migration only.' in stdin_text
    assert 'output only the summary' not in stdin_text.lower()
    assert 'do not write a summary' not in stdin_text.lower()


async def test_review_uses_api_reviewers_configured_ollama_backup_and_respects_rules(db, world, monkeypatch):
    """An API Reviewer configured with backup_provider='ollama' falls back to Ollama
    when OpenAI is depleted (with zero other API keys), and obeys blocked/only rules."""
    _set_keys(monkeypatch)  # zero global API keys
    reviewer = _agent('a-rev', 'Reviewer')
    reviewer.llm = LLM(
        provider='openai',
        model='gpt-6.2-astra',
        api_key='sk-reviewer-openai',
        base_url='https://reviewer-gateway.example/v1',
        backup_provider='ollama',
        backup_model='llama3.2',
    )
    monkeypatch.setitem(AGENTS, reviewer.id, reviewer)

    seen_llms: list[LLM] = []

    async def fake_ask(llm, system, prompt, failed=None):
        seen_llms.append(llm)
        assert backup.active() is True
        if llm.provider == 'openai':
            if failed is not None:
                failed.append('Response error: Error code: 429 - insufficient_quota')
            return ''
        if llm.provider == 'ollama':
            return 'PASS'
        raise AssertionError(f'Unexpected provider {llm.provider}')

    monkeypatch.setattr(service, '_ask', fake_ask)

    swarm = SwarmRun(user_id='u1', agent_id=BOSS.id, title='Ollama Backup', review=True)
    await swarm.save()
    w1 = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='w1', brief='check code')
    w2 = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='w2', brief='check tests')

    verdict1, notes1 = await service._review(swarm, w1, 'Summary: done')
    assert verdict1 == 'pass' and notes1 == ''
    assert [(llm.provider, llm.model) for llm in seen_llms] == [
        ('openai', 'gpt-6.2-astra'),
        ('ollama', 'llama3.2'),
    ]
    assert seen_llms[1].api_key != 'sk-reviewer-openai'
    assert seen_llms[1].base_url != 'https://reviewer-gateway.example/v1'

    # Second worker skips the cooled-down OpenAI key and goes directly to Ollama.
    seen_llms.clear()
    verdict2, notes2 = await service._review(swarm, w2, 'Summary: done')
    assert verdict2 == 'pass' and notes2 == ''
    assert [(llm.provider, llm.model) for llm in seen_llms] == [('ollama', 'llama3.2')]

    # When Ollama is blocked by user rules, _review must not call it and reports why.
    seen_llms.clear()
    await service.save_settings('u1', {'blocked_providers': ['ollama']})
    verdict_blocked, notes_blocked = await service._review(swarm, w2, 'Summary: done')
    assert verdict_blocked == 'failed'
    assert seen_llms == []
    assert 'OpenAI is out of credit' in notes_blocked
    assert 'Ollama' in notes_blocked and 'blocked by provider rules' in notes_blocked

    # When admin_providers ('only') excludes Ollama, _review also refuses to call it.
    seen_llms.clear()
    await service.save_settings('u1', {'blocked_providers': []})
    await service.save_settings('u1', {'admin_providers': ['openai']}, admin=True)
    verdict_only, notes_only = await service._review(swarm, w2, 'Summary: done')
    assert verdict_only == 'failed'
    assert seen_llms == []
    assert 'OpenAI is out of credit' in notes_only
    assert 'Ollama' in notes_only and 'blocked by provider rules' in notes_only


async def test_review_prioritizes_agent_backup_over_global_and_auto_order(db, world, monkeypatch):
    _set_keys(monkeypatch, 'openai', 'anthropic', 'google', 'groq')
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'google:gemini-3.6-flash')
    try:
        reviewer = _agent('a-rev', 'Reviewer')
        reviewer.llm = LLM(
            provider='openai',
            model='gpt-6.2-astra',
            api_key='sk-openai',
            backup_provider='groq',
            backup_model='openai/gpt-oss-20b',
        )
        monkeypatch.setitem(AGENTS, reviewer.id, reviewer)

        calls: list[tuple[str, str]] = []

        async def fake_ask(llm, system, prompt, failed=None):
            calls.append((llm.provider, llm.model))
            if llm.provider in ('openai', 'groq'):
                if failed is not None:
                    failed.append('Response error: Error code: 402')
                return ''
            if llm.provider == 'google':
                return 'PASS'
            raise AssertionError(f'Should have succeeded on google before reaching {llm.provider}')

        monkeypatch.setattr(service, '_ask', fake_ask)

        swarm = SwarmRun(user_id='u1', agent_id=BOSS.id, title='Backup Priority', review=True)
        await swarm.save()
        worker = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='w1', brief='check priority')

        verdict, notes = await service._review(swarm, worker, 'Summary: done')
        assert verdict == 'pass' and notes == ''
        assert calls == [
            ('openai', 'gpt-6.2-astra'),
            ('groq', 'openai/gpt-oss-20b'),
            ('google', 'gemini-3.6-flash'),
        ]
    finally:
        app_settings.override('COGNITRIX_BACKUP_MODEL', None)


async def test_review_same_provider_backup_model_preserves_agent_credentials(db, world, monkeypatch):
    """A same-provider backup_model on an API Reviewer with agent-specific credentials
    (and zero global keys) is tried on model-scoped failure with the Reviewer's key/endpoint."""
    _set_keys(monkeypatch)  # zero global API keys
    reviewer = _agent('a-rev', 'Reviewer')
    reviewer.llm = LLM(
        provider='openai',
        model='gpt-6.2-astra',
        api_key='sk-reviewer-private',
        base_url='https://reviewer-gateway.example/v1',
        backup_provider='openai',
        backup_model='gpt-5.4-mini',
    )
    monkeypatch.setitem(AGENTS, reviewer.id, reviewer)

    seen_llms: list[LLM] = []

    async def fake_ask(llm, system, prompt, failed=None):
        seen_llms.append(llm)
        if llm.model == 'gpt-6.2-astra':
            if failed is not None:
                failed.append('Response error: Error code: 429 - Rate limit reached for model')
            return ''
        if llm.model == 'gpt-5.4-mini':
            return 'PASS'
        raise AssertionError(f'Unexpected candidate {llm.provider}:{llm.model}')

    monkeypatch.setattr(service, '_ask', fake_ask)

    swarm = SwarmRun(user_id='u1', agent_id=BOSS.id, title='Same Provider Backup', review=True)
    await swarm.save()
    worker = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='w1', brief='check creds')

    verdict, notes = await service._review(swarm, worker, 'Summary: done')
    assert verdict == 'pass' and notes == ''
    assert [(llm.provider, llm.model) for llm in seen_llms] == [
        ('openai', 'gpt-6.2-astra'),
        ('openai', 'gpt-5.4-mini'),
    ]
    assert seen_llms[0] is reviewer.llm
    assert seen_llms[1] is not reviewer.llm
    assert seen_llms[1].api_key == 'sk-reviewer-private'
    assert seen_llms[1].base_url == 'https://reviewer-gateway.example/v1'
    assert reviewer.llm.model == 'gpt-6.2-astra'


async def test_review_backup_provider_none_disables_automatic_fallback(db, world, monkeypatch):
    """backup_provider='none' on an API Reviewer disables automatic step-3 fallbacks,
    while still permitting an explicit worker_models['review'] preference."""
    _set_keys(monkeypatch, 'openai', 'anthropic', 'google')
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-haiku-5-5')
    try:
        reviewer = _agent('a-rev', 'Reviewer')
        reviewer.llm = LLM(
            provider='openai',
            model='gpt-6.2-astra',
            api_key='sk-openai',
            backup_provider='none',
        )
        monkeypatch.setitem(AGENTS, reviewer.id, reviewer)

        calls: list[tuple[str, str]] = []

        async def fake_ask(llm, system, prompt, failed=None):
            calls.append((llm.provider, llm.model))
            if llm.provider == 'openai':
                if failed is not None:
                    failed.append('Response error: Error code: 429 - insufficient_quota')
                return ''
            return 'PASS'

        monkeypatch.setattr(service, '_ask', fake_ask)

        swarm = SwarmRun(user_id='u1', agent_id=BOSS.id, title='No Auto Backup', review=True)
        await swarm.save()
        worker = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='w1', brief='check no backup')

        verdict, notes = await service._review(swarm, worker, 'Summary: done')
        assert verdict == 'failed'
        assert calls == [('openai', 'gpt-6.2-astra')]
        assert 'OpenAI is out of credit' in notes

        # Explicit worker_models['review'] preference still runs even when backup_provider='none'.
        calls.clear()
        await service.save_settings('u1', {'worker_models': {'review': 'google/gemini-3.6-flash'}})
        verdict_pref, notes_pref = await service._review(swarm, worker, 'Summary: done')
        assert verdict_pref == 'pass' and notes_pref == ''
        assert calls == [('google', 'gemini-3.6-flash')]
    finally:
        app_settings.override('COGNITRIX_BACKUP_MODEL', None)


async def test_review_honors_global_backup_toggle_off_for_api_reviewer(db, world, monkeypatch):
    """When COGNITRIX_BACKUP_ON=0, an API Reviewer failure returns 'failed' without calling
    backup_provider, COGNITRIX_BACKUP_MODEL, AUTO_ORDER, or a CLI lead, while still honoring
    explicit worker_models['review'] preferences."""
    _set_keys(monkeypatch, 'openai', 'anthropic', 'google', 'groq')
    monkeypatch.setattr(harness, 'find_program', lambda k: f'/fake/{k}')
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    app_settings.override('COGNITRIX_BACKUP_ON', '0')
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-haiku-5-5')
    try:
        lead_agent = _agent('a-cli-lead-toggle', 'Lead')
        lead_agent.llm = LLM(provider='claude-code', model='claude-sonnet-5-5')
        reviewer = _agent('a-rev', 'Reviewer')
        reviewer.llm = LLM(
            provider='openai',
            model='gpt-6.2-astra',
            api_key='sk-openai',
            backup_provider='groq',
            backup_model='openai/gpt-oss-20b',
        )
        monkeypatch.setitem(AGENTS, lead_agent.id, lead_agent)
        monkeypatch.setitem(AGENTS, reviewer.id, reviewer)

        api_calls: list[tuple[str, str]] = []
        cli_calls: list[str] = []

        async def fake_ask(llm, system, prompt, failed=None):
            api_calls.append((llm.provider, llm.model))
            if llm.provider == 'openai':
                if failed is not None:
                    failed.append('Response error: Error code: 429 - insufficient_quota')
                return ''
            return 'PASS'

        async def fake_cli(llm, messages, *, timeout=300.0, guard=None, reject_on_error=False):
            assert reject_on_error is True
            cli_calls.append(llm.provider)
            return 'PASS'

        monkeypatch.setattr(service, '_ask', fake_ask)
        monkeypatch.setattr(harness, 'background_summarize', fake_cli)

        swarm = SwarmRun(user_id='u1', agent_id=lead_agent.id, title='Global Backup Off', review=True)
        await swarm.save()
        worker = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='w1', brief='check backup toggle')

        verdict, notes = await service._review(swarm, worker, 'Summary: done')
        assert verdict == 'failed'
        assert api_calls == [('openai', 'gpt-6.2-astra')]
        assert cli_calls == []
        assert 'OpenAI is out of credit' in notes

        # Explicit API worker_models['review'] is still honored when COGNITRIX_BACKUP_ON=0.
        api_calls.clear()
        await service.save_settings('u1', {'worker_models': {'review': 'google/gemini-3.6-flash'}})
        verdict_pref, notes_pref = await service._review(swarm, worker, 'Summary: done')
        assert verdict_pref == 'pass' and notes_pref == ''
        assert api_calls == [('google', 'gemini-3.6-flash')]
        assert cli_calls == []

        # Explicit CLI worker_models['review'] is still honored when COGNITRIX_BACKUP_ON=0.
        api_calls.clear()
        await service.save_settings('u1', {'worker_models': {'review': 'opencode'}})
        verdict_cli_pref, notes_cli_pref = await service._review(swarm, worker, 'Summary: done')
        assert verdict_cli_pref == 'pass' and notes_cli_pref == ''
        assert cli_calls == ['opencode']
        assert api_calls == []

        # With COGNITRIX_BACKUP_ON=1, backup_provider='none' also blocks fallback to the CLI lead.
        app_settings.override('COGNITRIX_BACKUP_ON', '1')
        backup.reset()
        api_calls.clear()
        cli_calls.clear()
        await service.save_settings('u1', {'worker_models': {}})
        reviewer.llm = LLM(
            provider='openai',
            model='gpt-6.2-astra',
            api_key='sk-openai',
            backup_provider='none',
        )
        verdict_none, notes_none = await service._review(swarm, worker, 'Summary: done')
        assert verdict_none == 'failed'
        assert api_calls == [('openai', 'gpt-6.2-astra')]
        assert cli_calls == []
        assert 'OpenAI is out of credit' in notes_none
    finally:
        app_settings.override('COGNITRIX_BACKUP_ON', None)
        app_settings.override('COGNITRIX_BACKUP_MODEL', None)


@pytest.mark.parametrize(
    'events,exit_code',
    [
        (
            [
                {'type': 'text', 'sessionID': 'tmp-r', 'part': {'text': 'I will check the result against the brief'}},
                {'type': 'error', 'sessionID': 'tmp-r', 'error': {'data': {'message': 'stream aborted'}}},
            ],
            0,
        ),
        (
            [
                {'type': 'text', 'sessionID': 'tmp-r', 'part': {'text': 'PASS'}},
            ],
            1,
        ),
    ],
)
async def test_review_rejects_opencode_partial_output_on_error_or_nonzero_exit(
    db, world, monkeypatch, events, exit_code,
):
    """Interrupted OpenCode output (error event or non-zero exit) is discarded via
    reject_on_error=True so _review() fails over to API when preferred or returns
    'failed' when no API candidate is available (never 'pass')."""
    monkeypatch.setattr(harness, 'find_program', lambda k: f'/fake/{k}')
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr(
        harness,
        'can_background_summarize',
        lambda provider: (True, f'/fake/{provider}') if provider == 'opencode' else (False, 'unsupported'),
    )

    class _FakeProc:
        stderr_lines: list[str] = ['opencode aborted']
        detached: bool = False

        def poll(self) -> int:
            return exit_code

        def wait(self, timeout: float | None = None) -> int:
            return exit_code

    def fake_spawn(argv, stdin_text, cwd, env_extra, loop, queue, *, keep_open=False):
        for ev in events:
            queue.put_nowait(json.dumps(ev) + '\n')
        queue.put_nowait(None)
        return _FakeProc()

    monkeypatch.setattr(harness, '_spawn', fake_spawn)

    reviewer = _agent('a-rev', 'Reviewer')
    reviewer.llm = LLM(provider='opencode', model='anthropic/claude-sonnet-5-5')
    monkeypatch.setitem(AGENTS, reviewer.id, reviewer)

    swarm = SwarmRun(user_id='u1', agent_id=BOSS.id, title='OpenCode Partial Failure', review=True)
    await swarm.save()
    worker = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='w1', brief='audit output')

    # 1. With no API keys, interrupted OpenCode output must fail (never silently pass).
    _set_keys(monkeypatch)
    verdict_no_api, notes_no_api = await service._review(swarm, worker, 'Summary: done')
    assert verdict_no_api == 'failed'
    assert 'OpenCode' in notes_no_api

    # 2. When OpenCode is preferred and an API candidate is available, _review() fails over to API.
    _set_keys(monkeypatch, 'anthropic')
    await service.save_settings('u1', {'worker_models': {'review': 'opencode'}})
    api_calls: list[str] = []

    async def fake_ask(llm, system, prompt, failed=None):
        api_calls.append(llm.provider)
        return 'REVISE\n- Missing validation.'

    monkeypatch.setattr(service, '_ask', fake_ask)
    verdict_failover, notes_failover = await service._review(swarm, worker, 'Summary: done')
    assert verdict_failover == 'revise'
    assert 'Missing validation.' in notes_failover
    assert api_calls == ['anthropic']


async def test_review_rejects_non_verdict_cli_output_and_accepts_valid_verdicts(db, world, monkeypatch):
    """_ask_cli_review() rejects non-verdict CLI output so it fails over to API or returns
    'failed' (never 'pass'), while still accepting PASS, **PASS**, `PASS`, and REVISE verdicts."""
    monkeypatch.setattr(harness, 'find_program', lambda k: f'/fake/{k}')
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    reviewer = _agent('a-rev', 'Reviewer')
    reviewer.llm = LLM(provider='opencode', model='anthropic/claude-sonnet-5-5')
    monkeypatch.setitem(AGENTS, reviewer.id, reviewer)

    swarm = SwarmRun(user_id='u1', agent_id=BOSS.id, title='CLI Verdict Validation', review=True)
    await swarm.save()
    worker = SwarmWorker(swarm_id=str(swarm.id), user_id='u1', name='w1', brief='verify output')

    reply_box = {'text': 'I will check the result against the brief'}
    reject_flags: list[bool] = []

    async def fake_cli(llm, messages, *, timeout=300.0, guard=None, reject_on_error=False):
        reject_flags.append(reject_on_error)
        return reply_box['text']

    monkeypatch.setattr(harness, 'background_summarize', fake_cli)

    # 1. Non-verdict CLI output with no API available -> 'failed' (never 'pass').
    _set_keys(monkeypatch)
    verdict_bad, notes_bad = await service._review(swarm, worker, 'Summary: done')
    assert verdict_bad == 'failed'
    assert 'incomplete or invalid review output' in notes_bad
    assert reject_flags == [True]

    # Think-only CLI output yields empty cleaned text -> 'failed' (never 'pass').
    reply_box['text'] = '<think>Only internal thoughts, no verdict</think>'
    verdict_think_only, notes_think_only = await service._review(swarm, worker, 'Summary: done')
    assert verdict_think_only == 'failed'
    assert 'gave no answer' in notes_think_only

    # Non-verdict word sharing prefix ("PASSED ...") must not match PASS verdict regex.
    reply_box['text'] = 'PASSED the initial sniff check, still reading...'
    verdict_prefix, notes_prefix = await service._review(swarm, worker, 'Summary: done')
    assert verdict_prefix == 'failed'
    assert 'incomplete or invalid review output' in notes_prefix

    # 2. Non-verdict CLI output when CLI was preferred -> fails over to API candidate.
    reply_box['text'] = 'I will check the result against the brief'
    _set_keys(monkeypatch, 'anthropic')
    await service.save_settings('u1', {'worker_models': {'review': 'opencode'}})
    api_calls: list[str] = []

    async def fake_ask(llm, system, prompt, failed=None):
        api_calls.append(llm.provider)
        return 'REVISE\n- Add regression test.'

    monkeypatch.setattr(service, '_ask', fake_ask)
    verdict_failover, notes_failover = await service._review(swarm, worker, 'Summary: done')
    assert verdict_failover == 'revise'
    assert 'Add regression test.' in notes_failover
    assert api_calls == ['anthropic']

    # 3. Valid PASS / REVISE formats are still accepted without falling back to API.
    _set_keys(monkeypatch)
    await service.save_settings('u1', {'worker_models': {}})
    for raw_text, expected_verdict, expected_notes in (
        ('PASS', 'pass', ''),
        ('**PASS**', 'pass', ''),
        ('`PASS`', 'pass', ''),
        ('<think>checking carefully</think>\nPASS', 'pass', ''),
        ('REVISE\n- fix X', 'revise', '- fix X'),
        ('**REVISE**\n- fix Y', 'revise', '- fix Y'),
        ('`REVISE`\n- fix Z', 'revise', '- fix Z'),
    ):
        reply_box['text'] = raw_text
        verdict_ok, notes_ok = await service._review(swarm, worker, 'Summary: done')
        assert verdict_ok == expected_verdict, f'Failed for {raw_text!r}'
        assert notes_ok == expected_notes, f'Unexpected notes for {raw_text!r}'
    assert reject_flags and all(reject_flags)
