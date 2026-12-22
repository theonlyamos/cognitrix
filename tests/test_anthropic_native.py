"""Claude requests go through Anthropic's Messages API with prompt caching."""
from types import SimpleNamespace as NS

import pytest

from cognitrix.providers import anthropic_native as native
from cognitrix.providers.base import LLM


def _llm(model='claude-sonnet-5-5', **kw):
    return LLM(provider='anthropic', model=model, api_key='k', base_url='https://api.anthropic.com/v1/', **kw)


def test_only_real_anthropic_requests_take_the_native_path(monkeypatch):
    assert native.can_handle(_llm())
    assert not native.can_handle(LLM(provider='openai', model='gpt-5.5', api_key='k'))
    assert not native.can_handle(LLM(provider='anthropic', model='m', api_key='k', base_url='https://proxy.example/v1'))
    assert not native.can_handle(_llm(), response_format={'type': 'json_schema'})
    monkeypatch.setenv('COGNITRIX_ANTHROPIC_NATIVE', '0')
    assert not native.can_handle(_llm())


def test_messages_convert_with_tool_calls_and_results_paired():
    system, messages = native.convert_messages([
        {'role': 'system', 'content': 'Be brief.'},
        {'role': 'user', 'content': 'Weather?'},
        {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': 'a', 'type': 'function', 'function': {'name': 'w', 'arguments': '{"city": "Accra"}'}},
            {'id': 'b', 'type': 'function', 'function': {'name': 'w', 'arguments': '{"city": "Lagos"}'}},
        ]},
        {'role': 'tool', 'tool_call_id': 'a', 'content': 'Sunny'},
        {'role': 'tool', 'tool_call_id': 'b', 'content': ''},
        {'role': 'system', 'content': 'A note mid-chat.'},
    ])
    assert system == 'Be brief.'
    assert [m['role'] for m in messages] == ['user', 'assistant', 'user']
    assert messages[1]['content'] == [
        {'type': 'tool_use', 'id': 'a', 'name': 'w', 'input': {'city': 'Accra'}},
        {'type': 'tool_use', 'id': 'b', 'name': 'w', 'input': {'city': 'Lagos'}},
    ]
    results = messages[2]['content']
    assert [b['type'] for b in results] == ['tool_result', 'tool_result', 'text']
    assert results[1]['content'] == [{'type': 'text', 'text': '(no output)'}]
    assert results[2]['text'].startswith('[System note]')


def test_unmatched_calls_and_results_are_repaired():
    _, messages = native.convert_messages([
        {'role': 'tool', 'tool_call_id': 'gone', 'content': 'old output'},
        {'role': 'assistant', 'content': 'Checking.', 'tool_calls': [
            {'id': 'x', 'function': {'name': 'w', 'arguments': 'not json'}},
        ]},
        {'role': 'user', 'content': 'Never mind.'},
    ])
    assert messages[0] == {'role': 'user', 'content': [{'type': 'text', 'text': '[Tool result]\nold output'}]}
    assert messages[1]['content'][-1] == {'type': 'tool_use', 'id': 'x', 'name': 'w', 'input': {}}
    assert messages[2]['content'][0]['type'] == 'tool_result'
    assert messages[2]['content'][0]['tool_use_id'] == 'x'
    assert messages[2]['content'][1] == {'type': 'text', 'text': 'Never mind.'}


def test_images_and_trailing_assistant():
    _, messages = native.convert_messages([
        {'role': 'user', 'content': [
            {'type': 'text', 'text': 'Look'},
            {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,QUJD'}},
        ]},
        {'role': 'assistant', 'content': 'Half an answer'},
    ])
    assert messages[0]['content'][1] == {
        'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/jpeg', 'data': 'QUJD'},
    }
    assert messages[-1]['role'] == 'user'


