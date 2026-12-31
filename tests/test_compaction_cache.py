"""Tests for durable ReadyCompaction persistence, prompt-cache-aware compaction,
and isolated CLI background compaction for Codex, Claude Code, and OpenCode."""
from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import textwrap
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cognitrix.agents.base import Agent
from cognitrix.common.process_security import HostProcessMode
from cognitrix.providers import anthropic_native, harness, side
from cognitrix.providers.base import LLM
from cognitrix.sessions import base, compaction
from cognitrix.sessions.base import Session
from cognitrix.sessions.compaction import ReadyCompaction
from cognitrix.utils.llm_response import LLMResponse


def _user(text: str) -> dict:
    return {'role': 'user', 'type': 'text', 'content': text}


def _assistant(text: str) -> dict:
    return {'role': 'assistant', 'type': 'text', 'content': text}


def _timing(at: datetime) -> dict:
    return {
        'role': 'system',
        'type': 'turn_timing',
        'content': 'Took 1.00s',
        'duration': 1.0,
        'at': at.isoformat(),
    }


def _llm(provider: str = 'openai', model: str = 'gpt-5.4', context_window: int = 3000, max_tokens: int = 500, **kw):
    if harness.is_harness(provider):
        return LLM(provider=provider, model=model, context_window=context_window, max_tokens=max_tokens, **kw)
    base_url = kw.pop('base_url', 'https://api.anthropic.com/v1/' if provider == 'anthropic' else 'http://example.invalid/v1')
    return LLM(
        provider=provider,
        base_url=base_url,
        api_key=kw.pop('api_key', 'test-key'),
        model=model,
        context_window=context_window,
        max_tokens=max_tokens,
        **kw,
    )


def _long_session(sid: str, *, turns: int = 10, chars: int = 2000, last_turn_at: datetime | None = None) -> Session:
    session = Session(agent_id='agent-1')
    session.id = sid
    for i in range(turns):
        session.chat += [_user(f'q{i} ' + 'x' * chars), _assistant(f'a{i} ' + 'y' * chars)]
    if last_turn_at is not None:
        session.chat.append(_timing(last_turn_at))
    return session


async def _init_db(tmp_path: Path) -> None:
    from odbms import DBMS

    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'compaction.sqlite'))
    await Session.create_table_async()
    await ReadyCompaction.create_table_async()
    compaction._TABLE_ENSURED_FOR = None


@pytest.fixture
def _clean_compaction_state():
    from odbms import DBMS

    prev_db = getattr(DBMS, 'Database', None)
    stores = (
        compaction._COMPACTING,
        compaction._READY_COMPACTIONS,
        compaction._APPLIED_COMPACTIONS,
        compaction._COMPACT_FAILED_AT,
        compaction._SIDE_USAGE,
        compaction._LAST_MODEL_TURN_AT,
        compaction._INVALIDATION_GEN,
    )
    for store in stores:
        store.clear()
    compaction._TABLE_ENSURED_FOR = None
    yield
    for task in list(compaction._COMPACTING.values()):
        if not task.done():
            task.cancel()
    for store in stores:
        store.clear()
    compaction._TABLE_ENSURED_FOR = None
    DBMS.Database = prev_db


# --- 1. Durable DB persistence across restarts -------------------------------


@pytest.mark.asyncio
async def test_ready_compaction_persists_across_restart(tmp_path, monkeypatch, _clean_compaction_state):
    from cognitrix import usage

    await _init_db(tmp_path)
    agent = Agent(name='A', llm=_llm(context_window=3000), system_prompt='sys')
    session = _long_session('persist-1')
    await session.save()

    async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
        usage.note_model('openai', 'gpt-5.4')
        sink = usage.current_sink()
        if sink is not None:
            sink({'prompt_tokens': 4200, 'completion_tokens': 180})
        r = LLMResponse()
        r.add_chunk('durable summary across restart')
        return r

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))

    session._compact_later(agent)
    await base._COMPACTING['persist-1']

    # Persisted durably in DB as well as in memory.
    row = await ReadyCompaction.find_one({'session_id': 'persist-1'})
    assert row is not None
    assert row.summary == 'durable summary across restart'
    assert row.fold_count == 12
    assert row.side_usage and row.side_usage[0]['counts']['prompt_tokens'] == 4200

    # Simulate an engine restart: wipe all in-memory compaction caches.
    base._READY_COMPACTIONS.clear()
    compaction._APPLIED_COMPACTIONS.clear()
    base._SIDE_USAGE.clear()
    base._COMPACT_FAILED_AT.clear()

    session.token_usage = {'models': {}}
    assert await session._take_compaction() is True
    assert session.chat[0]['type'] == 'summary'
    assert 'durable summary across restart' in session.chat[0]['content']
    assert sum(r['prompt_tokens'] for r in session.token_usage['models'].values()) == 4200

    # Before Session.save(), the DB row is kept (crash safety), while a second
    # in-process take does not double-apply or double-count side_usage.
    assert await ReadyCompaction.find_one({'session_id': 'persist-1'}) is not None
    assert await session._take_compaction() is False
    assert sum(r['prompt_tokens'] for r in session.token_usage['models'].values()) == 4200

    # Once Session.save() persists the folded chat, index.record() prunes the
    # now-mismatched DB row cleanly.
    await session.save()
    assert await ReadyCompaction.find_one({'session_id': 'persist-1'}) is None
    assert await session._take_compaction() is False
    assert sum(r['prompt_tokens'] for r in session.token_usage['models'].values()) == 4200


