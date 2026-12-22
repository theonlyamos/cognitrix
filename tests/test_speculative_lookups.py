"""Tests for Part 1 #12: speculative read-only memory and knowledge lookups."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from cognitrix import app_settings
from cognitrix.common import timing_log
from cognitrix.memory import saved as memory_saved
from cognitrix.memory import speculative
from cognitrix.memory.speculative import (
    DEFAULT_KNOWLEDGE_LIMIT,
    KIND_KNOWLEDGE,
    KIND_MEMORY,
    VOICE_WARM_MAX_ENTRIES,
    SpeculativeLookupCache,
    active_speculative_cache,
    consume_active,
    has_negation,
    invalidate_active,
    is_enabled,
    jaccard_overlap,
    negation_tokens,
    normalize_query,
    pop_voice_warm,
    query_tokens,
    readonly_memory_search,
    should_speculate,
    stash_voice_warm,
)
from cognitrix.models import Agent
from cognitrix.models.tool import Tool
from cognitrix.providers.base import LLM
from cognitrix.sessions.base import Session
from cognitrix.utils.llm_response import LLMResponse


@pytest.fixture(autouse=True)
def _reset_speculative_setting():
    app_settings.override('COGNITRIX_SPECULATIVE_LOOKUPS', None)
    yield
    app_settings.override('COGNITRIX_SPECULATIVE_LOOKUPS', None)


def _llm() -> LLM:
    return LLM(provider='openai', base_url='http://example.invalid/v1', api_key='sk-test', model='gpt-test')


# ---------------------------------------------------------------- heuristic gate & matching


@pytest.mark.parametrize(
    'text',
    [
        '',
        '   ',
        'hi',
        'Hi!',
        'hello',
        'hey there',
        'ok',
        'okay.',
        'k',
        'thanks',
        'Thank you!',
        'thx',
        'ok thanks',
        'yes',
        'no',
        'got it',
        'sounds good!',
        'good morning',
        '/clear',
        '42',
    ],
)
def test_should_speculate_skips_trivial_messages(text):
    assert should_speculate(text) == set()


@pytest.mark.parametrize(
    'text',
    [
        'What did we decide about the Postgres migration?',
        'Check our onboarding guide for PTO policy',
        'Tell me about project Phoenix deployment steps',
        'Remember my preferred deployment region?',
    ],
)
def test_should_speculate_returns_read_only_kinds_for_substantive_queries(text):
    kinds = should_speculate(text)
    assert kinds == {KIND_MEMORY, KIND_KNOWLEDGE}


def test_normalize_and_jaccard_overlap():
    assert normalize_query('  What is Q3 Revenue?!  ') == 'what is q3 revenue'
    assert jaccard_overlap('project alpha deployment timeline notes', 'project alpha deployment timeline') == pytest.approx(0.8)
    assert jaccard_overlap('project alpha deployment timeline', 'project alpha deployment schedule') == pytest.approx(0.6)
    assert jaccard_overlap('', 'anything') == 0.0


# ---------------------------------------------------------------- cache behavior


@pytest.mark.asyncio
async def test_cache_rejects_non_read_only_kinds():
    cache = SpeculativeLookupCache()
    with pytest.raises(ValueError, match='read-only'):
        cache.start('write_file', 'notes.txt', lambda: asyncio.sleep(0))
    with pytest.raises(ValueError, match='read-only'):
        cache.start('delete_task', 'task 1', lambda: asyncio.sleep(0))
    assert await cache.cancel_all() == {'started': 0, 'hits': 0, 'cancelled': 0}


@pytest.mark.asyncio
async def test_cache_exact_and_jaccard_hits_and_misses():
    cache = SpeculativeLookupCache()
    calls = 0

    async def fetch_mem():
        nonlocal calls
        calls += 1
        return ['prefers dark mode']

    async def fetch_kb():
        return [{'name': 'Handbook', 'text': '20 days PTO'}]

    assert cache.start(KIND_MEMORY, 'Project Alpha deployment timeline notes', fetch_mem) is True
    # Duplicate normalized query is deduped.
    assert cache.start(KIND_MEMORY, 'project alpha deployment timeline notes!', fetch_mem) is False
    assert cache.start(KIND_KNOWLEDGE, 'Onboarding handbook vacation policy', fetch_kb) is True

    # Exact normalized match (punctuation & case differ)
    kb_hit = await cache.consume(KIND_KNOWLEDGE, '  onboarding handbook vacation policy? ')
    assert kb_hit == [{'name': 'Handbook', 'text': '20 days PTO'}]

    # Jaccard overlap 4/5 = 0.80 >= 0.65 -> hit
    mem_hit = await cache.consume(KIND_MEMORY, 'project alpha deployment timeline')
    assert mem_hit == ['prefers dark mode']
    assert calls == 1

    # Jaccard overlap below 0.65 -> miss
    miss = await cache.consume(KIND_MEMORY, 'completely unrelated finance question')
    assert miss is None

    stats = await cache.cancel_all()
    assert stats == {'started': 2, 'hits': 2, 'cancelled': 0}


@pytest.mark.asyncio
async def test_cache_awaits_inflight_task_and_handles_boundary_overlap():
    cache = SpeculativeLookupCache()
    gate = asyncio.Event()

    async def slow_fetch():
        await gate.wait()
        return ['ready']

    cache.start(KIND_MEMORY, 'alpha beta gamma delta epsilon', slow_fetch)
    consumer = asyncio.create_task(cache.consume(KIND_MEMORY, 'alpha beta gamma delta'))
    await asyncio.sleep(0)
    assert not consumer.done()
    gate.set()
    assert await consumer == ['ready']
    assert await cache.cancel_all() == {'started': 1, 'hits': 1, 'cancelled': 0}


@pytest.mark.asyncio
async def test_cache_swallows_errors_and_enforces_timeout():
    cache = SpeculativeLookupCache(timeout=0.05)

    async def failing():
        raise RuntimeError('database unavailable')

    async def hanging():
        await asyncio.sleep(5)
        return ['too late']

    cache.start(KIND_MEMORY, 'failing query here', failing)
    cache.start(KIND_KNOWLEDGE, 'hanging query here', hanging)

    assert await cache.consume(KIND_MEMORY, 'failing query here') is None
    assert await cache.consume(KIND_KNOWLEDGE, 'hanging query here') is None
    stats = await cache.cancel_all()
    assert stats == {'started': 2, 'hits': 0, 'cancelled': 0}


@pytest.mark.asyncio
async def test_cancel_all_cancels_unconsumed_tasks_and_is_idempotent():
    cache = SpeculativeLookupCache(timeout=5.0)
    cancelled_flag = asyncio.Event()

    async def long_lookup():
        try:
            await asyncio.sleep(10)
            return ['never']
        except asyncio.CancelledError:
            cancelled_flag.set()
            raise

    cache.start(KIND_MEMORY, 'postgres migration notes', long_lookup)
    await asyncio.sleep(0)

    first = await cache.cancel_all()
    assert cancelled_flag.is_set()
    assert first == {'started': 1, 'hits': 0, 'cancelled': 1}

    # Calling cancel_all again is a safe no-op with identical stats.
    second = await cache.cancel_all()
    assert second == {'started': 1, 'hits': 0, 'cancelled': 1}

    # Consuming after cancel_all returns None.
    assert await cache.consume(KIND_MEMORY, 'postgres migration notes') is None


@pytest.mark.asyncio
async def test_readonly_memory_search_never_mutates_mark_used(monkeypatch):
    row = SimpleNamespace(id='m1', content='We chose Postgres 17 for production', pinned=False, updated='', created='')

    async def fake_visible(_uid, _agent):
        return [row]

    async def fake_rank_by_meaning(_rows, _query):
        return [(row, 0.92)]

    async def forbidden_mark_used(_rows):
        raise AssertionError('Speculative read-only memory search must never call mark_used')

    monkeypatch.setattr(memory_saved, 'visible_memories', fake_visible)
    monkeypatch.setattr(memory_saved, 'rank_by_meaning', fake_rank_by_meaning)
    monkeypatch.setattr(memory_saved, 'mark_used', forbidden_mark_used)

    hits = await readonly_memory_search('u1', SimpleNamespace(id='a1'), 'postgres production choice')
    assert hits == [row]


@pytest.mark.asyncio
async def test_consume_active_contextvar_helper():
    assert await consume_active(KIND_MEMORY, 'any query') is None
    cache = SpeculativeLookupCache()
    cache.start(KIND_MEMORY, 'release checklist notes', lambda: asyncio.sleep(0, result=['item 1']))
    tok = active_speculative_cache.set(cache)
    try:
        assert await consume_active(KIND_MEMORY, 'release checklist notes') == ['item 1']
    finally:
        await cache.cancel_all()
        active_speculative_cache.reset(tok)
    assert active_speculative_cache.get() is None


# ---------------------------------------------------------------- Session integration


def _stub_session_turn(monkeypatch, *, mem_enabled: bool = True):
    from cognitrix.agents import right_now
    from cognitrix.artifact_pages import guidance as art_guidance
    from cognitrix.board import service as board_service
    from cognitrix.file_changes import turns as file_snapshots
    from cognitrix.payments import service as payments_service
    from cognitrix.providers import harness as _harness
    from cognitrix.skills import personal as personal_skills
    from cognitrix.swarms import service as swarms_service
    from cognitrix.tools import agent_mail
    from cognitrix.tools import code_mode as _code_mode

    async def noop(*_a, **_k):
        return None

    async def fake_build_prompt(self, agent, session):
        return [
            {'role': 'system', 'type': 'text', 'content': 'SYS'},
            {'role': 'user', 'type': 'text', 'content': 'q'},
        ]

    monkeypatch.setattr('cognitrix.memory.hybrid_context.HybridContextManager.build_prompt', fake_build_prompt)
    monkeypatch.setattr(Session, 'set_ran_on', noop)
    monkeypatch.setattr(Session, '_checkpoint', noop)
    monkeypatch.setattr(Session, '_save_default_folders', noop)
    monkeypatch.setattr(Session, 'save', noop)
    monkeypatch.setattr(Session, '_turn_sandbox', lambda self, a, i, ctx=None: False)
    monkeypatch.setattr(file_snapshots, 'start', noop)
    monkeypatch.setattr(_harness, '_wait_exited', noop)
    monkeypatch.setattr(_code_mode, 'turn_tools', lambda _a: [])
    monkeypatch.setattr('cognitrix.computer.sandbox.client.sandbox_mode', lambda: '')
    monkeypatch.setattr('cognitrix.sessions.titles.schedule', lambda *a, **k: None)

    async def _mem_settings(_u):
        return SimpleNamespace(enabled=mem_enabled, history_enabled=False)

    monkeypatch.setattr(memory_saved, 'get_settings', _mem_settings)
    monkeypatch.setattr(payments_service, 'agent_may_ask', lambda _u, _a: asyncio.sleep(0, result=False))
    monkeypatch.setattr(agent_mail, 'agent_has_address', lambda _u, _a: asyncio.sleep(0, result=False))
    monkeypatch.setattr(swarms_service, 'get_settings', lambda _u: asyncio.sleep(0, result=SimpleNamespace(enabled=False)))
    monkeypatch.setattr(board_service, 'get_settings', lambda _u: asyncio.sleep(0, result=SimpleNamespace(enabled=False)))
    monkeypatch.setattr(personal_skills, 'summaries', lambda _u: asyncio.sleep(0, result=()))
    monkeypatch.setattr(art_guidance, 'context_block', lambda *_a, **_k: asyncio.sleep(0, result=''))
    monkeypatch.setattr(right_now, 'note', lambda *_a, **_k: asyncio.sleep(0, result=''))


@pytest.mark.asyncio
async def test_session_starts_consumes_and_logs_speculative_lookups(monkeypatch, tmp_path):
    log_folder = tmp_path / 'logs'
    monkeypatch.setattr(timing_log, 'folder', lambda: log_folder)
    timing_log.reset()
    _stub_session_turn(monkeypatch, mem_enabled=True)

    mem_tool = Tool(name='Memory', description='Memory', parameters={})
    kb_tool = Tool(name='Search Knowledge', description='KB', parameters={})
    agent = Agent(
        id='agent-spec-1',
        name='Assistant',
        llm=_llm(),
        system_prompt='sys',
        tools=[mem_tool, kb_tool],
        knowledge=['col-1'],
        owner_id='u1',
        permission_level='allow',
    )
    session = Session(id='sess-spec-1', agent_id='agent-spec-1', user_id='u1')

    kb_cancelled = asyncio.Event()

    async def fake_mem_search(uid, ag, query, k=10):
        return [{'id': 'm1', 'content': 'Uses Postgres 17'}]

    async def fake_kb_search(uid, cols, query, limit=5):
        try:
            await asyncio.sleep(10)
            return [{'name': 'Doc', 'text': 'never'}]
        except asyncio.CancelledError:
            kb_cancelled.set()
            raise

    monkeypatch.setattr(speculative, 'readonly_memory_search', fake_mem_search)
    monkeypatch.setattr(speculative, 'readonly_knowledge_search', fake_kb_search)

    consumed_inside_llm: list[Any] = []

    async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
        cache = active_speculative_cache.get()
        assert cache is not None
        hit = await cache.consume(KIND_MEMORY, 'What database version did we choose for production')
        consumed_inside_llm.append(hit)
        resp = LLMResponse()
        resp.add_chunk('You chose Postgres 17.')
        return resp

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))

    async def sink(*_a, **_k):
        return None

    try:
        await session(
            'What database version did we choose for production?',
            agent,
            interface='web',
            stream=False,
            output=sink,
            save_history=True,
        )
    finally:
        records = [
            json.loads(line)
            for line in (log_folder / timing_log.FILE_NAME).read_text(encoding='utf-8').splitlines()
        ]
        timing_log.reset()

    assert active_speculative_cache.get() is None
    assert consumed_inside_llm == [[{'id': 'm1', 'content': 'Uses Postgres 17'}]]
    assert kb_cancelled.is_set(), 'Unconsumed knowledge lookup must be cancelled cleanly'

    timing_entry = next(m for m in session.chat if m.get('type') == 'turn_timing')
    assert timing_entry['speculative_lookups'] == {'started': 2, 'hits': 1, 'cancelled': 1}

    turn_records = [r for r in records if r.get('kind') == 'turn']
    assert len(turn_records) == 1
    assert turn_records[0]['speculative_lookups'] == {'started': 2, 'hits': 1, 'cancelled': 1}


@pytest.mark.asyncio
async def test_session_cancels_speculative_lookups_on_error_and_cancellation(monkeypatch):
    _stub_session_turn(monkeypatch, mem_enabled=True)
    mem_tool = Tool(name='Memory', description='Memory', parameters={})
    agent = Agent(id='a1', name='Assistant', llm=_llm(), system_prompt='sys', tools=[mem_tool], owner_id='u1')

    cancelled = asyncio.Event()

    async def hanging_mem_search(uid, ag, query, k=10):
        try:
            await asyncio.sleep(10)
            return []
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(speculative, 'readonly_memory_search', hanging_mem_search)

    # Case 1: LLM raises an exception -> finally cancels speculative task & resets ContextVar.
    async def boom_generate(*_a, **_k):
        await asyncio.sleep(0)
        raise RuntimeError('provider exploded')

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(boom_generate))
    s1 = Session(id='sess-err', agent_id='a1', user_id='u1')
    await s1('What did we decide about caching strategy?', agent, 'web', False, lambda *a, **k: asyncio.sleep(0))
    assert cancelled.is_set()
    assert active_speculative_cache.get() is None

    # Case 2: Turn cancelled mid-flight -> finally cancels speculative task & resets ContextVar.
    cancelled.clear()
    llm_entered = asyncio.Event()

    async def slow_generate(*_a, **_k):
        llm_entered.set()
        await asyncio.sleep(10)
        return LLMResponse()

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(slow_generate))
    s2 = Session(id='sess-cancel', agent_id='a1', user_id='u1')
    turn_task = asyncio.create_task(
        s2('What did we decide about caching strategy?', agent, 'web', False, lambda *a, **k: asyncio.sleep(0))
    )
    await asyncio.wait_for(llm_entered.wait(), timeout=2)
    await asyncio.sleep(0)
    turn_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn_task
    assert cancelled.is_set()
    assert active_speculative_cache.get() is None


@pytest.mark.asyncio
async def test_session_respects_disabled_setting_and_incognito_and_trivial_messages(monkeypatch):
    _stub_session_turn(monkeypatch, mem_enabled=True)
    mem_tool = Tool(name='Memory', description='Memory', parameters={})
    agent = Agent(id='a1', name='Assistant', llm=_llm(), system_prompt='sys', tools=[mem_tool], owner_id='u1')

    started_queries: list[str] = []

    async def track_mem_search(uid, ag, query, k=10):
        started_queries.append(query)
        return []

    monkeypatch.setattr(speculative, 'readonly_memory_search', track_mem_search)

    seen_caches: list[Any] = []

    async def fake_generate(*_a, **_k):
        seen_caches.append(active_speculative_cache.get())
        resp = LLMResponse()
        resp.add_chunk('ok')
        return resp

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))

    # 1. Disabled via app_settings
    app_settings.override('COGNITRIX_SPECULATIVE_LOOKUPS', 'false')
    assert is_enabled() is False
    s1 = Session(id='s-disabled', agent_id='a1', user_id='u1')
    await s1('Tell me about our Q4 architecture decisions', agent, 'web', False, lambda *a, **k: asyncio.sleep(0))
    assert seen_caches[-1] is None
    assert started_queries == []

    # 2. Enabled, trivial message
    app_settings.override('COGNITRIX_SPECULATIVE_LOOKUPS', 'true')
    s2 = Session(id='s-trivial', agent_id='a1', user_id='u1')
    await s2('thanks!', agent, 'web', False, lambda *a, **k: asyncio.sleep(0))
    assert started_queries == []
    assert 'speculative_lookups' not in s2.chat[-1]

    # 3. Enabled, incognito chat -> no memory speculation & no cache allocation (L5)
    s3 = Session(id='s-incog', agent_id='a1', user_id='u1', incognito=True)
    await s3('Tell me about our Q4 architecture decisions', agent, 'web', False, lambda *a, **k: asyncio.sleep(0))
    assert seen_caches[-1] is None
    assert started_queries == []
    assert 'speculative_lookups' not in s3.chat[-1]


# ---------------------------------------------------------------- H10 regressions


@pytest.mark.asyncio
async def test_h10_cache_entries_are_single_use_and_never_double_count_hits():
    cache = SpeculativeLookupCache()
    cache.start(KIND_MEMORY, 'project alpha deployment timeline notes', lambda: asyncio.sleep(0, result=['note-1']))

    first = await cache.consume(KIND_MEMORY, 'project alpha deployment timeline notes')
    second = await cache.consume(KIND_MEMORY, 'project alpha deployment timeline notes')
    assert first == ['note-1']
    assert second is None
    stats = await cache.cancel_all()
    assert stats == {'started': 1, 'hits': 1, 'cancelled': 0}


@pytest.mark.asyncio
async def test_h10_stopwords_negation_and_subset_matching_reject_collisions():
    assert query_tokens('Check our policy for vacation days in Germany') == frozenset(
        {'policy', 'vacation', 'days', 'germany'}
    )
    for phrase in (
        'did we not approve the vendor contract',
        'we never approved the vendor contract',
        'no approval for the vendor contract',
        'ship without vendor approval',
        "don't approve the vendor contract",
        "didn't approve the vendor contract",
        "won't approve the vendor contract",
        "can't approve the vendor contract",
    ):
        assert has_negation(phrase) is True
        assert negation_tokens(phrase)

    assert has_negation('did we approve the vendor contract') is False

    # Concrete entity & polarity collision cases must all fail to match.
    collision_pairs = [
        ('Check our policy for vacation days in Germany', 'Check our policy for vacation days in France'),
        ('What is the staging database password policy?', 'What is the production database password policy?'),
        ('What did we decide about project alpha?', 'What did we decide about project beta?'),
        ('did we approve the vendor contract', 'did we not approve the vendor contract'),
        ('did we approve the vendor contract', "we didn't approve the vendor contract"),
        ("don't approve the vendor contract", 'approve the vendor contract'),
        ('project alpha', 'project alpha beta'),
    ]
    for speculated_q, tool_q in collision_pairs:
        cache = SpeculativeLookupCache()
        cache.start(KIND_MEMORY, speculated_q, lambda: asyncio.sleep(0, result=['wrong']))
        hit = await cache.consume(KIND_MEMORY, tool_q)
        assert hit is None, f'Expected miss for speculated={speculated_q!r} vs tool={tool_q!r}'
        await cache.cancel_all()

    # Legitimate content-token subset query still hits cleanly.
    cache_ok = SpeculativeLookupCache()
    cache_ok.start(
        KIND_MEMORY,
        'What did we decide about project alpha deployment?',
        lambda: asyncio.sleep(0, result=['deploy blue-green']),
    )
    assert await cache_ok.consume(KIND_MEMORY, 'project alpha deployment') == ['deploy blue-green']
    await cache_ok.cancel_all()


@pytest.mark.asyncio
async def test_h10_invalidate_and_invalidate_active_cancel_and_discard():
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_mem():
        started.set()
        try:
            await asyncio.sleep(10)
            return ['stale']
        except asyncio.CancelledError:
            cancelled.set()
            raise

    cache = SpeculativeLookupCache()
    cache.start(KIND_MEMORY, 'postgres migration decision notes', slow_mem)
    cache.start(KIND_KNOWLEDGE, 'onboarding handbook vacation policy', lambda: asyncio.sleep(0, result=[{'text': 'ok'}]))
    await asyncio.wait_for(started.wait(), timeout=2)

    tok = active_speculative_cache.set(cache)
    try:
        # Invalidate only memory -> knowledge remains consumable.
        assert invalidate_active(KIND_MEMORY) == 1
        await asyncio.wait_for(cancelled.wait(), timeout=2)
        assert cancelled.is_set()
        assert await consume_active(KIND_MEMORY, 'postgres migration decision notes') is None
        assert await consume_active(KIND_KNOWLEDGE, 'onboarding handbook vacation policy') == [{'text': 'ok'}]
    finally:
        stats = await cache.cancel_all()
        active_speculative_cache.reset(tok)

    assert stats == {'started': 2, 'hits': 1, 'cancelled': 1}


@pytest.mark.asyncio
async def test_h10_memory_tool_mark_used_and_mutation_invalidation(monkeypatch):
    from cognitrix.tools.memory import memory as memory_tool
    from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context

    row = SimpleNamespace(
        id='mem-12345678',
        content='Prefers Postgres 17',
        scope='global',
        agent_id='a1',
        project_id='',
        valid_until='',
        kind='preference',
        pending=False,
        use_count=0,
    )
    marked: list[list[Any]] = []
    live_searches: list[str] = []

    monkeypatch.setattr(
        memory_saved,
        'get_settings',
        lambda _u: asyncio.sleep(0, result=SimpleNamespace(enabled=True, auto_save='auto')),
    )
    monkeypatch.setattr(memory_saved, 'mark_used', lambda rows: asyncio.sleep(0, result=marked.append(list(rows))))
    monkeypatch.setattr(memory_saved, 'search', lambda uid, parent, q: asyncio.sleep(0, result=live_searches.append(q) or [row]))
    monkeypatch.setattr(memory_saved, 'grow_into', lambda *a, **k: asyncio.sleep(0, result=None))
    monkeypatch.setattr(memory_saved, 'add', lambda *a, **k: asyncio.sleep(0, result=(row, True)))
    monkeypatch.setattr(memory_saved, 'related', lambda *a, **k: asyncio.sleep(0, result=[]))
    monkeypatch.setattr(memory_saved, 'get_memory', lambda _u, _id: asyncio.sleep(0, result=row))
    monkeypatch.setattr(memory_saved, '_visible', lambda *_a, **_k: True)
    monkeypatch.setattr(memory_saved, 'agent_saves_global', lambda _p: asyncio.sleep(0, result=True))
    monkeypatch.setattr(memory_saved, 'agent_reads_global', lambda _p: True)
    monkeypatch.setattr(memory_saved, 'update', lambda r, **_k: asyncio.sleep(0, result=r))
    monkeypatch.setattr(memory_saved, 'delete', lambda _r: asyncio.sleep(0, result=None))

    tok_ctx = set_execution_context(ToolExecutionContext(user_id='u1', session_id=None))
    try:
        # 1. Non-empty speculative hit calls mark_used; empty hit does not.
        cache = SpeculativeLookupCache()
        cache.start(KIND_MEMORY, 'postgres database preference', lambda: asyncio.sleep(0, result=[row]), user_id='u1')
        cache.start(KIND_MEMORY, 'empty lookup check', lambda: asyncio.sleep(0, result=[]), user_id='u1')
        tok_c = active_speculative_cache.set(cache)
        try:
            res_hit = await memory_tool.run(action='search', query='postgres database preference')
            assert 'Prefers Postgres 17' in res_hit.content
            assert marked == [[row]]
            assert live_searches == []

            res_empty = await memory_tool.run(action='search', query='empty lookup check')
            assert 'No saved memories match' in res_empty.content
            assert len(marked) == 1
        finally:
            await cache.cancel_all()
            active_speculative_cache.reset(tok_c)

        # 2. save / update / forget each invalidate KIND_MEMORY while keeping KIND_KNOWLEDGE.
        for action_kwargs in (
            {'action': 'save', 'content': 'New preference fact'},
            {'action': 'update', 'memory_id': 'mem-1234', 'content': 'Updated fact'},
            {'action': 'forget', 'memory_id': 'mem-1234'},
        ):
            live_searches.clear()
            cache2 = SpeculativeLookupCache()
            cache2.start(KIND_MEMORY, 'postgres database preference', lambda: asyncio.sleep(0, result=[row]), user_id='u1')
            cache2.start(KIND_KNOWLEDGE, 'handbook vacation policy', lambda: asyncio.sleep(0, result=[{'text': 'ok'}]), user_id='u1')
            await asyncio.sleep(0)
            tok_c2 = active_speculative_cache.set(cache2)
            try:
                out = await memory_tool.run(**action_kwargs)
                assert out.outcome is not None and out.outcome.status == 'success'
                # Memory entry invalidated -> search falls back to live saved.search.
                await memory_tool.run(action='search', query='postgres database preference')
                assert live_searches == ['postgres database preference']
                # Knowledge entry untouched.
                assert await consume_active(KIND_KNOWLEDGE, 'handbook vacation policy', user_id='u1') == [{'text': 'ok'}]
            finally:
                await cache2.cancel_all()
                active_speculative_cache.reset(tok_c2)
    finally:
        reset_execution_context(tok_ctx)


@pytest.mark.asyncio
async def test_h10_learn_from_website_invalidates_knowledge_cache(monkeypatch):
    from cognitrix import knowledge as knowledge_mod
    from cognitrix.knowledge.models import KnowledgeDocument
    from cognitrix.tools import knowledge as knowledge_tools

    col = SimpleNamespace(id='col-1', name='Docs')
    doc = SimpleNamespace(id='doc-1', name='Guide', status='ready', pages_read=1, passages=4, error='')

    monkeypatch.setattr(knowledge_mod, 'collections', lambda _u: asyncio.sleep(0, result=[col]))
    monkeypatch.setattr(knowledge_mod, 'add_url', lambda *_a, **_k: asyncio.sleep(0, result=doc))
    monkeypatch.setattr(KnowledgeDocument, 'get', staticmethod(lambda _id: asyncio.sleep(0, result=doc)))

    parent = SimpleNamespace(knowledge=['col-1'], owner_id='owner-1')
    cache = SpeculativeLookupCache()
    cache.start(
        KIND_KNOWLEDGE,
        'deployment runbook steps',
        lambda: asyncio.sleep(0, result=[{'name': 'Old', 'collection': 'Docs', 'position': 0, 'text': 'stale'}]),
        user_id='owner-1',
        collection_ids=['col-1'],
        limit=8,
    )
    cache.start(KIND_MEMORY, 'deployment runbook steps', lambda: asyncio.sleep(0, result=['mem-ok']), user_id='owner-1')
    await asyncio.sleep(0)
    tok = active_speculative_cache.set(cache)
    try:
        res = await knowledge_tools.learn_from_website.run(url='https://example.com/docs', parent=parent)
        assert res.outcome is not None and res.outcome.status == 'success'
        # Knowledge entry invalidated; memory entry intact.
        assert await consume_active(KIND_KNOWLEDGE, 'deployment runbook steps', user_id='owner-1', collection_ids=['col-1']) is None
        assert await consume_active(KIND_MEMORY, 'deployment runbook steps', user_id='owner-1') == ['mem-ok']
    finally:
        await cache.cancel_all()
        active_speculative_cache.reset(tok)


@pytest.mark.asyncio
async def test_h10_session_invalidates_speculative_cache_after_round_zero(monkeypatch):
    from cognitrix.tools.resilient_tool_wrapper import ToolResult

    _stub_session_turn(monkeypatch, mem_enabled=True)
    kb_tool = Tool(name='Search Knowledge', description='KB', parameters={})
    other_tool = Tool(name='Ping', description='Ping', parameters={})
    agent = Agent(
        id='agent-r0',
        name='Assistant',
        llm=_llm(),
        system_prompt='sys',
        tools=[kb_tool, other_tool],
        knowledge=['col-1'],
        owner_id='u1',
        permission_level='allow',
    )
    session = Session(id='sess-r0-inv', agent_id='agent-r0', user_id='u1')

    monkeypatch.setattr(
        speculative,
        'readonly_knowledge_search',
        lambda uid, cols, q, limit=8: asyncio.sleep(0, result=[{'name': 'Stale', 'text': 'round-0'}]),
    )

    round_num = 0
    seen_round1_hit: list[Any] = []

    async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
        nonlocal round_num
        round_num += 1
        resp = LLMResponse()
        if round_num == 1:
            resp.tool_calls = [{'name': 'Ping', 'arguments': {}, 'tool_call_id': 'tc-1'}]
        else:
            # Round 1: cache must already be invalidated after round 0 completed.
            hit = await consume_active(
                KIND_KNOWLEDGE,
                'deployment runbook steps',
                user_id='u1',
                collection_ids=['col-1'],
            )
            seen_round1_hit.append(hit)
            resp.add_chunk('All done.')
        return resp

    async def fake_run_tool(self, tool, params, **kw):
        return ToolResult(success=True, data='pong')

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))
    monkeypatch.setattr('cognitrix.agents.base.ToolManager.get_by_name', staticmethod(lambda _n: other_tool))
    monkeypatch.setattr('cognitrix.tools.resilient_tool_wrapper.ResilientToolManager.run_tool', fake_run_tool)

    await session(
        'deployment runbook steps',
        agent,
        interface='web',
        stream=False,
        output=lambda *a, **k: asyncio.sleep(0),
        save_history=True,
    )
    assert round_num == 2
    assert seen_round1_hit == [None]


# ---------------------------------------------------------------- H11 regressions


@pytest.mark.asyncio
async def test_h11_shared_agent_kb_owner_scope_and_limit_fallback(monkeypatch):
    from cognitrix import knowledge as knowledge_mod
    from cognitrix.tools import knowledge as knowledge_tools

    _stub_session_turn(monkeypatch, mem_enabled=False)
    kb_tool = Tool(name='Search Knowledge', description='KB', parameters={})
    # Shared agent owned by owner-A, chatted with by user-B.
    agent = Agent(
        id='agent-shared-1',
        name='SharedDocs',
        llm=_llm(),
        system_prompt='sys',
        tools=[kb_tool],
        knowledge=['col-A'],
        owner_id='owner-A',
        permission_level='allow',
    )
    session = Session(id='sess-shared-1', agent_id='agent-shared-1', user_id='user-B')

    spec_calls: list[tuple[str, tuple[str, ...], str, int]] = []
    kb_rows = [
        {'name': f'Doc {i}', 'collection': 'Shared', 'position': i, 'text': f'Passage {i}'}
        for i in range(DEFAULT_KNOWLEDGE_LIMIT)
    ]

    async def fake_readonly_kb(uid, cols, query, limit=DEFAULT_KNOWLEDGE_LIMIT):
        spec_calls.append((uid, tuple(cols), query, limit))
        return kb_rows

    monkeypatch.setattr(speculative, 'readonly_knowledge_search', fake_readonly_kb)

    observed_tool_hits: list[str] = []
    live_calls: list[tuple[str, list[str], str, int]] = []

    async def fake_live_kb(owner, cols, query, limit):
        live_calls.append((owner, list(cols), query, limit))
        return [{'name': 'Live', 'collection': 'Shared', 'position': 0, 'text': 'live-hit'}]

    monkeypatch.setattr(knowledge_mod, 'search', fake_live_kb)

    async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
        # Mismatched user_id or collection_ids must NOT consume the cached entry.
        assert await consume_active(
            KIND_KNOWLEDGE, 'shared handbook refund policy', user_id='user-B', collection_ids=['col-A'], limit=5
        ) is None
        assert await consume_active(
            KIND_KNOWLEDGE, 'shared handbook refund policy', user_id='owner-A', collection_ids=['col-OTHER'], limit=5
        ) is None
        # Real search_knowledge with limit=8 consumes the prefetched limit=8 entry under owner-A.
        out = await knowledge_tools.search_knowledge.run(
            query='shared handbook refund policy', limit=8, parent=agent
        )
        observed_tool_hits.append(out.content)
        resp = LLMResponse()
        resp.add_chunk('Found it.')
        return resp

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))

    await session(
        'shared handbook refund policy',
        agent,
        interface='web',
        stream=False,
        output=lambda *a, **k: asyncio.sleep(0),
        save_history=True,
    )

    assert spec_calls == [('owner-A', ('col-A',), 'shared handbook refund policy', 8)]
    assert live_calls == []
    assert '[8] Doc 7' in observed_tool_hits[0]

    # When entry.limit=5 and len(cached)>=5, requesting limit=8 falls back to live search.
    cache_small = SpeculativeLookupCache()
    cache_small.start(
        KIND_KNOWLEDGE,
        'refund policy rules',
        lambda: asyncio.sleep(0, result=kb_rows[:5]),
        user_id='owner-A',
        collection_ids=['col-A'],
        limit=5,
    )
    tok = active_speculative_cache.set(cache_small)
    try:
        res_fallback = await knowledge_tools.search_knowledge.run(
            query='refund policy rules', limit=8, parent=agent
        )
        assert '[1] Live' in res_fallback.content
        assert live_calls == [('owner-A', ['col-A'], 'refund policy rules', 8)]
        assert cache_small.stats()['hits'] == 0
    finally:
        await cache_small.cancel_all()
        active_speculative_cache.reset(tok)

    # When entry.limit=5 and len(cached)<5 (e.g. 3 items), requesting limit=8 still hits cache!
    live_calls.clear()
    cache_under = SpeculativeLookupCache()
    cache_under.start(
        KIND_KNOWLEDGE,
        'refund policy rules',
        lambda: asyncio.sleep(0, result=kb_rows[:3]),
        user_id='owner-A',
        collection_ids=['col-A'],
        limit=5,
    )
    tok2 = active_speculative_cache.set(cache_under)
    try:
        res_hit = await knowledge_tools.search_knowledge.run(
            query='refund policy rules', limit=8, parent=agent
        )
        assert '[3] Doc 2' in res_hit.content
        assert live_calls == []
        assert cache_under.stats()['hits'] == 1
    finally:
        await cache_under.cancel_all()
        active_speculative_cache.reset(tok2)


# ---------------------------------------------------------------- H15 voice warm handoff


@pytest.mark.asyncio
async def test_h15_voice_warm_stash_pop_ttl_and_max_bound(monkeypatch):
    speculative._voice_warm.clear()
    now = [1000.0]
    monkeypatch.setattr(speculative.time, 'monotonic', lambda: now[0])

    # Single-use pop returns (query, warm) once.
    stash_voice_warm('u1', 's1', {'memory': ['m1']}, query='postgres notes', ttl_s=10.0)
    assert pop_voice_warm('u1', 's1') == ('postgres notes', {'memory': ['m1']})
    assert pop_voice_warm('u1', 's1') is None

    # TTL expiration prunes stale entry.
    stash_voice_warm('u1', 's-ttl', {'memory': ['old']}, query='old query', ttl_s=5.0)
    now[0] += 5.5
    assert pop_voice_warm('u1', 's-ttl') is None

    # Bounded to VOICE_WARM_MAX_ENTRIES (64) via LRU eviction.
    for i in range(VOICE_WARM_MAX_ENTRIES + 6):
        stash_voice_warm('u-cap', f's-{i}', {'memory': [i]}, query=f'q-{i}', ttl_s=30.0)
    assert len(speculative._voice_warm) == VOICE_WARM_MAX_ENTRIES
    # First 6 evicted; newest 64 preserved.
    assert pop_voice_warm('u-cap', 's-0') is None
    assert pop_voice_warm('u-cap', 's-5') is None
    assert pop_voice_warm('u-cap', f's-{VOICE_WARM_MAX_ENTRIES + 5}') == (
        f'q-{VOICE_WARM_MAX_ENTRIES + 5}',
        {'memory': [VOICE_WARM_MAX_ENTRIES + 5]},
    )
    speculative._voice_warm.clear()


@pytest.mark.asyncio
async def test_h15_session_seeds_speculative_cache_from_voice_warm(monkeypatch):
    speculative._voice_warm.clear()
    _stub_session_turn(monkeypatch, mem_enabled=True)

    mem_tool = Tool(name='Memory', description='Memory', parameters={})
    kb_tool = Tool(name='Search Knowledge', description='KB', parameters={})
    agent = Agent(
        id='agent-vw',
        name='Assistant',
        llm=_llm(),
        system_prompt='sys',
        tools=[mem_tool, kb_tool],
        knowledge=['col-1'],
        owner_id='u1',
        permission_level='allow',
    )
    session = Session(id='sess-vw-1', agent_id='agent-vw', user_id='u1')

    live_spec_calls: list[str] = []

    async def track_mem(uid, ag, q, k=10):
        live_spec_calls.append(f'mem:{q}')
        return ['live-mem']

    async def track_kb(uid, cols, q, limit=8):
        live_spec_calls.append(f'kb:{q}')
        return [{'name': 'Live', 'text': 'live-kb'}]

    monkeypatch.setattr(speculative, 'readonly_memory_search', track_mem)
    monkeypatch.setattr(speculative, 'readonly_knowledge_search', track_kb)

    stash_voice_warm(
        'u1',
        'sess-vw-1',
        {
            KIND_MEMORY: ['voice-warm-mem'],
            KIND_KNOWLEDGE: [{'name': 'WarmDoc', 'collection': 'Docs', 'position': 0, 'text': 'voice-warm-kb'}],
        },
        query='What is our postgres vacation policy',
        ttl_s=30.0,
    )

    consumed: list[tuple[Any, Any]] = []

    async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
        m_hit = await consume_active(KIND_MEMORY, 'postgres vacation policy', user_id='u1')
        k_hit = await consume_active(
            KIND_KNOWLEDGE, 'postgres vacation policy', user_id='u1', collection_ids=['col-1'], limit=5
        )
        consumed.append((m_hit, k_hit))
        resp = LLMResponse()
        resp.add_chunk('Answered from voice warm cache.')
        return resp

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))

    await session(
        'What is our postgres vacation policy?',
        agent,
        interface='web',
        stream=False,
        output=lambda *a, **k: asyncio.sleep(0),
        save_history=True,
    )

    # Voice warm seeded both entries; neither redundant live lookup ran.
    assert live_spec_calls == []
    assert consumed == [(
        ['voice-warm-mem'],
        [{'name': 'WarmDoc', 'collection': 'Docs', 'position': 0, 'text': 'voice-warm-kb'}],
    )]
    assert pop_voice_warm('u1', 'sess-vw-1') is None

    # Unrelated stashed voice warm is discarded and live speculation runs instead.
    stash_voice_warm(
        'u1',
        'sess-vw-2',
        {KIND_MEMORY: ['unrelated-warm']},
        query='vacation policy germany',
        ttl_s=30.0,
    )
    s2 = Session(id='sess-vw-2', agent_id='agent-vw', user_id='u1')
    consumed.clear()

    async def fake_generate2(llm, prompt, stream=False, tools=None, **kw):
        m_hit = await consume_active(KIND_MEMORY, 'postgres deployment version', user_id='u1')
        consumed.append((m_hit, None))
        resp = LLMResponse()
        resp.add_chunk('ok')
        return resp

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate2))
    await s2(
        'What is our postgres deployment version?',
        agent,
        interface='web',
        stream=False,
        output=lambda *a, **k: asyncio.sleep(0),
        save_history=True,
    )
    assert any(c.startswith('mem:') for c in live_spec_calls)
    assert consumed == [(['live-mem'], None)]
    speculative._voice_warm.clear()
