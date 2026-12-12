"""A reply's thinking is saved with it, so a reloaded chat still shows it,
and is never sent back to the model or counted toward a task's budget."""

import types
from types import SimpleNamespace as NS

import pytest

from cognitrix.models.agent import Agent
from cognitrix.models.tool import Tool
from cognitrix.providers import anthropic_native as native
from cognitrix.providers.base import LLM, LLMManager
from cognitrix.sessions import runs as chat_runs
from cognitrix.sessions.base import Session
from cognitrix.tasks.accounting import estimate_prompt_tokens
from cognitrix.tools.resilient_tool_wrapper import ToolResult
from cognitrix.utils import llm_response as llm_response_module
from cognitrix.utils.llm_response import LLMResponse


@pytest.fixture(autouse=True)
def _clean_runs():
    chat_runs._RUNS.clear()
    yield
    chat_runs._RUNS.clear()


class _Clock:
    def __init__(self):
        self.now = 100.0

    def monotonic(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(llm_response_module, 'time', c)
    return c


def test_thinking_time_ends_at_the_first_word(clock):
    r = LLMResponse()
    r.add_reasoning_chunk('Check the ')
    clock.now += 2
    r.add_reasoning_chunk('sources')
    clock.now += 1.5
    r.add_chunk('Yes.')
    clock.now += 10
    r.add_chunk(' Mostly.')
    assert r.saved_reasoning() == {'reasoning': 'Check the sources', 'reasoning_ms': 3500}


def test_nothing_saved_without_thinking_or_when_the_adapter_put_it_in_the_text():
    plain = LLMResponse()
    plain.add_chunk('Hello.')
    assert plain.saved_reasoning() == {}
    embedded = LLMResponse()
    embedded.add_reasoning_chunk('think')
    embedded.add_chunk('<think>think</think>\n\nHello.')
    embedded.thinking_embedded = True
    assert embedded.saved_reasoning() == {}


def test_an_answer_that_mentions_the_tag_keeps_its_saved_thinking():
    r = LLMResponse()
    r.add_reasoning_chunk('Explain the tag')
    r.add_chunk('Wrap it in a <think> tag.')
    assert r.saved_reasoning()['reasoning'] == 'Explain the tag'


def test_json_answer_fields_cannot_stand_in_for_the_providers_thinking():
    listed = LLMResponse()
    listed.add_reasoning_chunk('real summary')
    listed.add_chunk('{"reasoning": ["A", "B"], "thinking": "fake", "result": "done"}')
    assert listed.result == 'done'
    assert listed.saved_reasoning()['reasoning'] == 'real summary'
    only_json = LLMResponse()
    only_json.add_chunk('{"reasoning": "made up", "result": "x"}')
    assert only_json.saved_reasoning() == {}


def test_saved_thinking_is_not_sent_back_to_the_model():
    llm = types.SimpleNamespace(provider='anthropic', is_multimodal=False, model='claude-opus-5-5')
    out = LLMManager.format_query(llm, [
        {'role': 'User', 'type': 'text', 'content': 'hi'},
        {'role': 'assistant', 'type': 'thinking', 'content': '', 'reasoning': 'unsure'},
        {'role': 'assistant', 'type': 'text', 'content': 'Hello.', 'reasoning': 'secret plan', 'reasoning_ms': 900},
    ])
    assert out == [{'role': 'user', 'content': 'hi'}, {'role': 'assistant', 'content': 'Hello.'}]


def test_saved_thinking_does_not_count_toward_a_task_budget():
    plain = [
        {'role': 'User', 'type': 'text', 'content': 'go'},
        {'role': 'assistant', 'type': 'tool_calls', 'content': '', 'tool_calls': [{'name': 'w', 'arguments': {}}]},
        {'role': 'tool', 'tool_call_id': 'c1', 'content': 'ok'},
    ]
    with_thinking = [
        plain[0],
        {**plain[1], 'reasoning': 'x' * 6000, 'reasoning_ms': 4000},
        plain[2],
        {'role': 'assistant', 'type': 'thinking', 'content': '', 'reasoning': 'y' * 6000},
    ]
    assert estimate_prompt_tokens(with_thinking) == estimate_prompt_tokens(plain)


class _Events:
    """Stream events; the clock moves by the seconds given with each one."""

    def __init__(self, clock, timed):
        self.clock, self.timed = clock, timed

    def __aiter__(self):
        async def gen():
            for seconds, event in self.timed:
                self.clock.now += seconds
                yield event
        return gen()


@pytest.mark.asyncio
async def test_a_tool_only_step_stops_the_clock_where_the_tool_call_starts(clock):
    events = _Events(clock, [
        (0, NS(type='message_start', message=NS(usage=NS(
            input_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0, output_tokens=1)))),
        (0, NS(type='content_block_start', index=0, content_block=NS(type='thinking'))),
        (0, NS(type='content_block_delta', index=0, delta=NS(type='thinking_delta', thinking='Search'))),
        (1, NS(type='content_block_start', index=1, content_block=NS(type='tool_use', id='t1', name='w'))),
        (14, NS(type='content_block_delta', index=1, delta=NS(type='input_json_delta', partial_json='{}'))),
        (0, NS(type='message_delta', delta=NS(stop_reason='tool_use'), usage=NS(output_tokens=9))),
    ])

    class Messages:
        async def create(self, **params):
            return events

    last = None
    async for item in native.stream(NS(messages=Messages()), {'model': 'm', 'messages': []}):
        last = item
    assert last.tool_calls
    assert last.saved_reasoning() == {'reasoning': 'Search', 'reasoning_ms': 1000}


@pytest.mark.asyncio
async def test_summarized_thinking_is_timed_from_the_start_of_its_block(clock):
    # Seen live on claude-opus-5-5: the thinking block opens at once, but the
    # summary arrives in one burst ~2s later, just before the answer.
    events = _Events(clock, [
        (0, NS(type='message_start', message=NS(usage=NS(
            input_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0, output_tokens=1)))),
        (0, NS(type='content_block_start', index=0, content_block=NS(type='thinking'))),
        (2.4, NS(type='content_block_delta', index=0, delta=NS(type='thinking_delta', thinking='Factor it'))),
        (0.01, NS(type='content_block_start', index=1, content_block=NS(type='text'))),
        (0, NS(type='content_block_delta', index=1, delta=NS(type='text_delta', text='No.'))),
        (0, NS(type='message_delta', delta=NS(stop_reason='end_turn'), usage=NS(output_tokens=9))),
    ])

    class Messages:
        async def create(self, **params):
            return events

    last = None
    async for item in native.stream(NS(messages=Messages()), {'model': 'm', 'messages': []}):
        last = item
    assert last.saved_reasoning() == {'reasoning': 'Factor it', 'reasoning_ms': 2410}


def _patch_turn(monkeypatch, steps):
    """Fake streamed model: each step is (thinking, text, tool?)."""
    probe = Tool(name='probe', description='Probe', parameters={})
    prompts = []
    calls = iter(steps)

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwargs):
        prompts.append(prompt)
        thinking, text, tool = next(calls)

        async def gen():
            r = LLMResponse()
            if thinking:
                r.add_reasoning_chunk(thinking)
                r.current_chunk = '<think>' + thinking
                yield r
            if tool:
                r.end_reasoning()
                r.tool_calls = [{'name': 'probe', 'arguments': {}, 'tool_call_id': f'c{len(prompts)}'}]
                r.current_chunk = '\n</think>\n' if thinking else ''
            else:
                r.add_chunk(text)
                r.current_chunk = ('\n</think>\n' if thinking else '') + text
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
    return agent, prompts


