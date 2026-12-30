"""Agents switch their own chat's model (Switch Model, providers/chat_model.py)."""
from types import SimpleNamespace

import pytest

from cognitrix.providers import base, catalog, chat_model, harness


def _agent(provider='openai', model='gpt-6.2-sol', agent_id='a1'):
    llm = base.LLM(provider=provider, model=model, api_key='sk-test', base_url='https://api.openai.com/v1')
    return SimpleNamespace(id=agent_id, name='Helper', llm=llm, tools=[])


def _session(value=None):
    return SimpleNamespace(id='s1', chat_model=value)


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    # OpenAI and Anthropic have keys; Google has none; Claude Code is installed.
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-ant-test')
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-test')
    monkeypatch.setattr(catalog, '_usable', lambda provider, model='': provider in ('openai', 'anthropic'))
    monkeypatch.setattr(harness, 'installed', lambda: {'claude-code': '/bin/claude'})
    # The desktop app's engine: coding agent CLIs may run here.
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    token = base.turn_llm_override.set(None)
    yield
    base.turn_llm_override.reset(token)


def _now(agent):
    llm = base.effective_turn_llm(agent.llm)
    return llm.provider, llm.model


def test_remember_saves_the_pick_for_this_agent_only():
    agent, session = _agent(), _session()
    assert chat_model.remember(session, agent, {'provider': 'Anthropic', 'model': 'claude-opus-5-5'})
    assert session.chat_model == {'provider': 'anthropic', 'model': 'claude-opus-5-5', 'agent_id': 'a1'}
    assert chat_model.stored(session, agent) == {'provider': 'anthropic', 'model': 'claude-opus-5-5'}
    # A teammate in the same group chat keeps its own model.
    assert chat_model.stored(session, _agent(agent_id='a2')) is None
    # Back to the agent's own: {} (set), not None (never set).
    assert chat_model.remember(session, agent, None)
    assert session.chat_model == {}
    assert not chat_model.remember(session, agent, {'provider': 'openai', 'model': 'gpt-6.2-sol'})
    assert session.chat_model == {}


def test_follow_moves_the_turn_and_back():
    agent = _agent()
    session = _session({'provider': 'anthropic', 'model': 'claude-opus-5-5', 'agent_id': 'a1'})
    chat_model.follow(session, agent, mid_turn=True)
    assert _now(agent) == ('anthropic', 'claude-opus-5-5')
    session.chat_model = {}
    chat_model.follow(session, agent, mid_turn=True)
    assert _now(agent) == ('openai', 'gpt-6.2-sol')


def test_a_chat_that_never_set_a_model_keeps_what_the_message_brought():
    agent = _agent()
    base.turn_llm_override.set((agent.llm.id, base.build_turn_llm(agent.llm, 'openai', 'gpt-5.4-mini')))
    chat_model.follow(_session(None), agent, mid_turn=False)
    assert _now(agent) == ('openai', 'gpt-5.4-mini')


def test_a_cli_switch_waits_for_the_next_message():
    agent = _agent()
    session = _session({'provider': 'claude-code', 'model': 'opus', 'agent_id': 'a1'})
    chat_model.follow(session, agent, mid_turn=True)
    assert _now(agent) == ('openai', 'gpt-6.2-sol')
    chat_model.follow(session, agent, mid_turn=False)
    assert _now(agent) == ('claude-code', 'opus')


def test_a_model_without_a_key_now_is_left_alone(monkeypatch):
    agent = _agent()

    def refuse(*a, **k):
        raise ValueError('no key')

    monkeypatch.setattr(base, 'build_turn_llm', refuse)
    chat_model.follow(_session({'provider': 'anthropic', 'model': 'x', 'agent_id': 'a1'}), agent, mid_turn=False)
    assert _now(agent) == ('openai', 'gpt-6.2-sol')


def test_resolve_by_name_size_and_own():
    agent = _agent()
    now = ('openai', 'gpt-6.2-sol')
    assert chat_model.resolve('anthropic/claude-opus-5-5', agent, now) == ('anthropic', 'claude-opus-5-5')
    assert chat_model.resolve('claude-haiku-5-5', agent, now) == ('anthropic', 'claude-haiku-5-5')
    assert chat_model.resolve('default', agent, now) is None
    big = chat_model.resolve('stronger', agent, now)
    assert catalog.note_for(*big).size == 'large'
    small = chat_model.resolve('cheaper', agent, now)
    assert catalog.note_for(*small).size == 'small'
    assert 'no working key' in chat_model.resolve('google/gemini-4-carbon', agent, now)
    assert 'not a model' in chat_model.resolve('claude-opuss', agent, now)
    assert chat_model.resolve('claude-code/opus', agent, now) == ('claude-code', 'opus')
    assert 'not installed' in chat_model.resolve('codex/gpt-6.2-sol', agent, now)