@pytest.mark.asyncio
async def test_crash_before_first_checkpoint_preserves_ready_compaction(
    tmp_path, monkeypatch, _clean_compaction_state
):
    from cognitrix import usage

    await _init_db(tmp_path)
    agent = Agent(name='A', llm=_llm(context_window=3000), system_prompt='sys')
    session = _long_session('crash-before-save')
    await session.save()

    async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
        usage.note_model('openai', 'gpt-5.4')
        usage.current_sink()({'prompt_tokens': 3100, 'completion_tokens': 120})
        r = LLMResponse()
        r.add_chunk('paid summary survives crash')
        return r

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))

    session._compact_later(agent)
    await base._COMPACTING['crash-before-save']

    # Fold in memory, then simulate crash BEFORE the first Session.save() checkpoint.
    session.token_usage = {'models': {}}
    assert await session._take_compaction() is True
    assert session.chat[0]['type'] == 'summary'
    assert sum(r['prompt_tokens'] for r in session.token_usage['models'].values()) == 3100
    persisted = await ReadyCompaction.find_one({'session_id': 'crash-before-save'})
    assert persisted is not None and persisted.side_usage is None

    # Restart: wipe in-memory state and reload the unfolded session from DB.
    base._READY_COMPACTIONS.clear()
    compaction._APPLIED_COMPACTIONS.clear()
    base._SIDE_USAGE.clear()
    reloaded = await Session.get('crash-before-save')
    assert reloaded is not None
    assert reloaded.chat[0].get('type') != 'summary'

    reloaded.token_usage = {'models': {}}
    assert await reloaded._take_compaction() is True
    assert reloaded.chat[0]['type'] == 'summary'
    assert 'paid summary survives crash' in reloaded.chat[0]['content']
    # Persisted side_usage was cleared on first fold so recovery never double-counts it.
    assert sum(r['prompt_tokens'] for r in reloaded.token_usage['models'].values()) == 0

    # After saving the folded chat, the persisted ReadyCompaction row is removed.
    await reloaded.save()
    assert await ReadyCompaction.find_one({'session_id': 'crash-before-save'}) is None
    assert await reloaded._take_compaction() is False


@pytest.mark.asyncio
async def test_in_process_crash_before_checkpoint_recovers_persisted_compaction(
    tmp_path, monkeypatch, _clean_compaction_state
):
    """Low finding: Fold in memory -> in-process crash before save (same process,
    _APPLIED_COMPACTIONS still populated) -> reload unfolded session -> second
    take_compaction() recovers and folds without double-counting side_usage."""
    from cognitrix import usage

    await _init_db(tmp_path)
    agent = Agent(name='A', llm=_llm(context_window=3000), system_prompt='sys')
    session = _long_session('in-process-crash')
    await session.save()

    async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
        usage.note_model('openai', 'gpt-5.4')
        usage.current_sink()({'prompt_tokens': 2750, 'completion_tokens': 95})
        r = LLMResponse()
        r.add_chunk('in-process crash recovery summary')
        return r

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))

    session._compact_later(agent)
    await base._COMPACTING['in-process-crash']

    # First fold in memory drains side_usage and clears persisted side_usage.
    session.token_usage = {'models': {}}
    assert await session._take_compaction() is True
    assert session.chat[0]['type'] == 'summary'
    assert 'in-process-crash' in compaction._APPLIED_COMPACTIONS
    assert sum(r['prompt_tokens'] for r in session.token_usage['models'].values()) == 2750
    persisted = await ReadyCompaction.find_one({'session_id': 'in-process-crash'})
    assert persisted is not None and persisted.side_usage is None

    # A repeat take on the already-folded in-memory session is a no-op and preserves the DB row.
    assert await session._take_compaction() is False
    assert await ReadyCompaction.find_one({'session_id': 'in-process-crash'}) is not None

    # Simulate an in-process crash before Session.save(): _APPLIED_COMPACTIONS is
    # NOT cleared, and a new turn reloads the unfolded session from DB.
    reloaded = await Session.get('in-process-crash')
    assert reloaded is not None
    assert reloaded.chat[0].get('type') != 'summary'
    assert 'in-process-crash' in compaction._APPLIED_COMPACTIONS

    reloaded.token_usage = {'models': {}}
    assert await reloaded._take_compaction() is True
    assert reloaded.chat[0]['type'] == 'summary'
    assert 'in-process crash recovery summary' in reloaded.chat[0]['content']
    # side_usage was cleared on first fold -> never double-counted on recovery.
    assert sum(r['prompt_tokens'] for r in reloaded.token_usage['models'].values()) == 0

    # If an unfolded copy saves metadata before the fold checkpoints, reconcile clears
    # the stale _APPLIED_COMPACTIONS entry while preserving the persisted row.
    unfolded_meta = await Session.get('in-process-crash')
    assert unfolded_meta is not None
    unfolded_meta.title = 'Renamed before checkpoint'
    await unfolded_meta.save()
    assert 'in-process-crash' not in compaction._APPLIED_COMPACTIONS
    assert await ReadyCompaction.find_one({'session_id': 'in-process-crash'}) is not None

    # Saving the folded session deletes the persisted ReadyCompaction row cleanly.
    await reloaded.save()
    assert await ReadyCompaction.find_one({'session_id': 'in-process-crash'}) is None
    assert await reloaded._take_compaction() is False


