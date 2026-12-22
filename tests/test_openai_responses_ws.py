"""Tests for #7 OpenAI API-key Responses WebSocket + previous_response_id chaining."""
from __future__ import annotations

import asyncio
import json
import types

import httpx
import openai
import pytest

from cognitrix import app_settings
from cognitrix.providers import base
from cognitrix.providers import openai_responses as oai_resp
from cognitrix.providers.base import LLM, LLMManager
from cognitrix.providers.openai_responses import (
    ResponsesSessionStore,
    ResponsesWebSocketPool,
    can_use_responses,
    turn_responses_session_key,
    ws_url_for,
)

TOOLS = [{
    'type': 'function',
    'function': {
        'name': 'get_weather',
        'description': 'Weather lookup',
        'parameters': {'type': 'object', 'properties': {'city': {'type': 'string'}}},
    },
}]


class _FakeClock:
    def __init__(self, t: float = 100.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


class _FakeWebSocket:
    """In-memory mock matching websockets 16 ClientConnection surface."""

    def __init__(self, handler):
        self._handler = handler
        self.sent: list[dict] = []
        self._inbox: asyncio.Queue = asyncio.Queue()
        self.state = types.SimpleNamespace(name='OPEN')
        self.closed_count = 0

    async def send(self, payload: str) -> None:
        data = json.loads(payload)
        self.sent.append(data)
        events = await self._handler(data, self)
        for ev in events:
            await self._inbox.put(ev)

    async def recv(self) -> str:
        item = await self._inbox.get()
        if isinstance(item, BaseException):
            raise item
        return json.dumps(item)

    async def close(self) -> None:
        self.state = types.SimpleNamespace(name='CLOSED')
        self.closed_count += 1


# --- gating & URL resolution --------------------------------------------------


def test_gating_accepts_only_official_openai_api_key_routes():
    official = LLM(provider='openai', model='gpt-5.4', api_key='sk-test', base_url='https://api.openai.com/v1')
    assert can_use_responses(official) is True
    assert ws_url_for(official) == 'wss://api.openai.com/v1/responses'

    eu = LLM(provider='openai', model='gpt-5.4', api_key='sk-test', base_url='https://eu.api.openai.com/v1')
    assert can_use_responses(eu) is True
    assert ws_url_for(eu) == 'wss://eu.api.openai.com/v1/responses'

    # Default empty base_url on openai provider
    default_ns = types.SimpleNamespace(provider='openai', model='gpt-5.4', api_key='sk-test', base_url='')
    assert can_use_responses(default_ns) is True
    assert ws_url_for(default_ns) == 'wss://api.openai.com/v1/responses'

    # Disabled via app_settings
    app_settings.override('COGNITRIX_OPENAI_RESPONSES_WS', 'false')
    try:
        assert can_use_responses(official) is False
    finally:
        app_settings.override('COGNITRIX_OPENAI_RESPONSES_WS', None)

    # Strictly excluded routes: chatgpt plan, Azure, OpenRouter, Ollama, custom proxy, side jobs
    for bad in (
        LLM(provider='chatgpt', model='gpt-6.1-sol'),
        LLM(provider='openai', model='gpt-5.4', api_key='sk-test', base_url='https://my-res.openai.azure.com/openai/v1'),
        LLM(provider='openrouter', model='openai/gpt-5.4', api_key='or-key'),
        LLM(provider='ollama', model='llama3.2', api_key='ollama', base_url='http://localhost:11434/v1'),
        LLM(provider='openai', model='gpt-5.4', api_key='sk-test', base_url='https://proxy.example.com/v1'),
        LLM(provider='openai', model='gpt-5.4', api_key='sk-test', side_for='openai/gpt-6.2-astra'),
    ):
        assert can_use_responses(bad) is False


# --- ResponsesSessionStore delta chaining, resets, LRU & TTL ------------------


def test_session_store_chains_delta_tool_outputs_and_resets_on_changes():
    clock = _FakeClock()
    store = ResponsesSessionStore(max_entries=256, ttl_seconds=1800.0, clock=clock)

    turn1 = [
        {'role': 'system', 'content': 'You are helpful.'},
        {'role': 'user', 'content': 'Weather in Rome?'},
    ]
    prev1, instr1, items1, conv1, ih1, th1 = store.plan_request('s1', turn1, model='gpt-5.4', tools=TOOLS)
    assert prev1 is None
    assert instr1 == 'You are helpful.'
    assert len(items1) == 1 and items1[0]['role'] == 'user'

    store.record(
        's1', response_id='resp_1', conv_messages=conv1, model='gpt-5.4',
        instructions_hash=ih1, tools_hash=th1, assistant_text='', pending_call_ids=['call_1'],
    )

    # Turn 2 (tool loop): sends ONLY function_call_output with previous_response_id='resp_1'
    turn2 = [
        *turn1,
        {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': 'call_1', 'type': 'function', 'function': {'name': 'get_weather', 'arguments': '{"city":"Rome"}'}},
        ]},
        {'role': 'tool', 'tool_call_id': 'call_1', 'content': 'Sunny 22C'},
    ]
    prev2, _, items2, conv2, ih2, th2 = store.plan_request('s1', turn2, model='gpt-5.4', tools=TOOLS)
    assert prev2 == 'resp_1'
    assert items2 == [{'type': 'function_call_output', 'call_id': 'call_1', 'output': 'Sunny 22C'}]

    store.record(
        's1', response_id='resp_2', conv_messages=conv2, model='gpt-5.4',
        instructions_hash=ih2, tools_hash=th2, assistant_text='It is sunny and 22C.', pending_call_ids=[],
    )

    # Turn 3 (follow-up user turn): sends ONLY the new user message with previous_response_id='resp_2'
    turn3 = [
        *turn2,
        {'role': 'assistant', 'content': 'It is sunny and 22C.'},
        {'role': 'user', 'content': 'And Milan?'},
    ]
    prev3, _, items3, _, _, _ = store.plan_request('s1', turn3, model='gpt-5.4', tools=TOOLS)
    assert prev3 == 'resp_2'
    assert items3 == [{'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'And Milan?'}]}]

    # Reset on compaction (fewer / summarized messages)
    compacted = [
        {'role': 'system', 'content': 'You are helpful.'},
        {'role': 'user', 'content': '[Summary] Checked Rome.'},
        {'role': 'user', 'content': 'And Milan?'},
    ]
    prev_c, _, items_c, _, _, _ = store.plan_request('s1', compacted, model='gpt-5.4', tools=TOOLS)
    assert prev_c is None and len(items_c) == 2

    # Re-seed and check resets on model, instructions, tools, and history edit
    for label, mutated_msgs, mut_model, mut_tools in (
        ('model_change', turn3, 'gpt-5.4-mini', TOOLS),
        ('instructions_change', [{'role': 'system', 'content': 'New instructions.'}, *turn3[1:]], 'gpt-5.4', TOOLS),
        ('tools_change', turn3, 'gpt-5.4', []),
        ('history_edit', [turn3[0], {'role': 'user', 'content': 'Weather in Paris?'}, *turn3[2:]], 'gpt-5.4', TOOLS),
        ('assistant_edit', [*turn3[:-2], {'role': 'assistant', 'content': 'Edited reply.'}, turn3[-1]], 'gpt-5.4', TOOLS),
    ):
        store.record(
            's1', response_id='resp_2', conv_messages=conv2, model='gpt-5.4',
            instructions_hash=ih2, tools_hash=th2, assistant_text='It is sunny and 22C.', pending_call_ids=[],
        )
        prev_m, _, _, _, _, _ = store.plan_request('s1', mutated_msgs, model=mut_model, tools=mut_tools)
        assert prev_m is None, f'Expected chain reset for {label}'


def test_session_store_lru_eviction_and_ttl_expiry():
    clock = _FakeClock()
    store = ResponsesSessionStore(max_entries=2, ttl_seconds=60.0, clock=clock)

    for sid in ('a', 'b'):
        store.record(sid, response_id=f'r_{sid}', conv_messages=[{'role': 'user', 'content': sid}],
                     model='gpt-5.4', instructions_hash='i', tools_hash='t')
    # Touch 'a' so 'b' becomes LRU
    assert store.get('a') is not None
    store.record('c', response_id='r_c', conv_messages=[{'role': 'user', 'content': 'c'}],
                 model='gpt-5.4', instructions_hash='i', tools_hash='t')
    assert store.get('b') is None
    assert store.get('a') is not None and store.get('c') is not None

    # Advance past TTL -> entries expire
    clock.advance(61.0)
    assert store.get('a') is None
    assert store.get('c') is None
    assert len(store) == 0


# --- WebSocket pool reuse, locking, streaming metrics & fallbacks -------------


async def test_ws_pool_reuses_connection_chains_turns_and_records_metrics():
    created_sockets: list[_FakeWebSocket] = []
    turn_counter = 0

    async def ws_handler(req: dict, _ws: _FakeWebSocket):
        nonlocal turn_counter
        turn_counter += 1
        assert req['type'] == 'response.create'
        assert 'stream' not in req  # implicit over WebSocket
        if turn_counter == 1:
            return [
                {'type': 'response.created', 'response': {'id': 'resp_ws_1', 'service_tier': 'priority'}},
                {'type': 'response.output_item.added', 'item': {'type': 'function_call', 'call_id': 'c1', 'name': 'get_weather'}},
                {'type': 'response.output_item.done', 'item': {
                    'type': 'function_call', 'call_id': 'c1', 'name': 'get_weather', 'arguments': '{"city":"Rome"}',
                }},
                {'type': 'response.completed', 'response': {
                    'id': 'resp_ws_1', 'service_tier': 'priority',
                    'usage': {'input_tokens': 100, 'output_tokens': 12, 'input_tokens_details': {'cached_tokens': 80}},
                }},
            ]
        return [
            {'type': 'response.created', 'response': {'id': 'resp_ws_2', 'service_tier': 'priority'}},
            {'type': 'response.output_text.delta', 'delta': 'Rome is '},
            {'type': 'response.output_text.delta', 'delta': 'sunny!'},
            {'type': 'response.completed', 'response': {
                'id': 'resp_ws_2', 'service_tier': 'priority',
                'usage': {'input_tokens': 25, 'output_tokens': 6, 'input_tokens_details': {'cached_tokens': 20}},
            }},
        ]

    async def fake_connect(url, *, additional_headers, **kwargs):
        assert url == 'wss://api.openai.com/v1/responses'
        assert additional_headers['Authorization'] == 'Bearer sk-ws-test'
        ws = _FakeWebSocket(ws_handler)
        created_sockets.append(ws)
        return ws

    store = ResponsesSessionStore()
    pool = ResponsesWebSocketPool(connect_fn=fake_connect)
    llm = LLM(provider='openai', model='gpt-5.4', api_key='sk-ws-test', base_url='https://api.openai.com/v1',
              service_tier='fast', text_verbosity='low')

    try:
        # Turn 1: full input over WS
        msgs1 = [{'role': 'system', 'content': 'Sys'}, {'role': 'user', 'content': 'Weather?'}]
        last1 = None
        async for chunk in oai_resp.stream(llm, msgs1, TOOLS, None, session_key='s-ws', store=store, pool=pool):
            last1 = chunk
        assert last1 is not None and last1.error is None
        assert last1.tool_calls == [{'name': 'get_weather', 'arguments': {'city': 'Rome'}, 'tool_call_id': 'c1'}]
        assert last1.usage == {'prompt_tokens': 100, 'completion_tokens': 12, 'cached_tokens': 80}
        assert last1.timing['service_tier'] == 'priority'

        # Turn 2: reuses the SAME socket and sends ONLY function_call_output with previous_response_id
        msgs2 = [
            *msgs1,
            {'role': 'assistant', 'content': None, 'tool_calls': [
                {'id': 'c1', 'type': 'function', 'function': {'name': 'get_weather', 'arguments': '{"city":"Rome"}'}},
            ]},
            {'role': 'tool', 'tool_call_id': 'c1', 'content': 'Sunny 22C'},
        ]
        streamed_text = ''
        last2 = None
        async for chunk in oai_resp.stream(llm, msgs2, TOOLS, None, session_key='s-ws', store=store, pool=pool):
            streamed_text += chunk.current_chunk
            last2 = chunk
        assert streamed_text == 'Rome is sunny!'
        assert last2.llm_response == 'Rome is sunny!'
        assert last2.usage == {'prompt_tokens': 25, 'completion_tokens': 6, 'cached_tokens': 20}
        assert last2.timing['ttft_ms'] is not None
        assert last2.timing['service_tier'] == 'priority'

        # Single persistent WS connection reused across both turns
        assert len(created_sockets) == 1
        sent = created_sockets[0].sent
        assert len(sent) == 2
        assert 'previous_response_id' not in sent[0]
        assert sent[0]['service_tier'] == 'priority'
        assert sent[0]['text'] == {'verbosity': 'low'}
        assert sent[1]['previous_response_id'] == 'resp_ws_1'
        assert sent[1]['input'] == [{'type': 'function_call_output', 'call_id': 'c1', 'output': 'Sunny 22C'}]
    finally:
        await pool.close_all()


async def test_ws_pool_serializes_concurrent_calls_per_session():
    active = 0
    max_active = 0

    async def ws_handler(req: dict, _ws: _FakeWebSocket):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.03)
        active -= 1
        return [
            {'type': 'response.output_text.delta', 'delta': 'ok'},
            {'type': 'response.completed', 'response': {'id': 'r1', 'usage': {'input_tokens': 1, 'output_tokens': 1}}},
        ]

    async def fake_connect(url, *, additional_headers, **kwargs):
        return _FakeWebSocket(ws_handler)

    pool = ResponsesWebSocketPool(connect_fn=fake_connect)
    store = ResponsesSessionStore()
    llm = LLM(provider='openai', model='gpt-5.4', api_key='sk-lock', base_url='https://api.openai.com/v1')
    try:
        r1, r2 = await asyncio.gather(
            oai_resp.respond(llm, [{'role': 'user', 'content': 'a'}], None, None, session_key='same', store=store, pool=pool),
            oai_resp.respond(llm, [{'role': 'user', 'content': 'b'}], None, None, session_key='same', store=store, pool=pool),
        )
        assert r1.llm_response == 'ok' and r2.llm_response == 'ok'
        assert max_active == 1
    finally:
        await pool.close_all()


async def test_ws_failure_falls_back_to_http_and_retries_expired_previous_response_id():
    http_calls: list[dict] = []

    async def broken_connect(url, *, additional_headers, **kwargs):
        raise OSError('WebSocket handshake rejected (426)')

    class FakeResponsesAPI:
        async def create(self, **params):
            http_calls.append(dict(params))
            assert params['stream'] is True
            if 'previous_response_id' in params:
                req = httpx.Request('POST', 'https://api.openai.com/v1/responses')
                raise openai.BadRequestError(
                    'previous_response_id not found or expired',
                    response=httpx.Response(400, request=req),
                    body={'error': {'code': 'previous_response_not_found', 'message': 'previous_response_id expired'}},
                )

            async def _events():
                yield {'type': 'response.created', 'response': {'id': 'resp_http_2', 'service_tier': 'default'}}
                yield {'type': 'response.output_text.delta', 'delta': 'Recovered via HTTP'}
                yield {'type': 'response.completed', 'response': {
                    'id': 'resp_http_2', 'service_tier': 'default',
                    'usage': {'input_tokens': 30, 'output_tokens': 4},
                }}

            return _events()

    client = types.SimpleNamespace(responses=FakeResponsesAPI())
    store = ResponsesSessionStore()
    pool = ResponsesWebSocketPool(connect_fn=broken_connect)
    llm = LLM(provider='openai', model='gpt-5.4', api_key='sk-http', base_url='https://api.openai.com/v1')

    # Seed an expired chain so the HTTP fallback first sends previous_response_id,
    # receives previous_response_not_found, invalidates the chain, and retries full input once.
    msgs1 = [{'role': 'user', 'content': 'first'}]
    _, _, _, conv1, ih1, th1 = store.plan_request('s-fb', msgs1, model='gpt-5.4', tools=None)
    store.record('s-fb', response_id='resp_expired', conv_messages=conv1, model='gpt-5.4',
                 instructions_hash=ih1, tools_hash=th1, assistant_text='first reply')

    msgs2 = [
        {'role': 'user', 'content': 'first'},
        {'role': 'assistant', 'content': 'first reply'},
        {'role': 'user', 'content': 'second'},
    ]
    reply = await oai_resp.respond(llm, msgs2, None, client, session_key='s-fb', store=store, pool=pool)
    assert reply.error is None
    assert reply.llm_response == 'Recovered via HTTP'
    assert reply.timing['service_tier'] == 'default'
    assert len(http_calls) == 2
    assert http_calls[0]['previous_response_id'] == 'resp_expired'
    assert len(http_calls[0]['input']) == 1
    assert 'previous_response_id' not in http_calls[1]
    assert len(http_calls[1]['input']) == 3
    # Chain now tracks the new response id from HTTP fallback.
    assert store.get('s-fb').last_response_id == 'resp_http_2'


async def test_generate_response_wires_responses_ws_and_falls_back_to_chat_completions(monkeypatch):
    cc_called: list[dict] = []

    async def broken_connect(url, *, additional_headers, **kwargs):
        raise ConnectionError('ws unavailable')

    class BrokenResponsesAPI:
        async def create(self, **params):
            req = httpx.Request('POST', 'https://api.openai.com/v1/responses')
            raise openai.BadRequestError(
                'Responses endpoint unavailable for this model',
                response=httpx.Response(400, request=req),
                body={'error': {'message': 'model unsupported on responses'}},
            )

    async def fake_cc_non_stream(_client, params):
        cc_called.append(dict(params))
        return types.SimpleNamespace(llm_response='Chat Completions fallback', error=None)

    fake_client = types.SimpleNamespace(responses=BrokenResponsesAPI())
    monkeypatch.setattr(base, 'assert_key_destination_allowed', lambda *a, **k: None)
    monkeypatch.setattr(base, '_get_or_create_client', lambda *a, **k: fake_client)
    monkeypatch.setattr(LLMManager, '_handle_non_streaming_response', staticmethod(fake_cc_non_stream))
    monkeypatch.setattr(oai_resp, '_default_pool', ResponsesWebSocketPool(connect_fn=broken_connect))
    monkeypatch.setattr(oai_resp, '_default_store', ResponsesSessionStore())

    llm = LLM(provider='openai', model='gpt-5.4', api_key='sk-test', base_url='https://api.openai.com/v1')
    tok = turn_responses_session_key.set('sess-cc-fb')
    try:
        res = await LLMManager.generate_response(llm, [{'role': 'user', 'content': 'hello'}], stream=False)
    finally:
        turn_responses_session_key.reset(tok)

    assert res.llm_response == 'Chat Completions fallback'
    assert len(cc_called) == 1


async def test_ws_expired_previous_response_id_retries_full_input_over_ws():
    sockets: list[_FakeWebSocket] = []

    async def ws_handler(req: dict, _ws: _FakeWebSocket):
        if 'previous_response_id' in req:
            return [{
                'type': 'error',
                'status': 400,
                'error': {'code': 'previous_response_not_found', 'message': 'previous_response_id expired'},
            }]
        return [
            {'type': 'response.created', 'response': {'id': 'resp_fresh'}},
            {'type': 'response.output_text.delta', 'delta': 'Full retry ok'},
            {'type': 'response.completed', 'response': {
                'id': 'resp_fresh',
                'usage': {'input_tokens': 20, 'output_tokens': 3},
            }},
        ]

    async def fake_connect(url, *, additional_headers, **kwargs):
        ws = _FakeWebSocket(ws_handler)
        sockets.append(ws)
        return ws

    store = ResponsesSessionStore()
    pool = ResponsesWebSocketPool(connect_fn=fake_connect)
    llm = LLM(provider='openai', model='gpt-5.4', api_key='sk-ws', base_url='https://api.openai.com/v1')
    try:
        msgs1 = [{'role': 'user', 'content': 'hello'}]
        _, _, _, conv1, ih1, th1 = store.plan_request('s-exp', msgs1, model='gpt-5.4', tools=None)
        store.record('s-exp', response_id='resp_old', conv_messages=conv1, model='gpt-5.4',
                     instructions_hash=ih1, tools_hash=th1, assistant_text='hi')

        msgs2 = [
            {'role': 'user', 'content': 'hello'},
            {'role': 'assistant', 'content': 'hi'},
            {'role': 'user', 'content': 'again'},
        ]
        reply = await oai_resp.respond(llm, msgs2, None, None, session_key='s-exp', store=store, pool=pool)
        assert reply.error is None
        assert reply.llm_response == 'Full retry ok'
        assert len(sockets) == 1
        assert len(sockets[0].sent) == 2
        assert sockets[0].sent[0]['previous_response_id'] == 'resp_old'
        assert 'previous_response_id' not in sockets[0].sent[1]
        assert len(sockets[0].sent[1]['input']) == 3
        assert store.get('s-exp').last_response_id == 'resp_fresh'
    finally:
        await pool.close_all()


async def test_ws_midstream_close_discards_socket_and_invalidates_chain():
    sockets: list[_FakeWebSocket] = []

    async def ws_handler(req: dict, _ws: _FakeWebSocket):
        return [
            {'type': 'response.created', 'response': {'id': 'resp_partial'}},
            {'type': 'response.output_text.delta', 'delta': 'partial'},
            ConnectionResetError('dropped mid-stream'),
        ]

    async def fake_connect(url, *, additional_headers, **kwargs):
        ws = _FakeWebSocket(ws_handler)
        sockets.append(ws)
        return ws

    store = ResponsesSessionStore()
    pool = ResponsesWebSocketPool(connect_fn=fake_connect)
    llm = LLM(provider='openai', model='gpt-5.4', api_key='sk-drop', base_url='https://api.openai.com/v1')
    try:
        chunks = [c async for c in oai_resp.stream(llm, [{'role': 'user', 'content': 'hi'}], None, None,
                                                   session_key='s-drop', store=store, pool=pool)]
        assert chunks[-1].error is not None
        assert store.get('s-drop') is None
        assert len(sockets) == 1 and sockets[0].closed_count >= 1
    finally:
        await pool.close_all()

