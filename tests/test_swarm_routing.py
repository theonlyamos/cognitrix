# ruff: noqa: F811  (pytest fixtures imported from test_swarms)
"""Swarm workers with their own model, effort and tools, and what keeps them cheap.

Temporary workers, the model menu across providers, effort, tool sets, the
per-worker token cap, cost-weighted budgets, the fallback when a picked model
fails, the shared fetch cache, summaries the lead can act on, and the
cache-friendly start of workers that share a prompt.
"""
import asyncio
from types import SimpleNamespace

import pytest

from tests.test_swarms import BOSS, _call, _lead, _settle, _swarm_id, db, world  # noqa: F401


def _tool(name, category='system'):
    return SimpleNamespace(name=name, category=category)


LEAD_TOOLS = [_tool(n) for n in ('Read', 'Glob', 'Grep', 'Edit', 'Write', 'Bash', 'Webfetch', 'Search',
                                 'Memory', 'Follow Up Later', 'Search Chats', 'Find Tools', 'Run Code',
                                 'Search Knowledge', 'Spawn Workers', 'Swarm')]


@pytest.fixture
def keys(monkeypatch):
    """Anthropic, Google and OpenRouter have keys; prices are known."""
    from cognitrix.providers import catalog
    from cognitrix.usage import pricing

    usable = {'anthropic', 'google', 'openrouter'}
    monkeypatch.setattr(catalog, '_usable', lambda provider, model='': provider in usable)
    prices = {
        'anthropic/claude-haiku-5.5': {'prompt': 1e-6, 'completion': 5e-6, 'cache_read': 1e-7},
        'anthropic/claude-sonnet-5.6': {'prompt': 3e-6, 'completion': 15e-6, 'cache_read': 3e-7},
        'anthropic/claude-opus-5.6': {'prompt': 5e-6, 'completion': 25e-6, 'cache_read': 5e-7},
        'google/gemini-3.5-flash-lite': {'prompt': 1e-7, 'completion': 4e-7},
        'google/gemini-4-hydrogen': {'prompt': 3e-7, 'completion': 2.5e-6},
        'google/gemini-4-carbon': {'prompt': 4e-6, 'completion': 20e-6},
        'google/gemini-4-neon': {'prompt': 3e-6, 'completion': 15e-6},
    }
    monkeypatch.setitem(pricing._cache, 'prices', prices)
    return usable


@pytest.fixture
def picked(monkeypatch):
    """A picked model is a stand-in, not a real client."""
    from cognitrix.providers import base as providers

    monkeypatch.setattr(providers, 'build_turn_llm', lambda base, provider, model: SimpleNamespace(
        id='picked', provider=provider, model=model))


# --- the model menu -------------------------------------------------------------

def test_the_menu_lists_only_what_can_run_and_prefers_the_makers_route(keys):
    from cognitrix.providers import catalog

    lead = SimpleNamespace(provider='anthropic', model='claude-opus-5-6')
    menu = catalog.menu(lead)
    names = [c.name for c in menu]
    assert 'anthropic/claude-haiku-5-5' in names and 'google/gemini-4-neon' in names
    assert not any(n.startswith('openai/') for n in names)
    # OpenRouter's copy of a maker's model only when the maker can't be used.
    assert 'openrouter/anthropic/claude-sonnet-5.6' not in names
    assert 'openrouter/x-ai/grok-4.7' in names
    haiku = next(c for c in menu if c.model == 'claude-haiku-5-5')
    assert haiku.price_in == 1.0 and haiku.price_out == 5.0
    text = catalog.menu_text(menu)
    assert 'claude-haiku-5-5' in text and '$ per 1M' in text
    # The person can keep workers off a provider.
    assert not any(c.provider == 'google' for c in catalog.menu(lead, rules={'blocked': ['google']}))
    # The lead's own route is not put back when the rules keep workers off it.
    assert {c.provider for c in catalog.menu(lead, rules={'only': ['google']})} == {'google'}


