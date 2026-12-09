"""A reply's thinking is saved with it, so a reloaded chat still shows it,
and is never sent back to the model."""

import time
import types

import pytest

from cognitrix.models.agent import Agent
from cognitrix.models.tool import Tool
from cognitrix.providers.base import LLM, LLMManager
from cognitrix.sessions import runs as chat_runs
from cognitrix.sessions.base import Session
from cognitrix.tools.resilient_tool_wrapper import ToolResult
from cognitrix.utils.llm_response import LLMResponse


@pytest.fixture(autouse=True)
def _clean_runs():
    chat_runs._RUNS.clear()
    yield
    chat_runs._RUNS.clear()


def test_reasoning_time_runs_until_the_first_word():
    r = LLMResponse()
    r.add_reasoning_chunk('Check the ')
    r.add_reasoning_chunk('sources')
    time.sleep(0.03)
    r.add_chunk('Yes.')
    time.sleep(0.03)
    r.add_chunk(' Mostly.')
    saved = r.saved_reasoning()
    assert saved['reasoning'] == 'Check the sources'
    assert 25 <= saved['reasoning_ms'] < 60


def test_nothing_to_save_without_reasoning_or_when_the_text_holds_it():
    plain = LLMResponse()
    plain.add_chunk('Hello.')
    assert plain.saved_reasoning() == {}
    tagged = LLMResponse()
    tagged.add_reasoning_chunk('think')
    tagged.add_chunk('<think>think</think>\n\nHello.')
    assert tagged.saved_reasoning() == {}


def test_saved_reasoning_is_not_sent_back_to_the_model():
    llm = types.SimpleNamespace(provider='anthropic', is_multimodal=False, model='claude-opus-5-5')
    out = LLMManager.format_query(llm, [
        {'role': 'User', 'type': 'text', 'content': 'hi'},
        {'role': 'assistant', 'type': 'text', 'content': 'Hello.', 'reasoning': 'secret plan', 'reasoning_ms': 900},
    ])
    assert 'secret plan' not in str(out)


@pytest.mark.asyncio
async def test_turn_saves_thinking_with_each_step_and_the_reply(monkeypatch):
    probe = Tool(name='probe', description='Probe', parameters={})
    calls = iter(['tool', 'text'])

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwargs):
        kind = next(calls)

        async def gen():
            r = LLMResponse()
            r.add_reasoning_chunk('Look it up' if kind == 'tool' else 'The result agrees')
            r.current_chunk = '<think>' + r.reasoning
            yield r
            if kind == 'tool':
                r.tool_calls = [{'name': 'probe', 'arguments': {}, 'tool_call_id': 'c1'}]
                r.current_chunk = '\n</think>\n'
            else:
                r.add_chunk('Mostly true.')
                r.current_chunk = '\n</think>\nMostly true.'
            yield r
        return gen()

    async def fake_run_tool(self, tool, params, **kwargs):
        return ToolResult(success=True, data='found')

    async def fake_save(self):
        return None

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))
    monkeypatch.setattr('cognitrix.agents.base.ToolManager.get_by_name', staticmethod(lambda name: probe))
    monkeypatch.setattr('cognitrix.tools.resilient_tool_wrapper.ResilientToolManager.run_tool', fake_run_tool)
    monkeypatch.setattr(Session, 'save', fake_save)
    monkeypatch.setattr('cognitrix.sessions.titles.schedule', lambda *a, **k: None)

    agent = Agent(
        name='Assistant',
        llm=LLM(provider='anthropic', base_url='https://api.anthropic.com/v1', api_key='test', model='claude-opus-5-5'),
        system_prompt='Test',
        tools=[probe],
    )
    session = Session(agent_id='a1')
    session.id = 's1'

    async def sink(payload=None, *args, **kwargs):
        return None

    await session('is it true?', agent, 'web', True, sink, {'type': 'generate', 'action': 'chat_message'}, True)

    step = next(m for m in session.chat if m.get('type') == 'tool_calls')
    reply = next(m for m in reversed(session.chat) if m.get('role') == 'assistant' and m.get('type') == 'text')
    assert step['reasoning'] == 'Look it up'
    assert reply['reasoning'] == 'The result agrees'
    assert reply['content'] == 'Mostly true.'