async def _call(**kw):
    from cognitrix.tools.switch_model import switch_model

    fn = getattr(switch_model, 'run', None) or getattr(switch_model, 'func', None) or switch_model
    result = await fn(**kw)
    return getattr(result, 'outcome', None) or result


@pytest.mark.asyncio
async def test_the_tool_switches_tells_the_chat_box_and_goes_back():
    from cognitrix.safety.approval_gate import web_turn_ctx
    from cognitrix.sessions.base import live_session

    agent, session = _agent(), _session()
    events = []

    async def emit(event):
        events.append(event)

    live = live_session.set(session)
    web = web_turn_ctx.set({'emit': emit, 'session_id': 's1'})
    try:
        listed = await _call(parent=agent)
        assert 'Now on: openai/gpt-6.2-sol (your own model)' in listed.text
        assert 'anthropic/claude-opus-5-6' in listed.text and 'claude-code/<model>' in listed.text

        out = await _call(model='anthropic/claude-opus-5-6', reason='hard proof', parent=agent)
        assert out.status == 'success' and 'from your next step' in out.text
        assert session.chat_model['model'] == 'claude-opus-5-6'
        assert events[-1] == {'type': 'chat_model', 'session_id': 's1',
                              'chat_model': {'provider': 'anthropic', 'model': 'claude-opus-5-6'}}
        # The next model call in this turn goes to it.
        chat_model.follow(session, agent, mid_turn=True)
        assert _now(agent) == ('anthropic', 'claude-opus-5-6')

        again = await _call(model='anthropic/claude-opus-5-6', parent=agent)
        assert 'Already on' in again.text

        back = await _call(model='default', parent=agent)
        assert back.status == 'success' and session.chat_model == {}
        assert events[-1]['chat_model'] is None

        cli = await _call(model='claude-code/opus', parent=agent)
        assert 'from the next message' in cli.text

        bad = await _call(model='google/gemini-4-carbon', parent=agent)
        assert bad.status != 'success'
    finally:
        web_turn_ctx.reset(web)
        live_session.reset(live)


def test_every_agent_has_it_up_front_and_it_asks_nothing():
    import cognitrix.tools  # noqa: F401 - registers the tools
    from cognitrix.safety.destructive_ops import DestructiveOpDetector
    from cognitrix.safety.permissions import READ_ONLY_TOOLS
    from cognitrix.tools.base import ToolManager
    from cognitrix.tools.code_mode import CORE_TOOL_NAMES

    assert ToolManager.get_by_name('switch_model') is not None
    assert 'switch model' in CORE_TOOL_NAMES
    assert 'switch_model' in READ_ONLY_TOOLS
    risk = DestructiveOpDetector().analyze('switch_model', {'model': 'stronger'})
    assert risk.risk_level.value == 'low'


@pytest.mark.asyncio
async def test_a_turn_moves_to_the_new_model_at_its_next_step_and_keeps_it(monkeypatch):
    import cognitrix.agents  # noqa: F401  (attaches call_tools to Agent)
    from cognitrix.models.agent import Agent
    from cognitrix.sessions.base import Session
    from cognitrix.utils.llm_response import LLMResponse

    agent = Agent(name='Helper', system_prompt='Test', tools=[], tool_mode={'on_demand': False, 'code': False},
                  llm=base.LLM(provider='openai', base_url='http://example.invalid', api_key='k', model='gpt-6.2-sol'))
    session = Session(agent_id=str(agent.id))
    seen: list[tuple[str, str]] = []

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwargs):
        seen.append((llm.provider, llm.model))
        response = LLMResponse()
        if len(seen) == 1:
            assert any(t['function']['name'] == 'Switch_Model' for t in tools or [])
            response.tool_calls = [{'name': 'switch_model', 'tool_call_id': 'c1',
                                    'arguments': {'model': 'anthropic/claude-opus-5-5', 'reason': 'hard part'}}]
        else:
            response.add_chunk('done')
        return response

    async def fake_save(self):
        return None

    sized_for: list[str] = []

    async def fake_compact(self, agent):
        sized_for.append(base.effective_turn_llm(agent.llm).model)
        return False

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))
    monkeypatch.setattr(Session, 'save', fake_save)
    monkeypatch.setattr(Session, '_maybe_compact_turn', fake_compact)

    await session('prove it', agent, 'cli', False, lambda *a, **k: None, None, True)
    assert seen == [('openai', 'gpt-6.2-sol'), ('anthropic', 'claude-opus-5-5')]
    # Compaction after the switching round was sized to the new model.
    assert sized_for == ['claude-opus-5-5']
    # The switch ends with the turn in memory but stays on the chat...
    assert base.effective_turn_llm(agent.llm) is agent.llm
    assert session.chat_model['model'] == 'claude-opus-5-5'
    # ...so the next message starts on it.
    await session('and again', agent, 'cli', False, lambda *a, **k: None, None, True)
    assert seen[-1] == ('anthropic', 'claude-opus-5-5')