@pytest.mark.asyncio
async def test_compact_later_reuses_persisted_row_after_restart(tmp_path, monkeypatch, _clean_compaction_state):
    await _init_db(tmp_path)
    agent = Agent(name='A', llm=_llm(context_window=3000), system_prompt='sys')
    session = _long_session('persist-2')
    calls = []

    async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
        calls.append(1)
        r = LLMResponse()
        r.add_chunk('first summary')
        return r

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))

    session._compact_later(agent)
    await base._COMPACTING['persist-2']
    assert len(calls) == 1

    # Restart clears in-memory cache; _compact_later should reload from DB without re-calling LLM.
    base._READY_COMPACTIONS.clear()
    session._compact_later(agent)
    await base._COMPACTING['persist-2']
    assert len(calls) == 1
    assert 'persist-2' in base._READY_COMPACTIONS
    assert await session._take_compaction() is True
    assert 'first summary' in session.chat[0]['content']


@pytest.mark.asyncio
async def test_stale_fingerprint_invalidates_and_deletes_persisted_row(tmp_path, monkeypatch, _clean_compaction_state):
    from cognitrix import usage

    await _init_db(tmp_path)
    agent = Agent(name='A', llm=_llm(context_window=3000), system_prompt='sys')
    session = _long_session('persist-stale')

    async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
        usage.current_sink()({'prompt_tokens': 300, 'completion_tokens': 25})
        r = LLMResponse()
        r.add_chunk('old summary')
        return r

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))

    session._compact_later(agent)
    await base._COMPACTING['persist-stale']
    assert await ReadyCompaction.find_one({'session_id': 'persist-stale'}) is not None

    # Restart + user edited an early message.
    base._READY_COMPACTIONS.clear()
    base._SIDE_USAGE.clear()
    session.chat[0] = _user('rewritten first prompt')
    before = list(session.chat)
    session.token_usage = {'models': {}}

    assert await session._take_compaction() is False
    assert session.chat == before
    assert 'persist-stale' not in base._READY_COMPACTIONS
    assert await ReadyCompaction.find_one({'session_id': 'persist-stale'}) is None
    assert sum(r['prompt_tokens'] for r in session.token_usage['models'].values()) == 300


@pytest.mark.asyncio
async def test_session_clear_and_delete_remove_persisted_compaction(tmp_path, _clean_compaction_state):
    await _init_db(tmp_path)

    # Clear via session.chat = [] + save()
    s1 = _long_session('clear-1')
    await s1.save()
    await compaction.persist_ready_compaction(str(s1.id), 12, 'fp1', 'summary 1')
    assert await ReadyCompaction.find_one({'session_id': str(s1.id)}) is not None
    s1.chat = []
    await s1.save()
    assert str(s1.id) not in base._READY_COMPACTIONS
    assert await ReadyCompaction.find_one({'session_id': str(s1.id)}) is None

    # Delete via Session.delete(session_id)
    s2 = _long_session('del-1')
    await s2.save()
    await compaction.persist_ready_compaction(str(s2.id), 12, 'fp2', 'summary 2')
    assert await ReadyCompaction.find_one({'session_id': str(s2.id)}) is not None
    assert await Session.delete(str(s2.id)) is True
    assert str(s2.id) not in base._READY_COMPACTIONS
    assert await ReadyCompaction.find_one({'session_id': str(s2.id)}) is None

    # Delete via Session.delete_many({'id': ...})
    s3 = _long_session('del-2')
    await s3.save()
    await compaction.persist_ready_compaction(str(s3.id), 12, 'fp3', 'summary 3')
    assert await ReadyCompaction.find_one({'session_id': str(s3.id)}) is not None
    await Session.delete_many({'id': str(s3.id)})
    assert str(s3.id) not in base._READY_COMPACTIONS
    assert await ReadyCompaction.find_one({'session_id': str(s3.id)}) is None


# --- 2. Prompt-cache-aware compaction ----------------------------------------


def test_provider_cache_ttl_resolution(monkeypatch):
    anthropic_llm = _llm(provider='anthropic', model='claude-sonnet-5-5')
    assert compaction.provider_cache_ttl(anthropic_llm) == 300.0
    assert anthropic_native.build_params(anthropic_llm, [{'role': 'user', 'content': 'hi'}], None)['cache_control'] == {
        'type': 'ephemeral',
    }

    # Extended 1h Anthropic cache TTL when configured.
    monkeypatch.setenv('COGNITRIX_ANTHROPIC_CACHE_TTL', '1h')
    assert compaction.provider_cache_ttl(anthropic_llm) == 3600.0
    assert anthropic_native.build_params(anthropic_llm, [{'role': 'user', 'content': 'hi'}], None)['cache_control'] == {
        'type': 'ephemeral',
        'ttl': '1h',
    }
    assert compaction.provider_cache_ttl(_llm(provider='claude-code', model='claude-sonnet-5-5')) == 3600.0
    monkeypatch.delenv('COGNITRIX_ANTHROPIC_CACHE_TTL')

    # Custom proxy or disabled native Anthropic endpoint -> no Anthropic prompt cache.
    proxy = _llm(provider='anthropic', model='claude-sonnet-5-5', base_url='https://proxy.example/v1')
    assert compaction.provider_cache_ttl(proxy) == 0.0
    monkeypatch.setenv('COGNITRIX_ANTHROPIC_NATIVE', '0')
    assert compaction.provider_cache_ttl(anthropic_llm) == 0.0
    monkeypatch.delenv('COGNITRIX_ANTHROPIC_NATIVE')

    # OpenAI / Google / OpenCode / OpenRouter / Ollama
    assert compaction.provider_cache_ttl(_llm(provider='openai', model='gpt-5.4')) == 300.0
    assert compaction.provider_cache_ttl(_llm(provider='codex', model='gpt-6.2-sol')) == 300.0
    assert compaction.provider_cache_ttl(_llm(provider='google', model='gemini-3.5-flash')) == 300.0
    assert compaction.provider_cache_ttl(_llm(provider='opencode', model='anthropic/claude-sonnet-5-5')) == 300.0
    assert compaction.provider_cache_ttl(_llm(provider='openrouter', model='openai/gpt-5.4')) == 300.0
    assert compaction.provider_cache_ttl(_llm(provider='ollama', model='llama3')) == 0.0

    # Explicit extra_body retention and global override
    retained = _llm(provider='openai', model='gpt-5.4', extra_body={'prompt_cache_retention': '24h'})
    assert compaction.provider_cache_ttl(retained) == 86400.0
    monkeypatch.setenv('COGNITRIX_PROMPT_CACHE_TTL_S', '0')
    assert compaction.provider_cache_ttl(anthropic_llm) == 0.0


