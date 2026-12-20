"""Model call latency: time to first token is measured on every streamed call,
and the ChatGPT plan keeps one HTTP client per token instead of one per call."""
import asyncio
import logging
import types

import httpx
import openai
import pytest

from cognitrix import usage
from cognitrix.providers import anthropic_native as native
from cognitrix.providers import chatgpt_plan as cp
from cognitrix.providers.base import LLMManager

# --- ChatGPT plan client reuse --------------------------------------------------


@pytest.fixture(autouse=True)
def _no_cached_clients():
    cp._clients.clear()
    yield
    cp._clients.clear()


async def test_plan_client_is_reused_for_the_same_token():
    first = cp._client('tok-1')
    assert cp._client('tok-1') is first
    assert first.api_key == 'tok-1'


async def test_a_new_token_gets_a_new_client_and_drops_the_old_one():
    old = cp._client('tok-1')
    new = cp._client('tok-2')
    assert new is not old and new.api_key == 'tok-2'
    assert [key[0] for key in cp._clients] == ['tok-2']


def test_a_client_is_not_reused_on_another_event_loop():
    async def make():
        return cp._client('tok-1')

    first = asyncio.run(make())
    second = asyncio.run(make())
    assert second is not first
    # The closed loop's client was dropped, not kept around.
    assert len(cp._clients) == 1


async def test_refresh_after_401_uses_the_new_token(monkeypatch):
    sent: list[str] = []
    made: list[str] = []

    class FakeClient:
        def __init__(self, api_key, **kwargs):
            made.append(api_key)
            self.api_key = api_key
            outer = self

            class Responses:
                async def create(self, **params):
                    sent.append(outer.api_key)
                    if outer.api_key == 'old':
                        request = httpx.Request('POST', 'https://chatgpt.com/backend-api/codex/responses')
                        raise openai.AuthenticationError(
                            'expired', response=httpx.Response(401, request=request), body=None)
                    return 'stream'

            self.responses = Responses()

    current = {'token': 'old'}

    async def access_token(*, force_refresh=False):
        # A refresh saves the new token: later calls get it too.
        if force_refresh:
            current['token'] = 'new'
        return current['token']

    monkeypatch.setattr(openai, 'AsyncOpenAI', FakeClient)
    monkeypatch.setattr(cp, 'access_token', access_token)
    assert await cp._open_stream({'model': 'm'}) == 'stream'
    assert sent == ['old', 'new']
    # A later call on the refreshed token reuses its client.
    assert await cp._open_stream({'model': 'm'}) == 'stream'
    assert made == ['old', 'new']
    assert [key[0] for key in cp._clients] == ['new']


# --- time to first token ----------------------------------------------------------


def _sink():
    seen: list[dict] = []
    return seen, usage.set_sink(seen.append)


def _check_timing(timing: dict) -> None:
    assert set(timing) >= {'open_ms', 'first_event_ms', 'ttft_ms', 'stream_ms'}
    assert 0 <= timing['open_ms'] <= timing['first_event_ms'] <= timing['ttft_ms'] <= timing['stream_ms']


async def test_plan_stream_records_ttft_and_service_tier(monkeypatch, caplog):
    async def gen():
        yield {'type': 'response.created', 'response': {}}
        await asyncio.sleep(0.02)
        yield {'type': 'response.reasoning_summary_text.delta', 'delta': 'Thinking'}
        await asyncio.sleep(0.02)
        yield {'type': 'response.output_text.delta', 'delta': 'Hi'}
        yield {'type': 'response.completed', 'response': {
            'service_tier': 'priority', 'usage': {'input_tokens': 10, 'output_tokens': 2}}}

    async def open_stream(params, client=None):
        await asyncio.sleep(0.01)
        return gen()

    monkeypatch.setattr(cp, '_open_stream', open_stream)
    seen, token = _sink()
    usage.note_model('chatgpt', 'gpt-test')
    try:
        with caplog.at_level(logging.INFO, logger='cognitrix.log'):
            last = None
            async for item in cp.stream(None, {'model': 'gpt-test'}):
                last = item
    finally:
        usage.reset_sink(token)
    assert last.error is None
    _check_timing(last.timing)
    assert last.timing['open_ms'] >= 10
    # The first event came well before the first answer text.
    assert last.timing['ttft_ms'] - last.timing['first_event_ms'] >= 30
    assert last.timing['service_tier'] == 'priority'
    # Token counts stay as they were; the timing goes out with them.
    assert last.usage == {'prompt_tokens': 10, 'completion_tokens': 2}
    assert seen[0]['prompt_tokens'] == 10 and seen[0]['ttft_ms'] == last.timing['ttft_ms']
    assert seen[0]['service_tier'] == 'priority'
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith('Model call timing'))
    assert 'provider=chatgpt' in line and 'model=gpt-test' in line and 'service_tier=priority' in line


