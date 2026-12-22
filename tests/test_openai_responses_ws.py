"""Tests for #7 OpenAI API-key Responses WebSocket + previous_response_id chaining."""
from __future__ import annotations

import asyncio
import gc
import json
import types
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import openai
import pytest

from cognitrix import app_settings
from cognitrix.providers import anthropic_native, base, chatgpt_plan
from cognitrix.providers import openai_responses as oai_resp
from cognitrix.providers.base import LLM, LLMManager
from cognitrix.providers.openai_responses import (
    ResponsesSessionStore,
    ResponsesWebSocketPool,
    can_use_responses,
    turn_responses_session_key,
    ws_url_for,
)


@pytest.fixture(autouse=True)
def _clear_unsupported_param_cache():
    oai_resp._UNSUPPORTED_PARAMS.clear()
    yield
    oai_resp._UNSUPPORTED_PARAMS.clear()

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


# --- H7: in-use socket protection (TTL, LRU, cross-loop close guard) ----------


async def test_ws_pool_skips_in_use_sockets_in_ttl_and_lru_and_guards_cross_loop_close():
    clock = _FakeClock(100.0)
    sockets: list[_FakeWebSocket] = []

    async def fake_connect(url, *, additional_headers, **kwargs):
        ws = _FakeWebSocket(lambda req, _ws: asyncio.sleep(0, result=[]))
        sockets.append(ws)
        return ws

    pool = ResponsesWebSocketPool(
        max_connections=2,
        idle_ttl_seconds=300.0,
        connect_fn=fake_connect,
        clock=clock,
    )
    try:
        ws1 = await pool.acquire('s1', 'wss://api.openai.com/v1/responses', 'sk-1')
        assert pool.is_in_use(ws1) is True

        # Advance well past idle TTL while ws1 is still checked out.
        clock.advance(400.0)
        ws2 = await pool.acquire('s2', 'wss://api.openai.com/v1/responses', 'sk-1')
        assert ws1.closed_count == 0
        assert pool.is_in_use(ws1) is True

        # Releasing s2 makes s2 idle while s1 (older) remains in-use.
        # Acquiring s3 exceeds max_connections=2: idle s2 is evicted, in-use s1 is preserved.
        pool.release('s2', ws2)
        ws3 = await pool.acquire('s3', 'wss://api.openai.com/v1/responses', 'sk-1')
        assert ws2.closed_count == 1
        assert ws1.closed_count == 0
        assert ws3.closed_count == 0

        # Both s1 and s3 are in-use; acquiring s4 must NOT evict either in-use socket.
        ws4 = await pool.acquire('s4', 'wss://api.openai.com/v1/responses', 'sk-1')
        assert ws1.closed_count == 0 and ws3.closed_count == 0 and ws4.closed_count == 0

        # Release ws1 at t=500 -> refreshes last_used to 500.
        pool.release('s1', ws1)
        assert pool.is_in_use(ws1) is False
        pool.release('s3', ws3)
        pool.release('s4', ws4)

        # Cross-loop close guard: an expired socket owned by another open loop must NOT be awaited/closed here.
        foreign_closed = []

        class _ForeignSocket:
            state = types.SimpleNamespace(name='OPEN')

            async def close(self):
                foreign_closed.append(True)
                raise AssertionError('must not await close on foreign event loop')

        foreign_loop = types.SimpleNamespace(is_closed=lambda: False)
        foreign_ws = _ForeignSocket()
        pool._connections[('foreign', 'wss://api.openai.com/v1/responses', 'abc')] = (foreign_loop, foreign_ws, 0.0)

        # Advance 100s (total 100s since ws1 released < 300s TTL), trigger sweep via s5.
        clock.advance(100.0)
        # Re-raise max_connections so LRU doesn't evict ws1 yet; check TTL specifically.
        pool.max_connections = 10
        ws5 = await pool.acquire('s5', 'wss://api.openai.com/v1/responses', 'sk-1')
        assert foreign_closed == []
        assert ('foreign', 'wss://api.openai.com/v1/responses', 'abc') not in pool._connections
        assert ws1.closed_count == 0  # refreshed at release (t=500), still within 300s TTL

        # Advance past TTL since ws1 release (100 + 250 = 350 > 300s) -> idle ws1 is evicted and closed.
        clock.advance(250.0)
        ws6 = await pool.acquire('s6', 'wss://api.openai.com/v1/responses', 'sk-1')
        assert ws1.closed_count == 1
        pool.release('s5', ws5)
        pool.release('s6', ws6)
    finally:
        await pool.close_all()