@pytest.mark.asyncio
async def test_warm_cache_defers_folding_then_folds_after_ttl_expires(tmp_path, monkeypatch, _clean_compaction_state):
    from cognitrix import usage

    await _init_db(tmp_path)
    # context_window=20_000, max_tokens=2_000 -> reserve=4_000, usable=16_000
    # soft trigger (70%) = 11_200, hard limit (90%) = 14_400
    llm = _llm(provider='anthropic', model='claude-haiku-4-5', context_window=20_000, max_tokens=2_000)
    agent = Agent(name='A', llm=llm, system_prompt='sys')

    now_dt = datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC)
    # 10 turns * (2500 + 2500) chars = 50_000 chars ~= 12_500 tokens (78% of usable: between 70% and 90%).
    session = _long_session('cache-defer-1', turns=10, chars=2500, last_turn_at=now_dt - timedelta(seconds=60))
    calls = []

    async def fake_generate(target_llm, prompt, stream=False, tools=None, **kw):
        calls.append(1)
        usage.note_model('anthropic', 'claude-haiku-4-5')
        usage.current_sink()({'prompt_tokens': 5000, 'completion_tokens': 200})
        r = LLMResponse()
        r.add_chunk('warm deferred summary')
        return r

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))

    session._compact_later(agent)
    await base._COMPACTING['cache-defer-1']
    assert len(calls) == 1
    assert await ReadyCompaction.find_one({'session_id': 'cache-defer-1'}) is not None

    # Turn arrives 60s after previous turn (inside 300s Anthropic TTL) and below 90% hard ceiling -> DEFER.
    before = list(session.chat)
    session.token_usage = {'models': {}}
    assert await session._take_compaction(agent, now=now_dt.timestamp()) is False
    assert session.chat == before
    assert 'cache-defer-1' in base._READY_COMPACTIONS
    assert await ReadyCompaction.find_one({'session_id': 'cache-defer-1'}) is not None
    # Usage was counted once and cleared on the persisted row so a restart won't double-count.
    assert sum(r['prompt_tokens'] for r in session.token_usage['models'].values()) == 5000
    persisted = await ReadyCompaction.find_one({'session_id': 'cache-defer-1'})
    assert persisted is not None and persisted.side_usage is None

    # Another small turn finishes while deferred and saves: prefix is unchanged
    # so index.record() keeps the persisted ReadyCompaction row intact and
    # _compact_later does not re-call the LLM.
    session.chat += [_user('quick follow-up'), _assistant('quick answer'), _timing(now_dt)]
    await session.save()
    assert await ReadyCompaction.find_one({'session_id': 'cache-defer-1'}) is not None
    session._compact_later(agent)
    assert 'cache-defer-1' not in base._COMPACTING
    assert len(calls) == 1

    # Simulate restart while deferred, then arrive 305s after the last turn (TTL expired) -> FOLD immediately!
    base._READY_COMPACTIONS.clear()
    compaction._APPLIED_COMPACTIONS.clear()
    base._SIDE_USAGE.clear()
    assert await session._take_compaction(agent, now=(now_dt + timedelta(seconds=305)).timestamp()) is True
    assert session.chat[0]['type'] == 'summary'
    assert 'warm deferred summary' in session.chat[0]['content']
    # Kept until the folded chat is saved, then deleted by index.record().
    assert await ReadyCompaction.find_one({'session_id': 'cache-defer-1'}) is not None
    await session.save()
    assert await ReadyCompaction.find_one({'session_id': 'cache-defer-1'}) is None
    # Usage not double-counted across restart + fold.
    assert sum(r['prompt_tokens'] for r in session.token_usage['models'].values()) == 5000


@pytest.mark.asyncio
async def test_extended_1h_anthropic_ttl_defers_past_5m_and_folds_past_1h(monkeypatch, _clean_compaction_state):
    monkeypatch.setenv('COGNITRIX_ANTHROPIC_CACHE_TTL', '1h')
    llm = _llm(provider='anthropic', model='claude-haiku-4-5', context_window=20_000, max_tokens=2_000)
    agent = Agent(name='A', llm=llm, system_prompt='sys')
    last_at = datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC)
    session = _long_session('cache-1h', turns=10, chars=2500, last_turn_at=last_at)
    fp = base._history_fingerprint(session.chat[:12])
    base._READY_COMPACTIONS['cache-1h'] = (12, fp, '1h cached summary')

    # 10 minutes idle: still inside 1h TTL -> defers.
    assert await session._take_compaction(agent, now=(last_at + timedelta(minutes=10)).timestamp()) is False
    assert session.chat[0].get('type') != 'summary'

    # 61 minutes idle: expired -> folds.
    assert await session._take_compaction(agent, now=(last_at + timedelta(minutes=61)).timestamp()) is True
    assert session.chat[0]['type'] == 'summary'