def test_request_carries_cache_breakpoints_and_no_sampling_params():
    tools = [{'type': 'function', 'function': {'name': 'w', 'description': 'd', 'parameters': {'type': 'object'}}}]
    params = native.build_params(
        _llm(), [{'role': 'system', 'content': 'S'}, {'role': 'user', 'content': 'Hi'}], tools, 'xhigh',
    )
    assert params['cache_control'] == {'type': 'ephemeral'}
    assert params['system'][0]['cache_control'] == {'type': 'ephemeral'}
    # The last tool carries a marker too, so chats with the same tools share them from cache.
    assert params['tools'] == [{'name': 'w', 'description': 'd', 'input_schema': {'type': 'object'},
                                'cache_control': {'type': 'ephemeral'}}]
    assert params['thinking'] == {'type': 'adaptive', 'display': 'summarized'}
    assert params['output_config'] == {'effort': 'xhigh'}
    assert 'temperature' not in params

    old = native.build_params(_llm('claude-haiku-4-5'), [{'role': 'user', 'content': 'Hi'}], None, 'high')
    assert 'thinking' not in old and 'output_config' not in old and 'system' not in old


def test_context_window_follows_the_model():
    assert _llm('claude-opus-5-6').get_context_window() == 1_000_000
    assert _llm('claude-sonnet-5-6').get_context_window() == 1_000_000
    assert _llm('claude-opus-5-5').get_context_window() == 1_000_000
    assert _llm('claude-sonnet-4-6').get_context_window() == 1_000_000
    assert _llm('claude-haiku-4-5').get_context_window() == 200_000
    assert _llm('claude-haiku-4-5', context_window=50_000).get_context_window() == 50_000


def test_1m_claude_models_compact_at_400k():
    # Anthropic's tuned compaction level for its 1M models is 400k.
    for model in (
        'claude-opus-5-6', 'claude-sonnet-5-6', 'claude-opus-5-5', 'claude-sonnet-5-5',
        'claude-haiku-5-5', 'claude-fable-5-2', 'claude-sonnet-4-6',
    ):
        assert _llm(model).get_compact_window() == 400_000, model
    # 200k models, and windows set smaller by hand, compact at their window.
    assert _llm('claude-haiku-4-5').get_compact_window() == 200_000
    assert _llm('claude-opus-5-6', context_window=150_000).get_compact_window() == 150_000
    # Other providers are unchanged, 1M Gemini included.
    gemini = LLM(provider='google', model='gemini-4-neon', api_key='k', base_url='http://x')
    assert gemini.get_compact_window() == 1_000_000
    # Dotted spellings are the same models.
    assert _llm('claude-sonnet-5.6').get_compact_window() == 400_000
    assert _llm('claude-sonnet-5.6').get_context_window() == 1_000_000
    assert _llm('claude-opus-5.6').get_compact_window() == 400_000
    assert _llm('claude-opus-5.6').get_context_window() == 1_000_000
    assert _llm('claude-sonnet-4.6').get_compact_window() == 400_000
    assert _llm('claude-sonnet-4.6').get_context_window() == 1_000_000
    assert _llm('claude-haiku-5.5').get_compact_window() == 400_000


def test_claude_5_6_defaults_adaptive_thinking_and_max_effort():
    from cognitrix.config import settings
    from cognitrix.providers.base import LARGE_MAX_TOKENS, output_token_limit

    assert settings.get_default_model('anthropic') == 'claude-sonnet-5-6'
    for model in ('claude-sonnet-5-6', 'claude-opus-5-6'):
        llm = _llm(model)
        assert output_token_limit(llm) == LARGE_MAX_TOKENS
        params = native.build_params(llm, [{'role': 'user', 'content': 'Hi'}], None, 'max')
        assert params['model'] == model
        assert params['thinking'] == {'type': 'adaptive', 'display': 'summarized'}
        assert params['output_config'] == {'effort': 'max'}
    dotted = native.build_params(_llm('claude-sonnet-5.6'), [{'role': 'user', 'content': 'Hi'}], None, 'max')
    assert dotted['model'] == 'claude-sonnet-5-6' and dotted['output_config'] == {'effort': 'max'}
    # Models older than 4.7 clamp both xhigh and max to high.
    for effort in ('xhigh', 'max'):
        clamped = native.build_params(_llm('claude-sonnet-4-6'), [{'role': 'user', 'content': 'Hi'}], None, effort)
        assert clamped['thinking'] == {'type': 'adaptive', 'display': 'summarized'}
        assert clamped['output_config'] == {'effort': 'high'}


class _Events:
    def __init__(self, events):
        self.events = events

    def __aiter__(self):
        async def gen():
            for e in self.events:
                yield e
        return gen()