def test_picks_by_kind_size_and_maker(keys):
    from cognitrix.providers import catalog

    menu = catalog.menu(None)
    extract = catalog.pick_for_kind(menu, 'extract')
    assert extract.size == 'small' and extract.model == 'gemini-3.5-flash-lite'  # the cheapest small one
    # Price comes before the lead's maker: a cheaper model wins over the lead's own.
    assert catalog.pick_for_kind(menu, 'extract', lead_provider='anthropic').model == 'gemini-3.5-flash-lite'
    review = catalog.pick_for_kind(menu, 'review', lead_provider='anthropic')
    # A reviewer from another maker than the lead's.
    assert review.size == 'large' and review.provider != 'anthropic'
    code = catalog.pick_for_kind(menu, 'code', lead_provider='anthropic')
    assert code.size == 'medium' and 'coding' in code.tags
    assert catalog.close_matches('gemini-4-neo', menu)[0] == 'google/gemini-4-neon'
    assert catalog.kind_of('Summarize') == 'extract' and catalog.kind_of('nonsense') == ''


def test_parse_model_takes_sizes_other_providers_and_bare_names(keys):
    from cognitrix.providers import catalog
    from cognitrix.swarms import service

    llm = SimpleNamespace(provider='anthropic', model='claude-opus-5-6')
    menu = catalog.menu(llm)
    assert service.parse_model('same', llm, menu) == {}
    small = service.parse_model('small', llm, menu)
    assert small['model'] in ('gemini-3.5-flash-lite', 'gemini-4-hydrogen', 'claude-haiku-5-5')
    assert service.parse_model('google/gemini-4-carbon', llm, menu) == {'provider': 'google', 'model': 'gemini-4-carbon'}
    # A bare name another provider serves goes to that provider.
    assert service.parse_model('gemini-4-neon', llm, menu) == {'provider': 'google', 'model': 'gemini-4-neon'}
    assert service.parse_model('claude-sonnet-5-6', llm, menu) == {'provider': 'anthropic', 'model': 'claude-sonnet-5-6'}


def test_effort_follows_kind_and_what_the_model_takes():
    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmSettings

    settings = SwarmSettings(user_id='u1')
    lead = SimpleNamespace(id='lead')
    spec = service.WorkerSpec(brief='x', kind='review')
    assert service.pick_effort(spec, lead, lead, settings, {}) == 'high'
    spec = service.WorkerSpec(brief='x', kind='extract')
    assert service.pick_effort(spec, lead, lead, settings, {}) == 'low'
    # A reader with no kind thinks at medium; an editor keeps its agent's own.
    assert service.pick_effort(service.WorkerSpec(brief='x'), lead, lead, settings, {}) == 'medium'
    assert service.pick_effort(service.WorkerSpec(brief='x', may_edit=True), lead, lead, settings, {}) == ''
    # A saved agent keeps its own effort unless the lead names one.
    other = SimpleNamespace(id='other')
    assert service.pick_effort(service.WorkerSpec(brief='x', kind='review'), other, lead, settings, {}) == ''
    # xhigh on a model that tops out at high becomes high; a model with no effort setting gets none.
    spec = service.WorkerSpec(brief='x', effort='xhigh')
    assert service.pick_effort(spec, lead, lead, settings, {'provider': 'google', 'model': 'gemini-4-carbon'}) == 'high'
    assert service.pick_effort(spec, lead, lead, settings, {'provider': 'bedrock', 'model': 'global.amazon.ergo-1.0'}) == ''


# --- tool sets ------------------------------------------------------------------