@pytest.mark.asyncio
async def test_hard_limit_forces_fold_even_with_warm_cache(_clean_compaction_state):
    # usable = 16_000, hard limit (90%) = 14_400
    llm = _llm(provider='anthropic', model='claude-haiku-4-5', context_window=20_000, max_tokens=2_000)
    agent = Agent(name='A', llm=llm, system_prompt='sys')
    last_at = datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC)
    # 10 turns * 6000 chars = 60_000 chars ~= 15_000 tokens (>= 14_400 hard limit).
    session = _long_session('cache-hard', turns=10, chars=3000, last_turn_at=last_at)
    fp = base._history_fingerprint(session.chat[:12])
    base._READY_COMPACTIONS['cache-hard'] = (12, fp, 'hard pressure summary')

    # Only 10s idle (cache very warm), but hard limit forces immediate fold.
    assert await session._take_compaction(agent, now=(last_at + timedelta(seconds=10)).timestamp()) is True
    assert session.chat[0]['type'] == 'summary'
    assert 'hard pressure summary' in session.chat[0]['content']


@pytest.mark.asyncio
async def test_1m_claude_400k_mode_defers_when_warm_and_folds_at_hard_ceiling(_clean_compaction_state):
    # 1M Claude compacts at 400k (soft trigger = 366k, hard limit clamped at 400k cap — never 500k).
    claude_1m = _llm(provider='anthropic', model='claude-sonnet-5-5', context_window=1_000_000, max_tokens=32_000)
    assert compaction._compact_trigger(claude_1m, base.COMPACT_THRESHOLD) == 366_000
    assert compaction._compact_hard_limit(claude_1m) == 400_000

    last_at = datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC)
    session = _long_session('claude-1m', turns=6, chars=500, last_turn_at=last_at)
    # Between soft trigger (366k) and 400k cap while warm -> defer.
    session.token_usage = {
        'context': {'tokens': 380_000, 'window': 1_000_000, 'provider': 'anthropic', 'model': 'claude-sonnet-5-5'},
    }
    assert compaction.should_defer_compaction(session, claude_1m, now=(last_at + timedelta(seconds=30)).timestamp()) is True

    # At or above the 400k cap -> must fold immediately even while warm.
    session.token_usage['context']['tokens'] = 400_000
    assert compaction.should_defer_compaction(session, claude_1m, now=(last_at + timedelta(seconds=30)).timestamp()) is False

    session.token_usage['context']['tokens'] = 420_000
    assert compaction.should_defer_compaction(session, claude_1m, now=(last_at + timedelta(seconds=30)).timestamp()) is False

    # When the usable 90% model ceiling is lower than 400k, the safer ceiling wins.
    claude_420k = _llm(provider='anthropic', model='claude-sonnet-5-5', context_window=420_000, max_tokens=32_000)
    assert compaction._compact_hard_limit(claude_420k) == (420_000 - 34_000) * compaction.COMPACT_HARD_THRESHOLD


@pytest.mark.asyncio
async def test_model_switch_folds_immediately_without_deferring(_clean_compaction_state):
    llm = _llm(provider='anthropic', model='claude-haiku-4-5', context_window=20_000, max_tokens=2_000)
    agent = Agent(name='A', llm=llm, system_prompt='sys')
    last_at = datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC)
    session = _long_session('cache-switch', turns=10, chars=2500, last_turn_at=last_at)
    # Previous turn ran on OpenAI, so Anthropic's prompt cache is cold.
    session.token_usage = {
        'context': {'tokens': 12_000, 'window': 128_000, 'provider': 'openai', 'model': 'gpt-5.4'},
    }
    fp = base._history_fingerprint(session.chat[:12])
    base._READY_COMPACTIONS['cache-switch'] = (12, fp, 'switched model summary')

    assert await session._take_compaction(agent, now=(last_at + timedelta(seconds=15)).timestamp()) is True
    assert session.chat[0]['type'] == 'summary'


# --- 3. Background compaction for Codex, Claude Code, and OpenCode -----------


def _no_api_keys(monkeypatch) -> None:
    from cognitrix.config import settings

    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, _provider: '')
    monkeypatch.setattr('cognitrix.providers.saved_keys.get_saved_key', lambda _provider: '')


def _make_fake_cli(tmp_path: Path, name: str, body: str) -> str:
    script = tmp_path / name
    script.write_text(f'#!{sys.executable}\n{textwrap.dedent(body)}\n', encoding='utf-8')
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(script)


def test_background_compaction_target_prefers_healthy_api_first(monkeypatch):
    from cognitrix.config import settings

    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: 'sk-test' if p == 'openai' else '')
    monkeypatch.setattr(harness, 'find_program', lambda _k: '/fake/codex')
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    codex_llm = LLM(provider='codex', model='gpt-6.2-sol')
    target, mode, why = side.background_compaction_target(codex_llm)
    assert mode == 'api' and why == ''
    assert target.provider == 'openai' and target.model == 'gpt-6.2-sol'