async def _turn(agent):
    session = Session(agent_id='a1')
    session.id = 's1'
    events = []

    async def sink(payload=None, *args, **kwargs):
        if isinstance(payload, dict):
            events.append(payload)

    await session('is it true?', agent, 'web', True, sink, {'type': 'generate', 'action': 'chat_message'}, True)
    return session, events


def _flat(prompt):
    llm = types.SimpleNamespace(provider='anthropic', is_multimodal=False, model='claude-opus-5-5')
    return str(LLMManager.format_query(llm, prompt))


@pytest.mark.asyncio
async def test_turn_saves_thinking_with_each_step_and_sends_its_time_live(monkeypatch):
    agent, prompts = _patch_turn(monkeypatch, [('Look it up', '', True), ('The result agrees', 'Mostly true.', False)])
    session, events = await _turn(agent)

    step = next(m for m in session.chat if m.get('type') == 'tool_calls')
    reply = next(m for m in reversed(session.chat) if m.get('role') == 'assistant' and m.get('type') == 'text')
    assert step['reasoning'] == 'Look it up'
    assert reply['reasoning'] == 'The result agrees'
    assert reply['content'] == 'Mostly true.'
    assert 'Look it up' not in _flat(prompts[1])
    assert len([e for e in events if e.get('type') == 'thinking_time']) == 2


