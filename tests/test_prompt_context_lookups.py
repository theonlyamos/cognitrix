"""The system prompt keeps a stable prefix (date last) and the pre-reply
context lookups (memories, cards, what's going on) run at the same time."""
import asyncio
from types import SimpleNamespace

import pytest

from cognitrix.common.clock import date_line


def _session(**kw):
    base = dict(user_id='u1', id='s1', chat=[{'role': 'user', 'type': 'text', 'content': 'hello'}],
                started_by=None, task_id=None, incognito=False, public_link_id=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _manager():
    from cognitrix.memory.hybrid_context import HybridContextManager

    mgr = HybridContextManager.__new__(HybridContextManager)

    async def short_term(_a, _s):
        return [{'role': 'system', 'content': 'ignored'}, {'role': 'user', 'content': 'hello'}]

    mgr.short_term = SimpleNamespace(build_prompt=short_term)
    return mgr


def _agent():
    return SimpleNamespace(formatted_system_prompt=lambda: 'You are the lead.\n\n' + date_line(),
                           id='a1', memory={})


def _patch_lookups(monkeypatch, memories, cards_, awareness):
    from cognitrix.assistant import signals
    from cognitrix.memory import cards, saved

    monkeypatch.setattr(saved, 'prompt_block', memories)
    monkeypatch.setattr(cards, 'prompt_block', cards_)
    monkeypatch.setattr(signals, 'awareness_block', awareness)


def test_the_date_is_the_last_line_of_the_agents_prompt(monkeypatch):
    from cognitrix.agents.base import AgentManager

    agent = SimpleNamespace(system_prompt='You are {name}.', name='Lead', sub_agents=[], tools=[],
                            llm=SimpleNamespace(supports_tool_use=True))
    manager = AgentManager(agent)
    monkeypatch.setattr(AgentManager, '_format_skills_string', lambda self: 'Available Skills: x')
    prompt = manager.formatted_system_prompt()
    assert prompt == 'You are Lead.\n\nAvailable Skills: x\n\n' + date_line()


@pytest.mark.asyncio
async def test_lookups_run_at_the_same_time_and_keep_their_order(monkeypatch):
    started = 0
    all_started = asyncio.Event()

    async def wait_for_the_others():
        nonlocal started
        started += 1
        if started == 3:
            all_started.set()
        # One after another this would never see the other two start.
        await asyncio.wait_for(all_started.wait(), timeout=2)

    async def memories(*_a, **_k):
        await wait_for_the_others()
        return 'MEMORIES'

    async def cards_(*_a, **_k):
        await wait_for_the_others()
        return 'CARDS'

    async def awareness(*_a, **_k):
        await wait_for_the_others()
        return 'AWARENESS'

    _patch_lookups(monkeypatch, memories, cards_, awareness)
    prompt = await _manager().build_prompt(_agent(), _session())
    assert prompt[0]['content'] == (
        'You are the lead.\n\n' + date_line() + '\n\nMEMORIES\n\nCARDS\n\nAWARENESS')


@pytest.mark.asyncio
async def test_one_failed_lookup_leaves_the_others_in(monkeypatch):
    async def memories(*_a, **_k):
        raise RuntimeError('store down')

    async def cards_(*_a, **_k):
        return 'CARDS'

    async def awareness(*_a, **_k):
        return 'AWARENESS'

    _patch_lookups(monkeypatch, memories, cards_, awareness)
    prompt = await _manager().build_prompt(_agent(), _session())
    assert prompt[0]['content'].endswith(date_line() + '\n\nCARDS\n\nAWARENESS')


@pytest.mark.asyncio
async def test_the_cached_prefix_leaves_out_the_date(monkeypatch):
    from cognitrix.providers.base import stable_system_prefix

    async def nothing(*_a, **_k):
        return ''

    _patch_lookups(monkeypatch, nothing, nothing, nothing)
    token = stable_system_prefix.set('')
    try:
        prompt = await _manager().build_prompt(_agent(), _session())
        stable = stable_system_prefix.get()
    finally:
        stable_system_prefix.reset(token)
    assert stable == 'You are the lead.'
    assert prompt[0]['content'] == stable + '\n\n' + date_line()


@pytest.mark.asyncio
async def test_a_swarm_worker_skips_the_lookups(monkeypatch):
    async def boom(*_a, **_k):
        raise AssertionError('should not be called')

    _patch_lookups(monkeypatch, boom, boom, boom)
    prompt = await _manager().build_prompt(_agent(), _session(started_by={'swarm_id': 'w'}))
    assert prompt[0]['content'] == 'You are the lead.\n\n' + date_line()