def test_background_compaction_target_falls_back_to_cli_without_api_key(monkeypatch):
    _no_api_keys(monkeypatch)
    monkeypatch.setattr(harness, 'find_program', lambda k: f'/fake/{k}')
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    for provider, model in (
        ('claude-code', 'claude-sonnet-5-5'),
        ('opencode', 'anthropic/claude-sonnet-5-5'),
    ):
        cli_llm = LLM(provider=provider, model=model)
        # Wave 1: background_llm falls back to HeadlessHarnessLLM on trusted local hosts without API keys.
        bg, bg_why = side.background_llm(cli_llm)
        assert bg is not None and getattr(bg, 'is_headless_harness', False) is True and bg_why == ''
        target, mode, why = side.background_compaction_target(cli_llm)
        assert mode == 'cli' and why == '' and target is cli_llm

    # Codex CLI has no verified tool-free/no-shell flag, so it must NOT fall back to CLI.
    codex_llm = LLM(provider='codex', model='gpt-6.2-sol')
    ok, reason = harness.can_background_summarize('codex')
    assert ok is False and 'tool-free' in reason
    target, mode, why = side.background_compaction_target(codex_llm)
    assert target is None and mode == 'none' and 'tool-free' in why

    # Denied host process mode blocks CLI fallback cleanly for supported harnesses.
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.DENY)
    target, mode, why = side.background_compaction_target(LLM(provider='claude-code', model='claude-sonnet-5-5'))
    assert target is None and mode == 'none' and 'desktop app' in why


def test_build_background_summary_commands_enforce_isolation_and_no_tools():
    built = harness.build_background_summary_command(
        'claude-code', '/bin/claude', model='claude-haiku-5-5', cwd='/tmp/empty',
    )
    assert built is not None
    argv, env = built
    assert argv[:2] == ['/bin/claude', '-p']
    assert '--permission-mode' in argv and argv[argv.index('--permission-mode') + 1] == 'plan'
    assert '--tools' in argv and argv[argv.index('--tools') + 1] == ''
    assert '--strict-mcp-config' in argv
    assert '--setting-sources' in argv and argv[argv.index('--setting-sources') + 1] == ''
    assert '--no-session-persistence' in argv
    assert '--disable-slash-commands' in argv
    assert argv[argv.index('--model') + 1] == 'claude-haiku-5-5'
    assert env == {}

    # Codex has no verified tool-free flag: must return None rather than a read-only shell command.
    assert harness.build_background_summary_command(
        'codex', '/bin/codex', model='gpt-6.2-sol', cwd='/tmp/empty',
    ) is None

    built = harness.build_background_summary_command(
        'opencode', '/bin/opencode', model='anthropic/claude-sonnet-5-5', cwd='/tmp/empty',
    )
    assert built is not None
    argv, env = built
    assert argv[:4] == ['/bin/opencode', 'run', '--format', 'json']
    assert '--pure' in argv
    assert argv[argv.index('--dir') + 1] == '/tmp/empty'
    assert argv[argv.index('-m') + 1] == 'anthropic/claude-sonnet-5-5'
    perms = json.loads(env['OPENCODE_CONFIG_CONTENT'])['permission']
    assert perms['*'] == 'deny' and perms['edit'] == 'deny' and perms['bash'] == 'deny'
    assert perms['webfetch'] == 'deny' and perms['external_directory'] == 'deny'


@pytest.mark.asyncio
async def test_codex_background_summarize_returns_none_and_never_spawns(monkeypatch):
    monkeypatch.setattr(harness, 'find_program', lambda k: '/fake/codex' if k == 'codex' else None)
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    def fail_spawn(*args, **kwargs):
        raise AssertionError('Codex CLI must never be spawned for untrusted chat compaction')

    monkeypatch.setattr(harness, '_spawn', fail_spawn)

    result = await harness.background_summarize(
        LLM(provider='codex', model='gpt-6.2-sol'),
        [{'role': 'user', 'content': 'Summarize this untrusted chat'}],
    )
    assert result is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'provider,model,events_json',
    [
        (
            'claude-code',
            'claude-sonnet-5-5',
            [
                {'type': 'system', 'subtype': 'init', 'session_id': 'tmp-s', 'model': 'claude-sonnet-5-5'},
                {
                    'type': 'result',
                    'subtype': 'success',
                    'session_id': 'tmp-s',
                    'result': 'Claude Code isolated summary',
                    'usage': {'input_tokens': 100, 'cache_read_input_tokens': 400, 'output_tokens': 50},
                },
            ],
        ),
        (
            'opencode',
            'anthropic/claude-sonnet-5-5',
            [
                {'type': 'text', 'sessionID': 'tmp-o', 'part': {'text': 'OpenCode isolated summary'}},
                {
                    'type': 'step_finish',
                    'sessionID': 'tmp-o',
                    'part': {'tokens': {'input': 200, 'output': 50, 'reasoning': 0, 'cache': {'read': 300, 'write': 0}}},
                },
            ],
        ),
    ],
)
async def test_cli_background_compaction_end_to_end(
    tmp_path, monkeypatch, _clean_compaction_state, provider, model, events_json,
):
    from cognitrix.config import settings

    await _init_db(tmp_path)
    _no_api_keys(monkeypatch)
    monkeypatch.setattr(settings, 'workdir', tmp_path / 'workdir')
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    capture = tmp_path / f'capture-{provider}.json'
    fake_bin = _make_fake_cli(
        tmp_path,
        f'fake-{provider}',
        f"""
        import json, os, sys
        stdin_data = sys.stdin.read()
        with open({str(capture)!r}, 'w', encoding='utf-8') as fh:
            json.dump({{
                'cwd': os.getcwd(),
                'argv': sys.argv,
                'stdin': stdin_data,
                'opencode_cfg': os.environ.get('OPENCODE_CONFIG_CONTENT', ''),
                'cwd_files': os.listdir(os.getcwd()),
            }}, fh)
        for ev in {events_json!r}:
            print(json.dumps(ev), flush=True)
        """,
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_bin if k == provider else None)

    cli_llm = LLM(provider=provider, model=model, context_window=3000, max_tokens=500)
    agent = Agent(name='CLI', llm=cli_llm, system_prompt='sys')
    sid = f'cli-bg-{provider}'
    session = _long_session(sid)

    session._compact_later(agent)
    assert sid in base._COMPACTING
    await base._COMPACTING[sid]

    # Summary stored in memory AND DB.
    assert sid in base._READY_COMPACTIONS
    row = await ReadyCompaction.find_one({'session_id': sid})
    assert row is not None and 'isolated summary' in row.summary

    # Verify isolation: ran in empty temp dir that was deleted after completion, never touched harness_sessions.json.
    info = json.loads(capture.read_text(encoding='utf-8'))
    assert f'cognitrix-compact-{provider}-' in Path(info['cwd']).name
    assert info['cwd_files'] == []
    assert not Path(info['cwd']).exists()
    assert 'Do not call any tools' in info['stdin']
    assert 'Summarize this conversation history' in info['stdin']
    assert not (tmp_path / 'workdir' / 'harness_sessions.json').exists()

    # Folding consumes summary and records CLI token usage.
    session.token_usage = {'models': {}}
    assert await session._take_compaction() is True
    assert 'isolated summary' in session.chat[0]['content']
    assert sum(r['prompt_tokens'] for r in session.token_usage['models'].values()) == 500
    assert sum(r['completion_tokens'] for r in session.token_usage['models'].values()) == 50