# ── Review fixes ──


def test_size_words_never_go_the_wrong_way(monkeypatch):
    rows = [catalog.Choice('anthropic', 'claude-haiku-5-5', 'small', price_in=1, price_out=5),
            catalog.Choice('anthropic', 'claude-opus-5-6', 'large', price_in=5, price_out=25)]
    monkeypatch.setattr(catalog, 'menu', lambda *a, **k: list(rows))
    agent = _agent('ollama', 'llama-local')  # no catalog rows of its own
    small, large = ('anthropic', 'claude-haiku-5-5'), ('anthropic', 'claude-opus-5-6')
    assert 'already the cheapest' in chat_model.resolve('cheaper', agent, small)
    assert 'already the strongest' in chat_model.resolve('stronger', agent, large)
    assert chat_model.resolve('stronger', agent, small) == large
    assert chat_model.resolve('cheaper', agent, large) == small


def test_going_back_to_an_own_cli_waits_for_the_next_message():
    agent = _agent('claude-code', 'opus')
    base.turn_llm_override.set((agent.llm.id, base.build_turn_llm(agent.llm, 'openai', 'gpt-6.2-sol')))
    session = _session({})
    assert not chat_model.follow(session, agent, mid_turn=True)
    assert _now(agent) == ('openai', 'gpt-6.2-sol')
    assert chat_model.follow(session, agent, mid_turn=False)
    assert _now(agent) == ('claude-code', 'opus')


def test_swarm_worker_rules_hold_for_switches():
    from cognitrix.providers import backup

    agent = _agent()
    token = backup.worker_rules.set({'blocked': ['anthropic']})
    try:
        assert 'swarm workers' in chat_model.resolve('anthropic/claude-opus-5-5', agent, ('openai', 'gpt-6.2-sol'))
        assert all(c.provider != 'anthropic' for c in chat_model.menu(agent))
        chat_model.follow(_session({'provider': 'anthropic', 'model': 'claude-opus-5-5', 'agent_id': 'a1'}),
                          agent, mid_turn=False)
        assert _now(agent) == ('openai', 'gpt-6.2-sol')
    finally:
        backup.worker_rules.reset(token)


def test_a_guest_turn_never_moves_to_a_cli():
    from cognitrix.safety.permissions import guest_run

    agent = _agent()
    token = guest_run.set(True)
    try:
        chat_model.follow(_session({'provider': 'claude-code', 'model': 'opus', 'agent_id': 'a1'}),
                          agent, mid_turn=False)
        assert _now(agent) == ('openai', 'gpt-6.2-sol')
        assert 'limited access' in chat_model.resolve('claude-code/opus', agent, ('openai', 'gpt-6.2-sol'))
    finally:
        guest_run.reset(token)


def test_a_pinned_retry_keeps_its_model_until_the_agent_switches():
    agent = _agent('claude-code', 'opus')
    session = _session({})
    base.turn_llm_override.set((agent.llm.id, base.build_turn_llm(agent.llm, 'claude-code', 'sonnet')))
    token = chat_model.pinned.set(True)
    try:
        assert not chat_model.follow(session, agent, mid_turn=False)
        assert _now(agent) == ('claude-code', 'sonnet')
        chat_model.remember(session, agent, {'provider': 'openai', 'model': 'gpt-6.2-sol'})
        assert chat_model.follow(session, agent, mid_turn=False)
        assert _now(agent) == ('openai', 'gpt-6.2-sol')
    finally:
        chat_model.pinned.reset(token)


def test_a_failed_first_call_goes_back_and_says_so():
    agent = _agent()
    session = _session({})
    chat_model.remember(session, agent, {'provider': 'anthropic', 'model': 'claude-opuss-5-5'})
    chat_model.start_trial(session, {}, ('anthropic', 'claude-opuss-5-5'))
    chat_model.follow(session, agent, mid_turn=True)
    # The call that made the switch was on the old model: still on trial.
    assert chat_model.end_trial(session, agent, ('openai', 'gpt-6.2-sol'), failed=False) == ''
    note = chat_model.end_trial(session, agent, ('anthropic', 'claude-opuss-5-5'), failed=True)
    assert 'went back to openai/gpt-6.2-sol' in note
    assert session.chat_model == {} and _now(agent) == ('openai', 'gpt-6.2-sol')


def test_a_pick_survives_device_sync_renaming_the_chats_agent():
    agent = _agent(agent_id='merged')
    session = SimpleNamespace(id='s1', agent_id='merged',
                              chat_model={'provider': 'anthropic', 'model': 'claude-opus-5-5', 'agent_id': 'old'})
    assert chat_model.stored(session, agent) == {'provider': 'anthropic', 'model': 'claude-opus-5-5'}