class _Client:
    def __init__(self, result=None, error=None):
        self.calls = []
        outer = self

        class Messages:
            async def create(self, **params):
                outer.calls.append(params)
                if error:
                    raise error
                return result

        self.messages = Messages()


def _stream_events():
    return _Events([
        NS(type='message_start', message=NS(usage=NS(
            input_tokens=5, cache_read_input_tokens=100, cache_creation_input_tokens=20, output_tokens=1))),
        NS(type='content_block_start', index=0, content_block=NS(type='thinking')),
        NS(type='content_block_delta', index=0, delta=NS(type='thinking_delta', thinking='hmm')),
        NS(type='content_block_start', index=1, content_block=NS(type='text')),
        NS(type='content_block_delta', index=1, delta=NS(type='text_delta', text='Hello')),
        NS(type='content_block_start', index=2, content_block=NS(type='tool_use', id='t1', name='w')),
        NS(type='content_block_delta', index=2, delta=NS(type='input_json_delta', partial_json='{"city":')),
        NS(type='content_block_delta', index=2, delta=NS(type='input_json_delta', partial_json='"Accra"}')),
        NS(type='message_delta', delta=NS(stop_reason='tool_use'), usage=NS(output_tokens=42)),
    ])


@pytest.mark.asyncio
async def test_stream_yields_reasoning_text_tool_calls_and_cache_usage():
    client = _Client(result=_stream_events())
    shown = ''
    last = None
    async for item in native.stream(client, {'model': 'm', 'messages': []}):
        shown += item.current_chunk
        last = item
    assert client.calls[0]['stream'] is True
    assert shown == '<think>hmm\n</think>\nHello'
    assert last.llm_response == 'Hello'
    assert last.reasoning == 'hmm'
    assert last.finish_reason == 'tool_calls'
    assert last.tool_calls == [{'name': 'w', 'arguments': {'city': 'Accra'}, 'tool_call_id': 't1'}]
    assert last.usage == {
        'prompt_tokens': 125, 'completion_tokens': 42, 'cached_tokens': 100, 'cache_write_tokens': 20,
    }


@pytest.mark.asyncio
async def test_non_streaming_reply():
    message = NS(
        content=[NS(type='text', text='Done'), NS(type='tool_use', id='t', name='w', input={'a': 1})],
        stop_reason='end_turn',
        usage=NS(input_tokens=3, cache_read_input_tokens=0, cache_creation_input_tokens=0, output_tokens=7),
    )
    reply = await native.respond(_Client(result=message), {'model': 'm', 'messages': []})
    assert reply.llm_response == 'Done' and reply.finish_reason == 'stop'
    assert reply.tool_calls == [{'name': 'w', 'arguments': {'a': 1}, 'tool_call_id': 't'}]
    assert reply.usage['prompt_tokens'] == 3 and reply.usage['completion_tokens'] == 7


@pytest.mark.asyncio
async def test_a_plain_call_the_sdk_says_must_stream_is_streamed_whole():
    """A large max_tokens makes the SDK refuse a plain call before sending it."""
    message = NS(
        content=[NS(type='text', text='Drafted')], stop_reason='end_turn',
        usage=NS(input_tokens=3, cache_read_input_tokens=0, cache_creation_input_tokens=0, output_tokens=7),
    )
    client = _Client(error=ValueError('Streaming is required for operations that may take longer than 10 minutes.'))
    streamed = []

    class Whole:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get_final_message(self):
            return message

    def stream(**params):
        streamed.append(params)
        return Whole()

    client.messages.stream = stream
    reply = await native.respond(client, {'model': 'm', 'messages': [], 'max_tokens': 32000})
    assert reply.llm_response == 'Drafted' and streamed[0]['max_tokens'] == 32000

    # Any other ValueError is not swallowed into a second request.
    other = _Client(error=ValueError('bad request shape'))
    other.messages.stream = stream
    await native.respond(other, {'model': 'm', 'messages': []})
    assert len(streamed) == 1