@pytest.mark.asyncio
async def test_cli_background_compaction_api_preferred_skips_cli_spawn(tmp_path, monkeypatch, _clean_compaction_state):
    from cognitrix.config import settings

    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: 'sk-key' if p == 'anthropic' else '')
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    def fail_cli(*args, **kwargs):
        raise AssertionError('CLI background summarizer should not run when API fallback succeeds')

    monkeypatch.setattr(harness, 'background_summarize', fail_cli)

    async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
        assert llm.provider == 'anthropic'
        r = LLMResponse()
        r.add_chunk('api fallback summary')
        return r

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))

    cli_llm = LLM(provider='claude-code', model='claude-sonnet-5-5', context_window=3000, max_tokens=500)
    agent = Agent(name='CLI', llm=cli_llm, system_prompt='sys')
    session = _long_session('api-first-1')

    session._compact_later(agent)
    await base._COMPACTING['api-first-1']
    assert await session._take_compaction() is True
    assert 'api fallback summary' in session.chat[0]['content']


@pytest.mark.asyncio
async def test_cli_background_summarize_timeout_kills_process_and_cleans_temp_dir(tmp_path, monkeypatch):
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    marker = tmp_path / 'timeout-marker.json'
    fake_bin = _make_fake_cli(
        tmp_path,
        'slow-claude',
        f"""
        import json, os, time
        with open({str(marker)!r}, 'w', encoding='utf-8') as fh:
            json.dump({{'pid': os.getpid(), 'cwd': os.getcwd()}}, fh)
        time.sleep(60)
        """,
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_bin if k == 'claude-code' else None)

    cli_llm = LLM(provider='claude-code', model='claude-sonnet-5-5')
    with pytest.raises(TimeoutError):
        await harness.background_summarize(
            cli_llm,
            [{'role': 'user', 'content': 'Summarize this'}],
            timeout=0.35,
        )

    assert marker.exists()
    info = json.loads(marker.read_text(encoding='utf-8'))
    assert not Path(info['cwd']).exists()
    with pytest.raises(ProcessLookupError):
        os.kill(info['pid'], 0)


@pytest.mark.asyncio
async def test_cli_background_summarize_cleanup_does_not_block_event_loop(tmp_path, monkeypatch):
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    fake_bin = _make_fake_cli(
        tmp_path,
        'quick-claude',
        """
        import json, sys
        _ = sys.stdin.read()
        print(json.dumps({'type': 'result', 'subtype': 'success', 'result': 'clean summary'}), flush=True)
        """,
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_bin if k == 'claude-code' else None)

    # Simulate slow cleanup in _stop / rmtree and confirm an event-loop heartbeat still advances.
    orig_stop = harness._stop
    orig_rmtree = harness.shutil.rmtree

    def slow_stop(proc):
        time.sleep(0.12)
        return orig_stop(proc)

    def slow_rmtree(path, *args, **kwargs):
        time.sleep(0.12)
        return orig_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(harness, '_stop', slow_stop)
    monkeypatch.setattr(harness.shutil, 'rmtree', slow_rmtree)

    ticks = 0
    done = False

    async def heartbeat():
        nonlocal ticks
        while not done:
            ticks += 1
            await asyncio.sleep(0.02)

    hb = asyncio.create_task(heartbeat())
    try:
        summary = await harness.background_summarize(
            LLM(provider='claude-code', model='claude-sonnet-5-5'),
            [{'role': 'user', 'content': 'Summarize'}],
        )
    finally:
        done = True
        await hb

    assert summary == 'clean summary'
    assert ticks >= 4


@pytest.mark.asyncio
async def test_cli_background_summarize_cancel_kills_process_and_cleans_temp_dir(tmp_path, monkeypatch):
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    marker = tmp_path / 'cancel-marker.json'
    fake_bin = _make_fake_cli(
        tmp_path,
        'hanging-claude',
        f"""
        import json, os, time
        with open({str(marker)!r}, 'w', encoding='utf-8') as fh:
            json.dump({{'pid': os.getpid(), 'cwd': os.getcwd()}}, fh)
        time.sleep(60)
        """,
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_bin if k == 'claude-code' else None)

    cli_llm = LLM(provider='claude-code', model='claude-sonnet-5-5')
    task = asyncio.create_task(
        harness.background_summarize(
            cli_llm,
            [{'role': 'user', 'content': 'Summarize this'}],
            timeout=30.0,
        )
    )
    deadline = time.monotonic() + 5.0
    while not marker.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert marker.exists()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    info = json.loads(marker.read_text(encoding='utf-8'))
    assert not Path(info['cwd']).exists()
    with pytest.raises(ProcessLookupError):
        os.kill(info['pid'], 0)