def test_usable_follows_this_caller(monkeypatch):
    from cognitrix.providers import chatgpt_plan
    from cognitrix.tasks import accounting
    from cognitrix.tasks.budget import UnknownModelPricing

    agent = _agent()
    # The agent's own provider with only the agent's key still counts.
    monkeypatch.setattr(catalog, '_usable', lambda provider, model='': False)
    assert chat_model.resolve('openai/gpt-5.4-mini', agent, ('openai', 'gpt-6.2-sol')) == ('openai', 'gpt-5.4-mini')
    # Someone else's ChatGPT plan.
    monkeypatch.setattr(chatgpt_plan, 'status', lambda: {'signed_in': True})

    def not_yours(owner):
        raise chatgpt_plan.ChatGPTPlanError('not yours')

    monkeypatch.setattr(chatgpt_plan, 'check_owner', not_yours)
    assert 'no working key' in chat_model.resolve('chatgpt/gpt-6.2-sol', agent, ('openai', 'gpt-6.2-sol'))
    # Single-user / desktop server allows installed CLIs.
    assert chat_model.resolve('claude-code/opus', agent, ('openai', 'x')) == ('claude-code', 'opus')
    # A shared server that doesn't run host CLIs.
    from cognitrix.tools.utils import invalidate_host_cli_policy_cache

    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    monkeypatch.setenv('COGNITRIX_ALLOW_HOST_CLIS', '0')
    invalidate_host_cli_policy_cache()
    assert 'does not run coding agent CLIs' in chat_model.resolve('claude-code/opus', agent, ('openai', 'x'))

    # A task with a cost cap and no price for the model.
    class Ledger:
        def price_for(self, provider, model):
            raise UnknownModelPricing('no price')

    monkeypatch.setattr(accounting, 'current_task_accounting', lambda: SimpleNamespace(ledger=Ledger()))
    assert 'cost limit' in chat_model.resolve('openai/gpt-5.4-mini', agent, ('openai', 'gpt-6.2-sol'))


@pytest.mark.asyncio
async def test_a_helpers_switch_does_not_reach_its_callers_chat_box():
    from cognitrix.safety.approval_gate import web_turn_ctx
    from cognitrix.sessions.base import live_session

    agent, helper_chat = _agent(), SimpleNamespace(id='helper', chat_model=None)
    events = []

    async def emit(event):
        events.append(event)

    live = live_session.set(helper_chat)
    web = web_turn_ctx.set({'emit': emit, 'session_id': 'caller'})
    try:
        out = await _call(model='anthropic/claude-opus-5-5', parent=agent)
        assert out.status == 'success' and helper_chat.chat_model['model'] == 'claude-opus-5-5'
        assert events == []
    finally:
        web_turn_ctx.reset(web)
        live_session.reset(live)


def test_team_chats_keep_each_speakers_pick():
    from cognitrix.teams import group_chat

    shared = SimpleNamespace(chat_model=None)
    speaker = SimpleNamespace(chat_model={'provider': 'anthropic', 'model': 'claude-opus-5-5', 'agent_id': 'a1'})
    group_chat._keep_member_model(shared, 'a1', speaker)
    group_chat._keep_member_model(shared, 'a2', SimpleNamespace(chat_model={}))
    assert group_chat._member_model(shared, 'a1')['model'] == 'claude-opus-5-5'
    assert group_chat._member_model(shared, 'a2') == {}
    assert group_chat._member_model(shared, 'a3') is None


def test_thinking_shown_inline_is_never_sent_to_the_next_model():
    llm = base.LLM(provider='anthropic', model='claude-opus-5-5', api_key='k')
    sent = base.LLMManager.format_query(llm, [
        {'role': 'User', 'type': 'text', 'content': 'hi'},
        {'role': 'Assistant', 'type': 'text', 'content': '<think>MARKER plan</think>\n\nThe answer.'},
    ])
    assert sent[-1]['content'] == 'The answer.'
    assert 'MARKER' not in str(sent)


@pytest.mark.asyncio
async def test_a_task_prompt_is_sized_to_the_switched_model():
    from cognitrix.tasks.context import TaskContextManager

    agent = _agent()
    agent.llm.context_window = 200_000
    session = SimpleNamespace(chat=[{'role': 'User', 'type': 'text', 'content': 'x' * 40_000}
                                    for _ in range(4)])
    manager = TaskContextManager(SimpleNamespace(system_prompt='s', name='n'))
    full = await manager.build_prompt(agent, session)
    small = base.build_turn_llm(agent.llm, 'anthropic', 'tiny')
    small.context_window = 30_000
    small.max_tokens = 1_000
    base.turn_llm_override.set((agent.llm.id, small))
    trimmed = await manager.build_prompt(agent, session)
    assert len(trimmed) < len(full)