async def test_plan_reply_without_text_has_no_ttft(monkeypatch):
    async def gen():
        yield {'type': 'response.output_item.done', 'item': {
            'type': 'function_call', 'name': 'f', 'arguments': '{}', 'call_id': 'c1'}}
        yield {'type': 'response.completed', 'response': {'usage': {'input_tokens': 1, 'output_tokens': 1}}}

    async def open_stream(params, client=None):
        return gen()

    monkeypatch.setattr(cp, '_open_stream', open_stream)
    out = await cp.respond(None, {'model': 'm'})
    assert out.tool_calls and out.timing['ttft_ms'] is None
    assert out.timing['first_event_ms'] is not None and 'service_tier' not in out.timing


def _chunk(content=None, usage_counts=None, tier=None):
    choices = [] if content is None else [types.SimpleNamespace(
        finish_reason=None, delta=types.SimpleNamespace(content=content, tool_calls=None))]
    usage_obj = types.SimpleNamespace(**usage_counts) if usage_counts else None
    return types.SimpleNamespace(choices=choices, usage=usage_obj, service_tier=tier)


async def test_openai_compatible_stream_records_ttft():
    async def chunks():
        yield _chunk('', tier='default')
        await asyncio.sleep(0.02)
        yield _chunk('Hello')
        yield _chunk(usage_counts={'prompt_tokens': 4, 'completion_tokens': 1})

    async def create(**params):
        return chunks()

    client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create)))
    seen, token = _sink()
    try:
        last = None
        async for item in LLMManager._handle_streaming_response(client, {'model': 'gpt-x'}):
            last = item
    finally:
        usage.reset_sink(token)
    assert last.error is None and last.llm_response == 'Hello'
    _check_timing(last.timing)
    # An empty delta is an event, not the first token.
    assert last.timing['ttft_ms'] - last.timing['first_event_ms'] >= 15
    assert last.timing['service_tier'] == 'default'
    assert last.usage == {'prompt_tokens': 4, 'completion_tokens': 1}
    assert seen[0]['ttft_ms'] == last.timing['ttft_ms']


async def test_failed_stream_still_reports_its_timing():
    async def create(**params):
        raise RuntimeError('boom')

    client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create)))
    last = None
    async for item in LLMManager._handle_streaming_response(client, {'model': 'gpt-x'}):
        last = item
    assert last.error and last.timing['ttft_ms'] is None and last.timing['stream_ms'] is not None


async def test_anthropic_stream_records_ttft():
    NS = types.SimpleNamespace

    class Events:
        def __aiter__(self):
            async def gen():
                yield NS(type='message_start', message=NS(usage=NS(
                    input_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0,
                    output_tokens=1, service_tier='standard')))
                await asyncio.sleep(0.02)
                yield NS(type='content_block_delta', index=0, delta=NS(type='text_delta', text='Hi'))
                yield NS(type='message_delta', delta=NS(stop_reason='end_turn'), usage=NS(output_tokens=3))
            return gen()

    class Messages:
        async def create(self, **params):
            return Events()

    client = NS(messages=Messages())
    last = None
    async for item in native.stream(client, {'model': 'claude-x', 'messages': []}):
        last = item
    assert last.llm_response == 'Hi'
    _check_timing(last.timing)
    assert last.timing['ttft_ms'] - last.timing['first_event_ms'] >= 15
    assert last.timing['service_tier'] == 'standard'