def test_tool_sets_come_from_the_leads_tools_and_leave_personal_ones_out():
    from cognitrix.swarms import tool_sets

    tools, missing = tool_sets.select(LEAD_TOOLS, ['web'], temporary=True)
    names = {t.name for t in tools}
    assert names == {'Webfetch', 'Search', 'Find Tools', 'Run Code'}
    assert missing == []
    # Asking for a tool the lead does not have is reported, not granted.
    tools, missing = tool_sets.select(LEAD_TOOLS, ['web', 'Pay', 'computer'], temporary=True)
    assert 'Pay' not in {t.name for t in tools} and 'pay' in missing
    assert any(m.startswith('computer') for m in missing)
    # No tools named: everything but personal and lead-only tools.
    tools, _ = tool_sets.select(LEAD_TOOLS, [], may_edit=True)
    names = {t.name for t in tools}
    assert {'Memory', 'Follow Up Later', 'Search Chats', 'Spawn Workers', 'Swarm'}.isdisjoint(names)
    assert {'Edit', 'Bash', 'Read'} <= names
    # may_edit no longer takes tools away: a worker asked for code can edit files.
    tools, _ = tool_sets.select(LEAD_TOOLS, ['code'], may_edit=False)
    assert {'Edit', 'Bash'} <= {t.name for t in tools}
    # A temporary worker with a kind and no tools gets that kind's sets.
    tools, _ = tool_sets.select(LEAD_TOOLS, [], kind='research', temporary=True)
    assert {t.name for t in tools} == {'Read', 'Glob', 'Grep', 'Webfetch', 'Search', 'Search Knowledge',
                                       'Find Tools', 'Run Code'}
    # A personal tool the lead names on purpose is kept.
    tools, _ = tool_sets.select(LEAD_TOOLS, ['memory', 'read'], temporary=True)
    assert 'Memory' in {t.name for t in tools}
    assert tool_sets.named_personal(['memory', 'read']) == ['memory']


# --- temporary workers ----------------------------------------------------------

async def test_a_temporary_worker_runs_with_its_own_prompt_model_effort_and_tools(db, world, keys, monkeypatch):
    from cognitrix.providers import base as providers
    from cognitrix.sessions.base import Session
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    monkeypatch.setattr(BOSS, 'tools', LEAD_TOOLS)
    monkeypatch.setattr(BOSS, 'system_prompt', 'You are Boss, the long lead prompt.')
    monkeypatch.setattr(providers, 'build_turn_llm', lambda base, provider, model: SimpleNamespace(
        id='picked', provider=provider, model=model))
    seen = {}
    fake = Session.__call__

    async def spy(self, text, agent, *args, **kwargs):
        if '## Your job' in text:
            override = providers.turn_llm_override.get()
            seen.update(prompt=agent.system_prompt, tools={t.name for t in agent.tools},
                        model=getattr(override[1], 'model', '') if override else '',
                        effort=providers.turn_reasoning_effort.get(), text=text)
        return await fake(self, text, agent, *args, **kwargs)

    monkeypatch.setattr(Session, '__call__', spy)
    await _lead()
    out = await _call(spawn_workers, title='Prices', workers=[{
        'name': 'scout', 'brief': 'Find the seat price of Acme.',
        'instructions': 'You compare vendor pricing pages. Quote exact numbers with links.',
        'kind': 'extract', 'tools': ['web'],
    }])
    sid = _swarm_id(out)
    assert 'scout [gemini-3.5-flash-lite, low effort]' in out.text
    await _settle()
    worker = (await service.workers_of(sid))[0]
    assert worker.temporary and worker.agent_id == BOSS.id and worker.kind == 'extract'
    assert worker.model['model'] == 'gemini-3.5-flash-lite' and worker.model['picked'] == 'auto' and worker.effort == 'low'
    assert worker.max_tokens == 1_000_000 and worker.status == 'done'
    # Its own short prompt, not the lead's; only web tools; the picked model and effort.
    assert 'You compare vendor pricing pages' in seen['prompt'] and 'long lead prompt' not in seen['prompt']
    assert seen['tools'] == {'Webfetch', 'Search', 'Find Tools', 'Run Code'}
    assert seen['model'] == 'gemini-3.5-flash-lite' and seen['effort'] == 'low'
    assert 'Key facts:' in seen['text'] and 'about 1,000,000 tokens' in seen['text']
    chat = await Session.get(worker.chat_id)
    assert chat.started_by['keep_tools'] == []