@pytest.mark.asyncio
async def test_a_json_answer_with_a_reasoning_list_is_saved_whole(monkeypatch):
    answer = '{"reasoning": ["A", "B"], "result": "done"}'
    agent, _prompts = _patch_turn(monkeypatch, [('real summary', answer, False)])
    session, _events = await _turn(agent)

    assert not session.last_turn_error
    reply = next(m for m in reversed(session.chat) if m.get('role') == 'assistant' and m.get('type') == 'text')
    assert reply['content'] == answer
    assert reply['reasoning'] == 'real summary'


@pytest.mark.asyncio
async def test_a_round_that_only_thought_is_kept_across_the_empty_reply_retry(monkeypatch):
    agent, prompts = _patch_turn(monkeypatch, [
        ('Look it up', '', True), ('Still unsure', '', False), ('Now sure', 'Yes.', False),
    ])
    session, _events = await _turn(agent)

    kept = [m for m in session.chat if m.get('type') == 'thinking']
    assert [m['reasoning'] for m in kept] == ['Still unsure']
    assert len(prompts) == 3
    assert 'Still unsure' not in _flat(prompts[2])
    assert session.chat[-2]['content'] == 'Yes.' or any(m.get('content') == 'Yes.' for m in session.chat)


# --- second review ------------------------------------------------------------

@pytest.mark.asyncio
async def test_agent_messaging_gets_the_answer_when_the_reply_thought_first(monkeypatch):
    from cognitrix.agents.base import AgentManager
    from cognitrix.models.agent import Message

    agent, _prompts = _patch_turn(monkeypatch, [('Weigh it', 'Mostly true.', False)])
    session = Session(agent_id='a1')
    session.id = 's1'
    reply = await AgentManager(agent).process_message(
        Message(sender='Ama', receiver='Assistant', content='is it true?'), session)
    assert reply.llm_response.endswith('Mostly true.')
    assert not session.last_turn_error


@pytest.mark.asyncio
async def test_each_saved_step_is_sent_live_and_closes_its_row(monkeypatch):
    agent, _prompts = _patch_turn(monkeypatch, [
        ('Look it up', '', True), ('Still unsure', '', False), ('Now sure', 'Yes. Use <think> tags.', False),
    ])
    _session, events = await _turn(agent)

    saved = [e for e in events if e.get('type') == 'reply_saved']
    assert [(e['words'], e.get('thinking')) for e in saved] == [
        ('', 'Look it up'), ('', 'Still unsure'), ('Yes. Use <think> tags.', 'Now sure'),
    ]
    # The thinking-only round is closed before the retry's words stream in.
    kinds = [e.get('type') for e in events if e.get('type') in ('reply_saved', 'generate')]
    unsure = [i for i, e in enumerate(events) if e.get('type') == 'reply_saved' and e.get('thinking') == 'Still unsure'][0]
    assert any(e.get('type') == 'generate' and 'Now sure' in str(e.get('content')) for e in events[unsure:])
    assert 'reply_saved' in kinds
    # Collectors of reply text pass these events by.
    assert all('content' not in e for e in saved)


@pytest.mark.asyncio
async def test_a_reply_that_came_whole_stays_untimed(clock):
    message = NS(
        content=[NS(type='thinking', thinking='Search'), NS(type='tool_use', id='t', name='w', input={})],
        stop_reason='tool_use',
        usage=NS(input_tokens=3, cache_read_input_tokens=0, cache_creation_input_tokens=0, output_tokens=7),
    )

    class Messages:
        async def create(self, **params):
            return message

    reply = await native.respond(NS(messages=Messages()), {'model': 'm', 'messages': []})
    clock.now += 6  # whatever runs before the step is saved
    assert reply.saved_reasoning() == {'reasoning': 'Search'}


