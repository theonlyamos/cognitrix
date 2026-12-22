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
    KIND_KNOWLEDGE,
    KIND_MEMORY,
    SpeculativeLookupCache,
    active_speculative_cache,
    consume_active,
    is_enabled,
    jaccard_overlap,
    normalize_query,
    readonly_memory_search,
    should_speculate,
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

    # 3. Enabled, incognito chat -> no memory speculation
    s3 = Session(id='s-incog', agent_id='a1', user_id='u1', incognito=True)
    await s3('Tell me about our Q4 architecture decisions', agent, 'web', False, lambda *a, **k: asyncio.sleep(0))
    assert started_queries == []
    assert 'speculative_lookups' not in s3.chat[-1]