async def test_saved_agents_keep_their_model_and_a_bad_model_names_close_matches(db, world, keys, picked):
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    await _lead()
    sid = _swarm_id(await _call(spawn_workers, workers=[{'brief': 'look', 'role': 'Researcher'}]))
    await _settle()
    worker = (await service.workers_of(sid))[0]
    assert worker.model == {} and worker.effort == '' and not worker.temporary

    bad = await _call(spawn_workers, workers=[{'brief': 'look', 'model': 'openai/gpt-6.2-sol'}])
    assert bad.status in ('failure', 'error') and 'no working key' in bad.text and 'action "models"' in bad.text


async def test_settings_and_the_agent_page_pick_worker_models(db, world, keys, picked, monkeypatch):
    from fastapi import HTTPException

    from cognitrix.api.routes import swarms as routes
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    monkeypatch.setattr(routes, '_owner', lambda ctx: ctx)
    saved = await routes.put_limits(routes.Limits(worker_models={'research': 'anthropic/claude-haiku-5-5'},
                                                  worker_effort='high', reader_cap=0), ctx='u1')
    assert saved['worker_models'] == {'research': 'anthropic/claude-haiku-5-5'} and saved['reader_cap'] == 0
    with pytest.raises(HTTPException):
        await routes.put_limits(routes.Limits(worker_models={'dancing': 'x'}), ctx='u1')
    with pytest.raises(HTTPException):
        await routes.put_limits(routes.Limits(blocked_providers=['nowhere']), ctx='u1')

    await _lead()
    sid = _swarm_id(await _call(spawn_workers, workers=[{'brief': 'look', 'kind': 'research'}]))
    await _settle()
    worker = (await service.workers_of(sid))[0]
    assert worker.model['model'] == 'claude-haiku-5-5' and worker.model['picked'] == 'settings'
    assert worker.effort == 'high' and worker.max_tokens == 0

    # The lead agent's helpers' model (its agent page) when Settings names none.
    monkeypatch.setattr(BOSS, 'sub_agent_model', 'google/gemini-4-neon', raising=False)
    sid = _swarm_id(await _call(spawn_workers, workers=[{'brief': 'look', 'kind': 'code'}]))
    await _settle()
    worker = (await service.workers_of(sid))[0]
    assert worker.model['model'] == 'gemini-4-neon' and worker.model['picked'] == 'agent_page'

    menu = await routes.worker_models(ctx='u1')
    assert any(m['model'] == 'claude-haiku-5-5' for m in menu['models']) and 'review' in menu['kinds']


async def test_the_models_action_lists_the_menu(db, world, keys):
    from cognitrix.tools.swarm import swarm

    await _lead()
    out = await _call(swarm, action='models')
    assert out.status == 'success' and 'google/gemini-4-neon' in out.text and 'review = large' in out.text


async def test_a_team_lead_can_add_temporary_workers(db, world):
    from cognitrix.swarms import service

    spec = service.WorkerSpec(brief='write the release notes', instructions='You write release notes.')
    swarm = SimpleNamespace(project_id='p1', user_id='u1', id='s1')

    async def team(_swarm):
        return [SimpleNamespace(id='x', name='Builder')]

    service_plan_team = service._plan_team
    service._plan_team = team
    try:
        await service._team_only(swarm, BOSS, [spec])
    finally:
        service._plan_team = service_plan_team
    assert spec.agent is None


# --- spending ---------------------------------------------------------------------