@pytest.mark.asyncio
async def test_a_rejected_native_request_falls_back_to_the_compatible_endpoint():
    import anthropic
    import httpx2

    error = anthropic.BadRequestError(
        'nope', response=httpx2.Response(400, request=httpx2.Request('POST', 'https://x')), body=None,
    )

    async def fallback_reply():
        return 'compat reply'

    assert await native.respond(_Client(error=error), {'model': 'm'}, fallback_reply) == 'compat reply'

    async def fallback_stream():
        yield 'compat chunk'

    chunks = [c async for c in native.stream(_Client(error=error), {'model': 'm'}, fallback_stream)]
    assert chunks == ['compat chunk']


def test_the_agents_own_prompt_is_cached_apart_from_the_chat_notes():
    """Workers of one swarm share the agent's prompt; their folder and board
    notes differ. The stable part is its own cache block."""
    from cognitrix.providers.base import stable_system_prefix

    stable = 'Today is Monday.\n\n' + 'You are the lead. ' * 100
    token = stable_system_prefix.set(stable)
    try:
        one = native.build_params(_llm(), [{'role': 'system', 'content': stable + '\n\nFolders: /a'},
                                           {'role': 'user', 'content': 'Hi'}], None)
        two = native.build_params(_llm(), [{'role': 'system', 'content': stable + '\n\nFolders: /b'},
                                           {'role': 'user', 'content': 'Hi'}], None)
        # A prompt that does not start with the stable part stays one block.
        other = native.build_params(_llm(), [{'role': 'system', 'content': 'Something else'},
                                             {'role': 'user', 'content': 'Hi'}], None)
    finally:
        stable_system_prefix.reset(token)
    assert one['system'][0] == two['system'][0] == {'type': 'text', 'text': stable,
                                                    'cache_control': {'type': 'ephemeral'}}
    assert one['system'][1]['text'].endswith('/a') and two['system'][1]['text'].endswith('/b')
    assert len(other['system']) == 1
    # Tools, two system blocks and the conversation: the four markers the API allows.
    marks = sum(1 for b in one['system'] if 'cache_control' in b) + 1
    assert marks <= 3


@pytest.mark.asyncio
async def test_generate_response_passes_max_effort_to_anthropic_native_client(monkeypatch):
    from cognitrix.config import settings
    from cognitrix.providers import base

    message = NS(
        content=[NS(type='text', text='OK')],
        stop_reason='end_turn',
        usage=NS(input_tokens=4, cache_read_input_tokens=0, cache_creation_input_tokens=0, output_tokens=2),
    )
    client = _Client(result=message)
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, name: False)
    monkeypatch.setattr(base, 'assert_key_destination_allowed', lambda *a, **k: None)
    monkeypatch.setattr(base, '_get_or_create_client', lambda *a, **k: object())
    monkeypatch.setattr(native, '_client', lambda *a, **k: client)

    llm = _llm('claude-sonnet-5-6', reasoning_effort='max')
    reply = await base.LLMManager.generate_response(llm, [{'role': 'user', 'content': 'Hi'}])
    assert not reply.error, reply.error
    assert reply.llm_response == 'OK'
    assert client.calls[0]['model'] == 'claude-sonnet-5-6'
    assert client.calls[0]['output_config'] == {'effort': 'max'}


@pytest.mark.asyncio
@pytest.mark.parametrize('stop_reason,expected', [
    ('model_context_window_exceeded', 'length'),
    ('schema_enforcement_failed', 'stop'),
])
async def test_newer_stop_reasons_map_in_respond_and_stream(stop_reason, expected):
    message = NS(
        content=[NS(type='text', text='Done')],
        stop_reason=stop_reason,
        usage=NS(input_tokens=3, cache_read_input_tokens=0, cache_creation_input_tokens=0, output_tokens=4),
    )
    reply = await native.respond(_Client(result=message), {'model': 'm', 'messages': []})
    assert reply.finish_reason == expected

    events = _Events([
        NS(type='message_start', message=NS(usage=NS(
            input_tokens=3, cache_read_input_tokens=0, cache_creation_input_tokens=0, output_tokens=1))),
        NS(type='content_block_start', index=0, content_block=NS(type='text')),
        NS(type='content_block_delta', index=0, delta=NS(type='text_delta', text='Done')),
        NS(type='message_delta', delta=NS(stop_reason=stop_reason), usage=NS(output_tokens=4)),
    ])
    last = None
    async for item in native.stream(_Client(result=events), {'model': 'm', 'messages': []}):
        last = item
    assert last.finish_reason == expected