class _TimedChunks:
    def __init__(self, clock, timed):
        self.clock, self.timed = clock, list(timed)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.timed:
            raise StopAsyncIteration
        seconds, chunk = self.timed.pop(0)
        self.clock.now += seconds
        return chunk


@pytest.mark.asyncio
async def test_openai_stream_with_thinking_and_a_tool_call_in_one_delta(clock):
    call = NS(index=0, id='c1', function=NS(name='w', arguments='{}'), extra_content=None)
    together = NS(choices=[NS(delta=NS(content=None, tool_calls=[call], reasoning_content='Search'),
                              finish_reason=None)], usage=None)
    trailer = NS(choices=[NS(delta=NS(content=None, tool_calls=None), finish_reason='tool_calls')], usage=None)

    class Completions:
        async def create(self, **params):
            return _TimedChunks(clock, [(0, together), (9, trailer)])

    last = None
    async for r in LLMManager._handle_streaming_response(NS(chat=NS(completions=Completions())), {}):
        last = r
    assert last.tool_calls
    assert last.saved_reasoning() == {'reasoning': 'Search'}  # 0 ms: ended as it arrived


@pytest.mark.asyncio
async def test_a_tool_call_closes_the_thinking_block_as_it_starts(clock):
    """The chat stops counting when the tool call starts, not when its
    arguments have streamed in."""
    events = _Events(clock, [
        (0, NS(type='message_start', message=NS(usage=NS(
            input_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0, output_tokens=1)))),
        (0, NS(type='content_block_start', index=0, content_block=NS(type='thinking'))),
        (0, NS(type='content_block_delta', index=0, delta=NS(type='thinking_delta', thinking='Search'))),
        (1, NS(type='content_block_start', index=1, content_block=NS(type='tool_use', id='t1', name='w'))),
        (14, NS(type='content_block_delta', index=1, delta=NS(type='input_json_delta', partial_json='{}'))),
        (0, NS(type='message_delta', delta=NS(stop_reason='tool_use'), usage=NS(output_tokens=9))),
    ])

    class Messages:
        async def create(self, **params):
            return events

    seen = []
    async for item in native.stream(NS(messages=Messages()), {'model': 'm', 'messages': []}):
        seen.append((clock.now, item.current_chunk, item.thinking_ms))
    # Opened when the block started, closed (with its time) when the tool started.
    assert seen[0][1] == '<think>'
    closing = next(s for s in seen if '</think>' in (s[1] or ''))
    assert closing[0] - seen[0][0] == 1 and closing[2] == 1000


@pytest.mark.asyncio
async def test_a_stream_that_fails_while_thinking_shows_the_error_outside_it(clock):
    class Broken:
        def __aiter__(self):
            return self

        async def __anext__(self):
            if not getattr(self, 'sent', False):
                self.sent = True
                return NS(choices=[NS(delta=NS(content=None, tool_calls=None, reasoning_content='Search'),
                                      finish_reason=None)], usage=None)
            raise ConnectionError('fixture connection ended')

    class Completions:
        async def create(self, **params):
            return Broken()

    shown = ''
    async for r in LLMManager._handle_streaming_response(NS(chat=NS(completions=Completions())), {}):
        shown += r.current_chunk or ''
    assert shown.startswith('<think>Search\n</think>\nStreaming error: fixture connection ended')


@pytest.mark.asyncio
async def test_turn_sends_each_time_after_its_row_and_marks_words_only(monkeypatch):
    agent, _prompts = _patch_turn(monkeypatch, [('Look it up', '', True), ('The result agrees', 'Use the <think> tag.', False)])
    session, events = await _turn(agent)

    reply = next(m for m in reversed(session.chat) if m.get('role') == 'assistant' and m.get('type') == 'text')
    assert reply['words_only'] is True and reply['content'] == 'Use the <think> tag.'
    for i, e in enumerate(events):
        if e.get('type') == 'thinking_time':
            # The row it times was already sent.
            assert any('<think>' in str(p.get('content') or '') for p in events[:i])