def test_budget_counts_cache_reads_at_their_price_and_scales_to_the_lead(keys):
    from cognitrix.swarms import service

    usage = {'prompt_tokens': 10_000, 'cached_tokens': 9_000, 'completion_tokens': 500}
    opus = SimpleNamespace(provider='anthropic', model='claude-opus-5-6')
    raw, weighted, dollars = service.budget_tokens(usage, 'anthropic', 'claude-opus-5-6', opus)
    assert raw == 10_500
    assert weighted == 1_000 + 900 + 500  # cache reads at a tenth
    assert dollars == pytest.approx(1_000 * 5e-6 + 9_000 * 5e-7 + 500 * 25e-6)
    # A worker on a model a fifth of the lead's price counts a fifth.
    _raw, cheap, _ = service.budget_tokens(usage, 'anthropic', 'claude-haiku-5-5', opus)
    assert cheap == pytest.approx(weighted / 5, abs=1)
    # Unknown prices: cache reads still at a tenth, no scaling, no dollars.
    _raw, plain, cost = service.budget_tokens(usage, 'mystery', 'm', opus)
    assert plain == 2_400 and cost == 0.0


async def test_a_worker_is_told_to_wrap_up_and_stopped_past_its_cap(monkeypatch):
    from cognitrix import usage
    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmWorker

    # An API model (a coding agent CLI is never stopped: see test_swarm_wrap_up). Other
    # tests may have left a CLI noted in this shared context.
    usage.note_model('anthropic', 'claude-haiku-5-5')

    told, stopped = [], []
    monkeypatch.setattr(service, '_tell_worker', lambda sid, name, text: told.append(text) or True)
    run = SimpleNamespace(running=True)
    run.stop = lambda: (stopped.append(True), setattr(run, 'running', False))
    live = service._Live(swarm_id='s1', user_key='u1')
    live.runs['w'] = run
    worker = SwarmWorker(swarm_id='s1', user_id='u1', name='w', max_tokens=1_000)
    count = service._counter(live, SimpleNamespace(id='s1'), worker)
    count({'prompt_tokens': 600, 'completion_tokens': 0})
    assert not told
    count({'prompt_tokens': 300, 'completion_tokens': 0})
    assert not told  # 900: past the old 80% wrap-up, short of the cap
    count({'prompt_tokens': 200, 'completion_tokens': 0})
    assert len(told) == 1 and 'finish with your complete result' in told[0]
    count({'prompt_tokens': 1_400, 'completion_tokens': 0})
    await asyncio.sleep(0)
    assert stopped == [] and len(told) == 1  # 2,500: past the old 125% stop, short of 3x
    count({'prompt_tokens': 500, 'completion_tokens': 0})
    await asyncio.sleep(0)
    assert stopped == [True] and live.capped['w'] == 2
    count({'prompt_tokens': 400, 'completion_tokens': 0})
    await asyncio.sleep(0)
    assert len(told) == 1 and stopped == [True]
    # A later turn (a revision) past the cap is stopped again, and the state is kept.
    run.running = True
    count({'prompt_tokens': 10, 'completion_tokens': 0})
    await asyncio.sleep(0)
    assert stopped == [True, True] and live.capped['w'] == 2


async def test_a_capped_worker_keeps_what_it_wrote(db, world, monkeypatch):
    from cognitrix.sessions.base import Session
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    fake = Session.__call__

    async def long_turn(self, text, agent, *args, **kwargs):
        if '## Your job' not in text:
            return await fake(self, text, agent, *args, **kwargs)
        from cognitrix import usage

        self.chat = [*self.chat, {'role': 'user', 'content': text},
                     {'role': 'assistant', 'content': 'Summary:\nAnswer: half done'}]
        await Session.update_one({'id': str(self.id)}, {'chat': self.chat})
        usage.log({'prompt_tokens': 5_000, 'completion_tokens': 0})
        await asyncio.sleep(5)

    monkeypatch.setattr(Session, '__call__', long_turn)
    await _lead()
    sid = _swarm_id(await _call(spawn_workers, workers=[{'name': 'w', 'brief': 'look', 'max_tokens': 1_000}]))
    await _settle()
    for _ in range(100):
        worker = (await service.workers_of(sid))[0]
        if worker.status == 'done':
            break
        await asyncio.sleep(0.05)
    assert worker.status == 'done' and 'Stopped at its token cap' in open(worker.result_path).read()
    assert worker.tokens == 5_000