@pytest.mark.asyncio
async def test_inflight_compaction_invalidated_does_not_persist(tmp_path, monkeypatch, _clean_compaction_state):
    await _init_db(tmp_path)
    agent = Agent(name='A', llm=_llm(context_window=3000), system_prompt='sys')
    session = _long_session('inflight-clear')
    await session.save()
    started = asyncio.Event()
    gate = asyncio.Event()

    async def slow_generate(llm, prompt, stream=False, tools=None, **kw):
        started.set()
        await gate.wait()
        r = LLMResponse()
        r.add_chunk('stale inflight summary')
        return r

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(slow_generate))

    session._compact_later(agent)
    await asyncio.wait_for(started.wait(), timeout=2.0)
    task = base._COMPACTING['inflight-clear']

    # Clearing the session cancels in-flight compaction and bumps invalidation generation.
    session.chat = []
    await session.save()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert 'inflight-clear' not in base._READY_COMPACTIONS
    assert await ReadyCompaction.find_one({'session_id': 'inflight-clear'}) is None


@pytest.mark.asyncio
async def test_api_fallback_failure_falls_back_to_isolated_cli(tmp_path, monkeypatch, _clean_compaction_state):
    from cognitrix.config import settings

    await _init_db(tmp_path)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: 'sk-key' if p == 'anthropic' else '')
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    api_attempts = []

    async def failing_api(llm, prompt, stream=False, tools=None, **kw):
        api_attempts.append(llm.provider)
        return LLMResponse(llm_response='Error: rate limited', error='Error: 429 rate limited')

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(failing_api))

    fake_bin = _make_fake_cli(
        tmp_path,
        'fallback-claude',
        """
        import json, sys
        _ = sys.stdin.read()
        print(json.dumps({'type': 'result', 'subtype': 'success', 'result': 'CLI secondary fallback summary'}), flush=True)
        """,
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_bin if k in ('claude-code', 'codex') else None)

    claude_llm = LLM(provider='claude-code', model='claude-sonnet-5-5', context_window=3000, max_tokens=500)
    agent = Agent(name='Claude', llm=claude_llm, system_prompt='sys')
    session = _long_session('cli-secondary-1')

    session._compact_later(agent)
    await base._COMPACTING['cli-secondary-1']

    assert api_attempts == ['anthropic']
    assert await session._take_compaction() is True
    assert 'CLI secondary fallback summary' in session.chat[0]['content']

    # Codex must NEVER fall back to Codex CLI even when its OpenAI API summarizer fails.
    api_attempts.clear()
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: 'sk-key' if p == 'openai' else '')
    codex_llm = LLM(provider='codex', model='gpt-6.2-sol', context_window=3000, max_tokens=500)
    codex_agent = Agent(name='Codex', llm=codex_llm, system_prompt='sys')
    codex_session = _long_session('cli-secondary-codex')

    codex_session._compact_later(codex_agent)
    await base._COMPACTING['cli-secondary-codex']

    assert api_attempts == ['openai']
    assert await codex_session._take_compaction() is False
    assert await ReadyCompaction.find_one({'session_id': 'cli-secondary-codex'}) is None


@pytest.mark.asyncio
async def test_cli_background_summarize_reject_on_error_discards_partial_opencode_output(tmp_path, monkeypatch):
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    cli_llm = LLM(provider='opencode', model='anthropic/claude-sonnet-5-5')
    prompt = [{'role': 'user', 'content': 'Check this work'}]

    # 1. Partial text followed by an OpenCode error event (even with exit code 0).
    err_events = [
        {'type': 'text', 'sessionID': 'tmp-err', 'part': {'text': 'I will check the result against the brief'}},
        {'type': 'error', 'sessionID': 'tmp-err', 'error': {'data': {'message': 'Upstream stream interrupted'}}},
    ]
    fake_err_bin = _make_fake_cli(
        tmp_path,
        'fake-opencode-err',
        f"""
        import json, sys
        _ = sys.stdin.read()
        for ev in {err_events!r}:
            print(json.dumps(ev), flush=True)
        """,
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_err_bin if k == 'opencode' else None)

    assert await harness.background_summarize(cli_llm, prompt) == 'I will check the result against the brief'
    assert await harness.background_summarize(cli_llm, prompt, reject_on_error=True) == ''

    # 2. Partial text followed by a non-zero exit code without an error event.
    exit_events = [
        {'type': 'text', 'sessionID': 'tmp-exit', 'part': {'text': 'PASS'}},
    ]
    fake_exit_bin = _make_fake_cli(
        tmp_path,
        'fake-opencode-exit',
        f"""
        import json, sys
        _ = sys.stdin.read()
        for ev in {exit_events!r}:
            print(json.dumps(ev), flush=True)
        sys.stderr.write('unexpected disconnect\\n')
        sys.exit(1)
        """,
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_exit_bin if k == 'opencode' else None)

    assert await harness.background_summarize(cli_llm, prompt) == 'PASS'
    assert await harness.background_summarize(cli_llm, prompt, reject_on_error=True) == ''