async def test_ws_pool_long_streaming_session_survives_concurrent_acquire_past_ttl():
    clock = _FakeClock(0.0)
    gate = asyncio.Event()
    started = asyncio.Event()

    async def ws_handler(req: dict, _ws: _FakeWebSocket):
        user_text = req['input'][0]['content'][0]['text']
        if user_text == 'slow':
            started.set()
            await gate.wait()
        return [
            {'type': 'response.created', 'response': {'id': f'resp_{user_text}'}},
            {'type': 'response.output_text.delta', 'delta': f'done:{user_text}'},
            {'type': 'response.completed', 'response': {
                'id': f'resp_{user_text}', 'usage': {'input_tokens': 5, 'output_tokens': 2},
            }},
        ]

    async def fake_connect(url, *, additional_headers, **kwargs):
        return _FakeWebSocket(ws_handler)

    pool = ResponsesWebSocketPool(max_connections=1, idle_ttl_seconds=300.0, connect_fn=fake_connect, clock=clock)
    store = ResponsesSessionStore()
    llm = LLM(provider='openai', model='gpt-5.4', api_key='sk-conc', base_url='https://api.openai.com/v1')
    try:
        slow_task = asyncio.create_task(
            oai_resp.respond(llm, [{'role': 'user', 'content': 'slow'}], None, None,
                             session_key='s-slow', store=store, pool=pool)
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        clock.advance(500.0)  # Exceeds idle_ttl_seconds AND max_connections=1
        fast_res = await oai_resp.respond(
            llm, [{'role': 'user', 'content': 'fast'}], None, None,
            session_key='s-fast', store=store, pool=pool,
        )
        assert fast_res.error is None and fast_res.llm_response == 'done:fast'
        gate.set()
        slow_res = await slow_task
        assert slow_res.error is None and slow_res.llm_response == 'done:slow'
    finally:
        await pool.close_all()


# --- H8: HTTP Responses transient retries, billing fail-fast & task accounting -


async def test_http_responses_retries_transient_errors_and_fails_fast_on_billing(monkeypatch):
    monkeypatch.setattr(oai_resp.asyncio, 'sleep', AsyncMock())
    delays: list[int] = []

    def fake_delay(_err, attempt):
        delays.append(attempt)
        return 0.01

    monkeypatch.setattr(base, '_retry_delay', fake_delay)

    async def broken_connect(*a, **k):
        raise OSError('ws disabled')

    req = httpx.Request('POST', 'https://api.openai.com/v1/responses')

    # 1. Transient 503 + APITimeoutError retry and recover on attempt 3.
    errors_two = [
        openai.InternalServerError('overloaded', response=httpx.Response(503, request=req), body=None),
        openai.APITimeoutError(request=req),
    ]
    attempts = 0

    class TwoStepRecoverAPI:
        async def create(self, **params):
            nonlocal attempts
            attempts += 1
            if attempts <= len(errors_two):
                raise errors_two[attempts - 1]

            async def _events():
                yield {'type': 'response.output_text.delta', 'delta': 'recovered'}
                yield {'type': 'response.completed', 'response': {
                    'id': 'resp_ok', 'usage': {'input_tokens': 10, 'output_tokens': 3},
                }}

            return _events()

    llm = LLM(provider='openai', model='gpt-6.1-sol', api_key='sk-retry', base_url='https://api.openai.com/v1')
    pool = ResponsesWebSocketPool(connect_fn=broken_connect)
    store = ResponsesSessionStore()
    reply = await oai_resp.respond(
        llm, [{'role': 'user', 'content': 'hi'}], TOOLS, types.SimpleNamespace(responses=TwoStepRecoverAPI()),
        session_key='s-h8', fallback=None, store=store, pool=pool,
    )
    assert reply.error is None and reply.llm_response == 'recovered'
    assert attempts == 3
    assert delays == [1, 2]

    # 2. 429 rate-limit gets up to _MAX_RATE_LIMIT_ATTEMPTS (6) attempts.
    rl_attempts = 0
    delays.clear()

    class RateLimitedAPI:
        async def create(self, **params):
            nonlocal rl_attempts
            rl_attempts += 1
            if rl_attempts < 5:
                raise openai.RateLimitError(
                    'rpm limit', response=httpx.Response(429, request=req),
                    body={'error': {'message': 'Rate limit reached per minute'}},
                )

            async def _events():
                yield {'type': 'response.output_text.delta', 'delta': 'after-429s'}
                yield {'type': 'response.completed', 'response': {'id': 'r_429', 'usage': {'input_tokens': 2, 'output_tokens': 1}}}

            return _events()

    rl_reply = await oai_resp.respond(
        llm, [{'role': 'user', 'content': 'hi'}], TOOLS, types.SimpleNamespace(responses=RateLimitedAPI()),
        session_key='s-h8-rl', fallback=None, store=store, pool=pool,
    )
    assert rl_reply.error is None and rl_reply.llm_response == 'after-429s'
    assert rl_attempts == 5

    # 3. Exhausted APIConnectionError stops after _MAX_ATTEMPTS (3).
    conn_attempts = 0

    class BrokenConnAPI:
        async def create(self, **params):
            nonlocal conn_attempts
            conn_attempts += 1
            raise openai.APIConnectionError(request=req)

    conn_reply = await oai_resp.respond(
        llm, [{'role': 'user', 'content': 'hi'}], TOOLS, types.SimpleNamespace(responses=BrokenConnAPI()),
        session_key='s-h8-conn', fallback=None, store=store, pool=pool,
    )
    assert conn_reply.error is not None
    assert conn_attempts == base._MAX_ATTEMPTS

    # 4. Billing/quota 429 fails fast on attempt 1 (zero retries).
    billing_attempts = 0

    class BillingAPI:
        async def create(self, **params):
            nonlocal billing_attempts
            billing_attempts += 1
            raise openai.RateLimitError(
                'You exceeded your current quota',
                response=httpx.Response(429, request=req),
                body={'error': {'code': 'insufficient_quota', 'message': 'insufficient_quota'}},
            )

    billing_reply = await oai_resp.respond(
        llm, [{'role': 'user', 'content': 'hi'}], TOOLS, types.SimpleNamespace(responses=BillingAPI()),
        session_key='s-h8-bill', fallback=None, store=store, pool=pool,
    )
    assert billing_reply.error is not None
    assert billing_attempts == 1


async def test_http_responses_integrates_task_accounting_retries_and_propagates_budget_error(monkeypatch):
    from contextlib import asynccontextmanager

    from cognitrix.tasks.accounting import task_accounting_scope
    from cognitrix.tasks.budget import BudgetExceeded, BudgetLedger, TaskBudget

    monkeypatch.setattr(oai_resp.asyncio, 'sleep', AsyncMock())
    monkeypatch.setattr(base, '_retry_delay', lambda _e, _a: 0.01)

    async def broken_connect(*a, **k):
        raise OSError('ws unavailable')

    class _NoopLimiter:
        @asynccontextmanager
        async def slot(self, *_a, **_k):
            yield

    req = httpx.Request('POST', 'https://api.openai.com/v1/responses')
    calls = 0

    class FlakyAPI:
        async def create(self, **params):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise openai.APITimeoutError(request=req)

            async def _events():
                yield {'type': 'response.output_text.delta', 'delta': 'accounted'}
                yield {'type': 'response.completed', 'response': {
                    'id': 'resp_acct', 'usage': {'input_tokens': 6, 'output_tokens': 4},
                }}

            return _events()

    fake_client = types.SimpleNamespace(responses=FlakyAPI())
    monkeypatch.setattr(base, 'assert_key_destination_allowed', lambda *a, **k: None)
    monkeypatch.setattr(base, '_get_or_create_client', lambda *a, **k: fake_client)
    monkeypatch.setattr(oai_resp, '_default_pool', ResponsesWebSocketPool(connect_fn=broken_connect))
    monkeypatch.setattr(oai_resp, '_default_store', ResponsesSessionStore())

    llm = LLM(provider='openai', model='gpt-6.1-sol', api_key='sk-acct', base_url='https://api.openai.com/v1', max_tokens=100)
    ledger = BudgetLedger(
        TaskBudget(max_llm_calls=2, max_retries=1, max_tokens=500, max_cost_usd=Decimal('1')),
        pricing={'openai/gpt-6.1-sol': {'prompt_per_million': '1', 'completion_per_million': '10'}},
    )
    tok = turn_responses_session_key.set('sess-acct-ok')
    try:
        async with task_accounting_scope(ledger, actor_key='u1', limiter=_NoopLimiter()):
            res = await llm([{'role': 'user', 'content': 'hello'}], stream=False, tools=TOOLS)
    finally:
        turn_responses_session_key.reset(tok)

    assert res.error is None and res.llm_response == 'accounted'
    assert calls == 2
    snap = ledger.snapshot()
    assert snap['llm_calls'] == 2
    assert snap['retries'] == 1
    assert snap['reserved_tokens'] == 0

    # With max_retries=0, BudgetExceeded propagates cleanly (never downgraded to string error).
    calls = 0
    tight_ledger = BudgetLedger(TaskBudget(max_llm_calls=3, max_retries=0, max_tokens=500))
    tok = turn_responses_session_key.set('sess-acct-tight')
    try:
        async with task_accounting_scope(tight_ledger, actor_key='u1', limiter=_NoopLimiter()):
            with pytest.raises(BudgetExceeded, match='retries'):
                await llm([{'role': 'user', 'content': 'hello'}], stream=False, tools=TOOLS)
    finally:
        turn_responses_session_key.reset(tok)
    assert calls == 1


# --- H9: WS send/recv timeouts discard socket & fall back to HTTP -------------


async def test_ws_send_and_recv_timeouts_discard_and_fallback_to_http(monkeypatch):
    monkeypatch.setattr(oai_resp, 'DEFAULT_WS_SEND_TIMEOUT_SECONDS', 0.02)
    monkeypatch.setattr(oai_resp, 'DEFAULT_WS_RECV_TIMEOUT_SECONDS', 0.02)

    http_calls: list[dict] = []

    class FakeHTTP:
        async def create(self, **params):
            http_calls.append(dict(params))

            async def _events():
                yield {'type': 'response.output_text.delta', 'delta': 'http-fallback'}
                yield {'type': 'response.completed', 'response': {
                    'id': 'resp_http', 'usage': {'input_tokens': 4, 'output_tokens': 2},
                }}

            return _events()

    client = types.SimpleNamespace(responses=FakeHTTP())
    llm = LLM(provider='openai', model='gpt-5.4', api_key='sk-to', base_url='https://api.openai.com/v1')

    # 1. Hung recv() before any output -> discard socket & fall back to HTTP.
    hung_recv_sockets = []

    class _HungRecvWS:
        state = types.SimpleNamespace(name='OPEN')
        closed_count = 0

        async def send(self, payload: str) -> None:
            return None

        async def recv(self) -> str:
            await asyncio.sleep(5)
            return '{}'

        async def close(self) -> None:
            self.state = types.SimpleNamespace(name='CLOSED')
            self.closed_count += 1

    async def connect_hung_recv(*a, **k):
        ws = _HungRecvWS()
        hung_recv_sockets.append(ws)
        return ws

    pool = ResponsesWebSocketPool(connect_fn=connect_hung_recv)
    store = ResponsesSessionStore()
    try:
        res = await oai_resp.respond(
            llm, [{'role': 'user', 'content': 'hi'}], None, client,
            session_key='s-recv-to', store=store, pool=pool,
        )
        assert res.error is None and res.llm_response == 'http-fallback'
        assert len(hung_recv_sockets) == 1 and hung_recv_sockets[0].closed_count >= 1
        assert len(http_calls) == 1
    finally:
        await pool.close_all()

    # 2. Hung send() -> discard socket & fall back to HTTP.
    hung_send_sockets = []

    class _HungSendWS(_HungRecvWS):
        async def send(self, payload: str) -> None:
            await asyncio.sleep(5)

    async def connect_hung_send(*a, **k):
        ws = _HungSendWS()
        hung_send_sockets.append(ws)
        return ws

    http_calls.clear()
    pool2 = ResponsesWebSocketPool(connect_fn=connect_hung_send)
    try:
        res2 = await oai_resp.respond(
            llm, [{'role': 'user', 'content': 'hi'}], None, client,
            session_key='s-send-to', store=store, pool=pool2,
        )
        assert res2.error is None and res2.llm_response == 'http-fallback'
        assert len(hung_send_sockets) == 1 and hung_send_sockets[0].closed_count >= 1
        assert len(http_calls) == 1
    finally:
        await pool2.close_all()

    # 3. Hung recv() AFTER partial output -> error, discard socket, NO HTTP fallback.
    partial_sockets = []

    class _PartialHangWS(_HungRecvWS):
        def __init__(self):
            self._n = 0

        async def recv(self) -> str:
            self._n += 1
            if self._n == 1:
                return json.dumps({'type': 'response.output_text.delta', 'delta': 'partial '})
            await asyncio.sleep(5)
            return '{}'

    async def connect_partial(*a, **k):
        ws = _PartialHangWS()
        partial_sockets.append(ws)
        return ws

    http_calls.clear()
    pool3 = ResponsesWebSocketPool(connect_fn=connect_partial)
    try:
        chunks = [c async for c in oai_resp.stream(
            llm, [{'role': 'user', 'content': 'hi'}], None, client,
            session_key='s-partial-to', store=store, pool=pool3,
        )]
        assert chunks[-1].error is not None and 'timed out' in chunks[-1].error.lower()
        assert len(partial_sockets) == 1 and partial_sockets[0].closed_count >= 1
        assert http_calls == []
    finally:
        await pool3.close_all()


# --- M2: WeakValueDictionary locks & close_session pruning --------------------


async def test_ws_pool_locks_do_not_leak_and_close_session_prunes():
    pool = ResponsesWebSocketPool()
    for i in range(50):
        async with pool.session_lock(f'ephemeral-{i}'):
            pass
    gc.collect()
    assert len(pool._locks) == 0

    held = pool.session_lock('retained')
    assert pool.session_lock('retained') is held
    assert len(pool._locks) == 1
    await pool.close_session('retained')
    assert len(pool._locks) == 0
    del held


# --- M3: Anthropic service_tier strip gated on tier-related BadRequestError ---


async def test_anthropic_native_service_tier_strip_gated_on_tier_error():
    import anthropic
    import httpx2

    req = httpx2.Request('POST', 'https://api.anthropic.com/v1/messages')

    # Unrelated 400 must NOT strip service_tier and waste a duplicate request.
    unrelated_calls: list[dict] = []

    class UnrelatedMessages:
        async def create(self, **params):
            unrelated_calls.append(dict(params))
            raise anthropic.BadRequestError(
                'prompt is too long: 250000 tokens > 200000 maximum',
                response=httpx2.Response(400, request=req),
                body={'error': {'message': 'prompt is too long'}},
            )

    with pytest.raises(anthropic.BadRequestError):
        await anthropic_native._create(
            types.SimpleNamespace(messages=UnrelatedMessages()),
            {'model': 'claude-sonnet-5-6', 'messages': [], 'max_tokens': 100, 'service_tier': 'auto'},
        )
    assert len(unrelated_calls) == 1

    # Tier-related 400 ("priority tier") DOES strip service_tier and retries once cleanly.
    tier_calls: list[dict] = []

    class PriorityTierMessages:
        async def create(self, **params):
            tier_calls.append(dict(params))
            if 'service_tier' in params:
                raise anthropic.BadRequestError(
                    'priority tier is not enabled for this workspace',
                    response=httpx2.Response(400, request=req),
                    body={'error': {'message': 'priority tier is not enabled'}},
                )
            return 'ok-msg'

    res = await anthropic_native._create(
        types.SimpleNamespace(messages=PriorityTierMessages()),
        {'model': 'claude-sonnet-5-6', 'messages': [], 'max_tokens': 100, 'service_tier': 'auto'},
    )
    assert res == 'ok-msg'
    assert len(tier_calls) == 2
    assert 'service_tier' in tier_calls[0] and 'service_tier' not in tier_calls[1]


# --- M4: WS & chatgpt_plan API-key strip-and-retry + unsupported param cache --


async def test_ws_strips_and_caches_rejected_service_tier_and_verbosity_without_teardown():
    sockets: list[_FakeWebSocket] = []
    http_called = False

    async def ws_handler(req: dict, _ws: _FakeWebSocket):
        if 'service_tier' in req:
            return [{
                'type': 'error',
                'status': 400,
                'error': {'code': 'invalid_request_error', 'param': 'service_tier', 'message': 'Unsupported parameter'},
            }]
        if isinstance(req.get('text'), dict) and 'verbosity' in req['text']:
            return [{
                'type': 'error',
                'status': 400,
                'error': {'code': 'invalid_request_error', 'param': 'text.verbosity', 'message': 'Unsupported parameter'},
            }]
        return [
            {'type': 'response.created', 'response': {'id': f'resp_{len(_ws.sent)}'}},
            {'type': 'response.output_text.delta', 'delta': '{"ok":true}'},
            {'type': 'response.completed', 'response': {
                'id': f'resp_{len(_ws.sent)}', 'usage': {'input_tokens': 10, 'output_tokens': 4},
            }},
        ]

    async def fake_connect(url, *, additional_headers, **kwargs):
        ws = _FakeWebSocket(ws_handler)
        sockets.append(ws)
        return ws

    class ForbidHTTP:
        async def create(self, **params):
            nonlocal http_called
            http_called = True
            raise AssertionError('HTTP fallback should not run')

    pool = ResponsesWebSocketPool(connect_fn=fake_connect)
    store = ResponsesSessionStore()
    llm = LLM(
        provider='openai', model='gpt-5.4', api_key='sk-m4', base_url='https://api.openai.com/v1',
        service_tier='fast', text_verbosity='low',
    )
    try:
        res1 = await oai_resp.respond(
            llm, [{'role': 'user', 'content': 'first'}], None, types.SimpleNamespace(responses=ForbidHTTP()),
            session_key='s-m4', response_format={'type': 'json_object'}, store=store, pool=pool,
        )
        assert res1.error is None and res1.llm_response == '{"ok":true}'
        assert http_called is False
        assert len(sockets) == 1 and sockets[0].closed_count == 0
        assert len(sockets[0].sent) == 3
        assert 'service_tier' in sockets[0].sent[0]
        assert 'service_tier' not in sockets[0].sent[1]
        assert sockets[0].sent[1]['text']['verbosity'] == 'low'
        assert 'service_tier' not in sockets[0].sent[2]
        assert sockets[0].sent[2]['text'] == {'format': {'type': 'json_object'}}
        assert ('https://api.openai.com/v1', 'gpt-5.4', 'service_tier') in oai_resp._UNSUPPORTED_PARAMS
        assert ('https://api.openai.com/v1', 'gpt-5.4', 'verbosity') in oai_resp._UNSUPPORTED_PARAMS

        # Subsequent turn omits both cached rejected params on the very first WS frame.
        res2 = await oai_resp.respond(
            llm, [{'role': 'user', 'content': 'second'}], None, types.SimpleNamespace(responses=ForbidHTTP()),
            session_key='s-m4-next', response_format={'type': 'json_object'}, store=store, pool=pool,
        )
        assert res2.error is None
        assert len(sockets) == 2
        assert len(sockets[1].sent) == 1
        assert 'service_tier' not in sockets[1].sent[0]
        assert sockets[1].sent[0]['text'] == {'format': {'type': 'json_object'}}
    finally:
        await pool.close_all()


async def test_chatgpt_plan_open_stream_strips_service_tier_and_verbosity_for_api_key():
    req = httpx.Request('POST', 'https://api.openai.com/v1/responses')
    seen: list[dict] = []

    class FakeResponses:
        async def create(self, **params):
            seen.append(dict(params))
            if 'service_tier' in params:
                raise openai.BadRequestError(
                    'service_tier not allowed',
                    response=httpx.Response(400, request=req),
                    body={'error': {'param': 'service_tier', 'message': 'service_tier not allowed'}},
                )
            if isinstance(params.get('text'), dict) and 'verbosity' in params['text']:
                raise openai.BadRequestError(
                    'verbosity unsupported',
                    response=httpx.Response(400, request=req),
                    body={'error': {'param': 'text.verbosity', 'message': 'verbosity unsupported'}},
                )
            return 'ok-stream'

    client = types.SimpleNamespace(responses=FakeResponses())
    original = {
        'model': 'gpt-6.1-sol',
        'input': [],
        'stream': True,
        'service_tier': 'priority',
        'text': {'format': {'type': 'json_object'}, 'verbosity': 'low'},
    }
    res = await chatgpt_plan._open_stream(original, client)
    assert res == 'ok-stream'
    assert len(seen) == 3
    assert 'service_tier' in seen[0]
    assert 'service_tier' not in seen[1] and seen[1]['text']['verbosity'] == 'low'
    assert 'service_tier' not in seen[2] and seen[2]['text'] == {'format': {'type': 'json_object'}}
    # Caller's dict was not mutated.
    assert original['service_tier'] == 'priority'
    assert original['text']['verbosity'] == 'low'

    # Unrelated 400 fails immediately without retrying.
    unrelated_seen = []

    class UnrelatedResponses:
        async def create(self, **params):
            unrelated_seen.append(dict(params))
            raise openai.BadRequestError(
                'invalid input schema',
                response=httpx.Response(400, request=req),
                body={'error': {'message': 'invalid input schema'}},
            )

    with pytest.raises(chatgpt_plan.ChatGPTPlanError):
        await chatgpt_plan._open_stream(original, types.SimpleNamespace(responses=UnrelatedResponses()))
    assert len(unrelated_seen) == 1


# --- M5: extra_body gating in can_use_responses -------------------------------


def test_can_use_responses_rejects_extra_body_other_than_prompt_cache_key():
    base_kw = dict(provider='openai', model='gpt-5.4', api_key='sk-test', base_url='https://api.openai.com/v1')
    assert can_use_responses(LLM(**base_kw, extra_body={})) is True
    assert can_use_responses(LLM(**base_kw, extra_body={'prompt_cache_key': 'custom-key'})) is True
    assert can_use_responses(LLM(**base_kw, extra_body={'store': False})) is False
    assert can_use_responses(LLM(**base_kw, extra_body={'prompt_cache_key': 'k', 'metadata': {'a': 1}})) is False
    assert can_use_responses(LLM(**base_kw, extra_body={'parallel_tool_calls': False})) is False


# --- M6 backend: CLI harness standard tier disables agent fast_mode -----------


async def test_cli_harness_turn_service_tier_standard_disables_agent_fast_mode(monkeypatch):
    from cognitrix.providers import harness
    from cognitrix.providers.base import turn_fast_mode, turn_service_tier

    seen: list[bool] = []

    async def fake_respond(llm, messages, effort):
        seen.append(harness.fast_mode_for(llm))
        return types.SimpleNamespace(llm_response='ok', error=None)

    monkeypatch.setattr(harness, 'respond', fake_respond)
    cli_llm = LLM(provider='claude-code', model='claude-opus-5-6', fast_mode=True)

    # turn_service_tier='standard' with turn_fast_mode=None turns off agent's fast_mode=True.
    t_tier = turn_service_tier.set('standard')
    t_fast = turn_fast_mode.set(None)
    try:
        await LLMManager.generate_response(cli_llm, [{'role': 'user', 'content': 'hi'}], stream=False)
        assert seen == [False]
        assert cli_llm.fast_mode is True  # original LLM not mutated
    finally:
        turn_fast_mode.reset(t_fast)
        turn_service_tier.reset(t_tier)

    # Explicit turn_fast_mode=True still wins over turn_service_tier='standard'.
    seen.clear()
    t_tier = turn_service_tier.set('standard')
    t_fast = turn_fast_mode.set(True)
    try:
        await LLMManager.generate_response(cli_llm, [{'role': 'user', 'content': 'hi'}], stream=False)
        assert seen == [True]
    finally:
        turn_fast_mode.reset(t_fast)
        turn_service_tier.reset(t_tier)

    # Without a per-turn tier override, default COGNITRIX_MODEL_SPEED='standard' preserves agent's fast_mode=True.
    seen.clear()
    app_settings.override('COGNITRIX_MODEL_SPEED', 'standard')
    try:
        await LLMManager.generate_response(cli_llm, [{'role': 'user', 'content': 'hi'}], stream=False)
        assert seen == [True]
    finally:
        app_settings.override('COGNITRIX_MODEL_SPEED', None)


# --- L3: case-insensitive Authorization strip & reasoning gated on is_reasoning


async def test_ws_strips_case_insensitive_authorization_and_gates_reasoning_on_is_reasoning():
    captured_headers: list[dict[str, str]] = []

    async def fake_connect(url, *, additional_headers, **kwargs):
        captured_headers.append(dict(additional_headers))
        return _FakeWebSocket(lambda req, _ws: asyncio.sleep(0, result=[]))

    pool = ResponsesWebSocketPool(connect_fn=fake_connect)
    try:
        ws = await pool.acquire(
            's-hdr',
            'wss://api.openai.com/v1/responses',
            'sk-real',
            extra_headers={'authorization': 'Bearer wrong', 'AUTHORIZATION': 'Bearer also-wrong', 'X-Trace': '1'},
        )
        assert len(captured_headers) == 1
        assert captured_headers[0] == {'X-Trace': '1', 'Authorization': 'Bearer sk-real'}
        pool.release('s-hdr', ws)
    finally:
        await pool.close_all()

    # Non-reasoning models (gpt-4o, gpt-4.1) do NOT get params['reasoning'] even if effort is passed.
    for non_reasoning_model in ('gpt-4o', 'gpt-4.1'):
        llm_nr = LLM(
            provider='openai', model=non_reasoning_model, api_key='sk-nr',
            base_url='https://api.openai.com/v1', temperature=0.3,
        )
        params = oai_resp.build_request_params(llm_nr, [{'type': 'message', 'role': 'user', 'content': []}], effort='high')
        assert 'reasoning' not in params
        assert params['temperature'] == 0.3

    # Reasoning model gets params['reasoning'] and omits temperature.
    llm_r = LLM(provider='openai', model='gpt-5.4', api_key='sk-r', base_url='https://api.openai.com/v1', temperature=0.3)
    r_params = oai_resp.build_request_params(llm_r, [{'type': 'message', 'role': 'user', 'content': []}], effort='high')
    assert r_params['reasoning'] == {'summary': 'auto', 'effort': 'high'}
    assert 'temperature' not in r_params