async def test_a_picked_model_that_fails_at_once_falls_back_to_the_agents_own(db, world, keys, monkeypatch):
    from cognitrix.providers import base as providers
    from cognitrix.sessions.base import Session
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    monkeypatch.setattr(providers, 'build_turn_llm', lambda base, provider, model: SimpleNamespace(
        id='picked', provider=provider, model=model))
    fake = Session.__call__
    models = []

    async def picky(self, text, agent, *args, **kwargs):
        override = providers.turn_llm_override.get()
        if 'report:' not in text:
            models.append(getattr(override[1], 'model', '') if override else 'own')
            if override:
                raise RuntimeError('model retired')
        return await fake(self, text, agent, *args, **kwargs)

    monkeypatch.setattr(Session, '__call__', picky)
    await _lead()
    sid = _swarm_id(await _call(spawn_workers, workers=[{'brief': 'look', 'model': 'google/gemini-4-carbon'}]))
    await _settle()
    worker = (await service.workers_of(sid))[0]
    assert models == ['gemini-4-carbon', 'own']
    assert worker.status == 'done' and 'gemini-4-carbon failed' in worker.model['fallback']
    assert service.public_worker(worker)['fallback']


@pytest.mark.parametrize('exc_kind', ['device_call', 'agent_chat', 'timeout'])
async def test_non_model_errors_do_not_trigger_model_fallback(exc_kind, db, world, keys, picked, monkeypatch):
    from cognitrix.devices.calls import CallError
    from cognitrix.providers import base as providers
    from cognitrix.sessions.agent_chats import AgentChatError
    from cognitrix.sessions.base import Session
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    errors = {
        'device_call': (CallError('timeout', 'DESKTOP-97FVSRU did not answer in time.'), 'DESKTOP-97FVSRU did not answer in time.'),
        'agent_chat': (AgentChatError('busy', 'Chat session could not be started.'), 'Chat session could not be started.'),
        'timeout': (TimeoutError(), 'Cut off at its time limit'),
    }
    exc, expected_msg = errors[exc_kind]
    fake = Session.__call__
    models = []

    async def non_model_failure(self, text, agent, *args, **kwargs):
        override = providers.turn_llm_override.get()
        if 'report:' not in text:
            models.append(getattr(override[1], 'model', '') if override else 'own')
            raise exc
        return await fake(self, text, agent, *args, **kwargs)

    monkeypatch.setattr(Session, '__call__', non_model_failure)
    await _lead()
    sid = _swarm_id(await _call(spawn_workers, workers=[{'brief': 'look', 'model': 'google/gemini-4-carbon'}]))
    await _settle()
    worker = (await service.workers_of(sid))[0]
    assert models == ['gemini-4-carbon']
    assert worker.status == 'failed'
    assert expected_msg in worker.error
    assert not (worker.model or {}).get('fallback')


@pytest.mark.parametrize('exc_kind', ['device_call', 'timeout'])
async def test_inline_non_model_errors_do_not_trigger_model_fallback(exc_kind, db, world, keys, picked, monkeypatch):
    from cognitrix.devices.calls import CallError
    from cognitrix.providers import base as providers
    from cognitrix.sessions.base import Session
    from cognitrix.swarms import service
    from cognitrix.tools.utils import ToolExecutionContext, set_execution_context
    from cognitrix.tools.swarm import spawn_workers

    errors = {
        'device_call': (CallError('timeout', 'DESKTOP-97FVSRU did not answer in time.'), 'DESKTOP-97FVSRU did not answer in time.'),
        'timeout': (TimeoutError(), 'Cut off at its time limit'),
    }
    exc, expected_msg = errors[exc_kind]
    models = []

    async def non_model_failure(self, text, agent, *args, **kwargs):
        override = providers.turn_llm_override.get()
        models.append(getattr(override[1], 'model', '') if override else 'own')
        raise exc

    monkeypatch.setattr(Session, '__call__', non_model_failure)
    set_execution_context(ToolExecutionContext(user_id='u1', agent_id=BOSS.id, task_id='t1', run_id='r1', sandbox=True))
    out = await _call(spawn_workers, workers=[{'brief': 'look', 'model': 'google/gemini-4-carbon'}])
    sid = _swarm_id(out)
    worker = (await service.workers_of(sid))[0]
    assert models == ['gemini-4-carbon']
    assert worker.status == 'failed'
    assert expected_msg in worker.error
    assert not (worker.model or {}).get('fallback')


