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
    monkeypatch.setattr(catalog, '_usable', lambda provider, model='': provider in ('openai', 'anthropic'))
    monkeypatch.setattr(harness, 'installed', lambda: {'claude-code': '/bin/claude'})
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
        assert 'anthropic/claude-opus-5-5' in listed.text and 'claude-code/<model>' in listed.text

        out = await _call(model='anthropic/claude-opus-5-5', reason='hard proof', parent=agent)
        assert out.status == 'success' and 'from your next step' in out.text
        assert session.chat_model['model'] == 'claude-opus-5-5'
        assert events[-1] == {'type': 'chat_model', 'session_id': 's1',
                              'chat_model': {'provider': 'anthropic', 'model': 'claude-opus-5-5'}}
        # The next model call in this turn goes to it.
        chat_model.follow(session, agent, mid_turn=True)
        assert _now(agent) == ('anthropic', 'claude-opus-5-5')

        again = await _call(model='anthropic/claude-opus-5-5', parent=agent)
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

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))
    monkeypatch.setattr(Session, 'save', fake_save)

    await session('prove it', agent, 'cli', False, lambda *a, **k: None, None, True)
    assert seen == [('openai', 'gpt-6.2-sol'), ('anthropic', 'claude-opus-5-5')]
    # The switch ends with the turn in memory but stays on the chat...
    assert base.effective_turn_llm(agent.llm) is agent.llm
    assert session.chat_model['model'] == 'claude-opus-5-5'
    # ...so the next message starts on it.
    await session('and again', agent, 'cli', False, lambda *a, **k: None, None, True)
    assert seen[-1] == ('anthropic', 'claude-opus-5-5')