# --- reading less ---------------------------------------------------------------

def test_summaries_shrink_as_swarms_grow_and_results_can_be_searched():
    from cognitrix.swarms import service

    assert service.summary_room(3) == service.SUMMARY_MAX_CHARS
    assert service.summary_room(40) == 1_000
    assert service.summary_room(500) == service.SUMMARY_MIN_CHARS
    reply = 'Summary:\nAnswer: yes\nKey facts: ' + 'x' * 3000 + '\n\nDetails'
    short = service.split_summary(reply, 800)
    assert short.startswith('Answer: yes') and len(short) <= 802

    text = '# Pricing\nAcme costs $10.\n## Seats\nPer seat.\n# Risks\nNone known.\nAcme again.'
    assert service.section_of(text, 'pricing').startswith('# Pricing') and 'Risks' not in service.section_of(text, 'pricing')
    assert service.section_of(text, 'seats') == '## Seats\nPer seat.'
    found = service.find_in(text, 'acme', around=5)
    assert found.count('Acme') == 2


async def test_read_result_finds_a_phrase_or_a_section(db, world):
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers, swarm

    await _lead()
    world.replies['look'] = 'Summary:\nAnswer: done\n\n# Pricing\nAcme is $10.\n# Risks\nNone.'
    sid = _swarm_id(await _call(spawn_workers, workers=[{'name': 'w', 'brief': 'look'}]))
    await _settle()
    part = await _call(swarm, action='result', worker='w', section='risks', swarm_id=sid)
    assert part.text.startswith('# Risks') and 'Acme' not in part.text
    found = await _call(swarm, action='result', worker='w', find='acme', swarm_id=sid)
    assert 'Acme is $10' in found.text
    missing = await service.read_result('u1', sid, 'w', find='globex')
    assert 'no "globex"' in missing and 'Pricing' in missing


async def test_many_results_are_merged_by_a_small_model(db, world, monkeypatch):
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    monkeypatch.setattr(service, 'DIGEST_OVER', 2)
    asked = []

    async def ask(llm, system, prompt, failed=None):
        asked.append(prompt)
        return 'merged: every item found'

    monkeypatch.setattr(service, '_ask', ask)
    from cognitrix.providers import side

    monkeypatch.setattr(side, 'background_llm', lambda llm: (llm, ''))
    monkeypatch.setattr(side, 'side_llm', lambda llm: llm)
    lead = await _lead()
    _swarm_id(await _call(spawn_workers, items=['a', 'b', 'c'], brief='look at {item}'))
    await _settle()
    report = [t for t in world.turns if t[0] == str(lead.id)][0][2]
    assert 'merged: every item found' in report and '### Workers' in report
    assert asked and '## a' in asked[0]


# --- the shared fetch cache -----------------------------------------------------

async def test_a_page_fetched_once_is_served_to_teammates(tmp_path, monkeypatch):
    import requests

    from cognitrix.swarms import fetch_cache
    from cognitrix.tools.misc import WebFetch

    calls = []

    class Response:
        is_redirect = False
        headers = {}
        text = '<html><title>Acme</title><body><p>Seats cost $10.</p></body></html>'

        def raise_for_status(self):
            return None

    def get(url, **kwargs):
        calls.append(url)
        return Response()

    monkeypatch.setattr(requests, 'get', get)
    monkeypatch.setattr('cognitrix.utils.webhooks.check_public_url', lambda *a, **k: '')

    async def fn(url):
        return str((await WebFetch.run(url)).content)

    token = fetch_cache.current.set(str(tmp_path))
    try:
        first = await fn('https://acme.example/pricing')
        second = await fn('https://acme.example/pricing')
    finally:
        fetch_cache.current.reset(token)
    assert calls == ['https://acme.example/pricing']
    assert 'Seats cost $10.' in first and 'Seats cost $10.' in second and 'saved copy' in second
    assert fetch_cache.seen(str(tmp_path)) == ['- page: https://acme.example/pricing|False (Acme)']
    # Outside a swarm nothing is kept.
    await fn('https://acme.example/pricing')
    assert len(calls) == 2


# --- workers that share a prompt start a moment apart ------------------------------

async def test_workers_sharing_a_prompt_start_after_the_first(db, world, monkeypatch):
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    monkeypatch.setattr(service, 'WARM_SECONDS', 0.3)
    await _lead()
    started = []
    world.on_turn = lambda session, text: ('## Your job' in text
                                           and started.append(asyncio.get_running_loop().time()))
    sid = _swarm_id(await _call(spawn_workers, items=['a', 'b'], brief='look at {item}'))
    await asyncio.sleep(0.6)
    await _settle()
    assert len(started) == 2 and started[1] - started[0] >= 0.2
    assert all(w.status == 'done' for w in await service.workers_of(sid))



# --- review fixes -------------------------------------------------------------------

async def test_a_kind_on_auto_uses_the_any_kind_model(db, world, keys, picked):
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    await service.save_settings('u1', {'worker_models': {'default': 'google/gemini-4-neon'}})
    await _lead()
    sid = _swarm_id(await _call(spawn_workers, workers=[{'brief': 'look', 'kind': 'research'}]))
    await _settle()
    worker = (await service.workers_of(sid))[0]
    assert worker.model['model'] == 'gemini-4-neon' and worker.model['picked'] == 'settings'


async def test_provider_rules_hold_for_a_worker_on_its_agents_own_model(db, world, keys, picked):
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    # Workers kept off Anthropic: a part that would run on the (Anthropic) agent's
    # own model gets an allowed one instead.
    await service.save_settings('u1', {'blocked_providers': ['anthropic']})
    await _lead()
    sid = _swarm_id(await _call(spawn_workers, workers=[{'brief': 'look', 'role': 'Researcher'}]))
    await _settle()
    worker = (await service.workers_of(sid))[0]
    assert worker.model['provider'] == 'google' and worker.model['picked'] == 'rules'


async def test_an_inline_worker_is_stopped_at_its_cap():
    from cognitrix import usage
    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmWorker

    # An API model (a coding agent CLI is never stopped: see test_swarm_wrap_up). Other
    # tests may have left a CLI noted in this shared context.
    usage.note_model('anthropic', 'claude-haiku-5-5')

    async def forever():
        await asyncio.sleep(10)

    live = service._Live(swarm_id='s1', user_key='u1')
    task = asyncio.get_running_loop().create_task(forever())
    live.tasks['w'] = task
    worker = SwarmWorker(swarm_id='s1', user_id='u1', name='w', max_tokens=1_000)
    count = service._counter(live, SimpleNamespace(id='s1'), worker)
    count({'prompt_tokens': 5_000, 'completion_tokens': 0})
    await asyncio.sleep(0.01)
    assert task.cancelled() and live.capped['w'] == 2


def test_a_big_page_is_kept_as_whole_json(tmp_path):
    from cognitrix.swarms import fetch_cache

    token = fetch_cache.current.set(str(tmp_path))
    try:
        fetch_cache.put('page', 'big', 'x' * (fetch_cache.MAX_TEXT + 1))
        assert fetch_cache.get('page', 'big') is None
        fetch_cache.put('page', 'ok', '{"text": "é"}')
        assert fetch_cache.get('page', 'ok') == '{"text": "é"}'
    finally:
        fetch_cache.current.reset(token)
