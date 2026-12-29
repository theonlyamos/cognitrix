"""Tests for Phase 1 opt-in card_delta streaming, ChatRun coalescing, and server card state API."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from cognitrix.cards import stream as card_stream
from cognitrix.cards.stream import (
    MAX_PARTIAL_JSON_BYTES,
    STREAMABLE_UI_TOOLS,
    CardDeltaStream,
    close_partial_json,
    tool_arg_delta_sink,
)
from cognitrix.sessions import runs as chat_runs


# ---------------------------------------------------------------------------
# 1. close_partial_json
# ---------------------------------------------------------------------------


def test_close_partial_json_complete_and_open_strings():
    assert close_partial_json('{"title": "Sales", "n": 42}') == {'title': 'Sales', 'n': 42}
    assert close_partial_json('{"title": "Weekly sal') == {'title': 'Weekly sal'}
    # Escaped quote inside open string
    assert close_partial_json(r'{"title": "Say \"hel') == {'title': 'Say "hel'}
    # Trailing dangling backslash inside open string
    assert close_partial_json('{"title": "hello\\') == {'title': 'hello'}
    # Truncated \uXXXX escape at EOF
    assert close_partial_json('{"title": "hello\\u00') == {'title': 'hello'}
    # Valid \uXXXX escape preserved
    assert close_partial_json('{"title": "hi \\u0041') == {'title': 'hi A'}


def test_close_partial_json_drops_trailing_unpaired_utf16_high_surrogates():
    # BE-8: streaming truncation mid-surrogate pair must never emit lone surrogates
    for raw in (
        '{"title": "Rocket \\uD83D',
        '{"title": "Rocket \\uD83D\\',
        '{"title": "Rocket \\uD83D\\uDE',
        '{"title": "Rocket \\uD800',
        '{"title": "Rocket \\uDBFF',
        '{"title": "Rocket \\uD83D\\uD83E',
    ):
        parsed = close_partial_json(raw)
        assert parsed == {'title': 'Rocket '}
        # Must encode cleanly as UTF-8 without UnicodeEncodeError
        json.dumps(parsed, ensure_ascii=False).encode('utf-8')

    # Complete UTF-16 surrogate pair decodes cleanly to the emoji
    complete = close_partial_json('{"title": "Rocket \\uD83D\\uDE80')
    assert complete == {'title': 'Rocket \U0001f680'}
    json.dumps(complete, ensure_ascii=False).encode('utf-8')

    # Complete pair followed by truncated next high surrogate keeps the complete pair
    mixed = close_partial_json('{"title": "\\uD83D\\uDE80 and \\uD83D\\uDE')
    assert mixed == {'title': '\U0001f680 and '}
    json.dumps(mixed, ensure_ascii=False).encode('utf-8')

    # Literal escaped backslash before "uD83D" is NOT a surrogate escape
    escaped_bs = close_partial_json('{"title": "\\\\uD83D')
    assert escaped_bs == {'title': '\\uD83D'}


def test_close_partial_json_trims_trailing_syntax_and_incomplete_tokens():
    # Trailing comma
    assert close_partial_json('{"title": "Hi",') == {'title': 'Hi'}
    # Trailing colon without value
    assert close_partial_json('{"title": "Hi", "subtitle":') == {'title': 'Hi'}
    # Valueless key in object
    assert close_partial_json('{"title": "Hi", "sub') == {'title': 'Hi'}
    # Nested valueless key in array of objects
    assert close_partial_json('{"fields": [{"label": "Rev", "val') == {'fields': [{'label': 'Rev'}]}
    # Truncated literals & numbers in objects
    assert close_partial_json('{"a": 1, "b": tru') == {'a': 1}
    assert close_partial_json('{"a": 1, "b": fals') == {'a': 1}
    assert close_partial_json('{"a": 1, "b": nul') == {'a': 1}
    assert close_partial_json('{"a": 1, "b": -') == {'a': 1}
    assert close_partial_json('{"a": 1, "b": 12.') == {'a': 1}
    assert close_partial_json('{"a": 1, "b": 1e+') == {'a': 1}
    # Truncated literal/comma inside array
    assert close_partial_json('{"items": [1, 2, tru') == {'items': [1, 2]}
    assert close_partial_json('{"items": [1, 2,') == {'items': [1, 2]}
    # Open nested containers
    assert close_partial_json('{"title": "Hi", "chart": {"labels": ["Mon", "Tue') == {
        'title': 'Hi',
        'chart': {'labels': ['Mon', 'Tue']},
    }


def test_close_partial_json_bounds_and_invalid_inputs():
    assert close_partial_json('') is None
    assert close_partial_json('   ') is None
    assert close_partial_json('[1, 2, 3]') is None
    assert close_partial_json('not json') is None
    # Exceeds 128 KB cap
    oversized = '{"title": "' + ('a' * (MAX_PARTIAL_JSON_BYTES + 10)) + '"}'
    assert close_partial_json(oversized) is None
    # Exceeds depth cap
    deep = '{"a":' * 70 + '1'
    assert close_partial_json(deep) is None


# ---------------------------------------------------------------------------
# 2. CardDeltaStream throttling, dedup, lenient normalization
# ---------------------------------------------------------------------------


def test_card_delta_stream_throttling_dedup_and_stable_id():
    now = [0.0]
    emitted: list[dict[str, Any]] = []
    stream = CardDeltaStream(
        emit=emitted.append,
        min_interval_s=0.12,
        min_bytes=512,
        clock=lambda: now[0],
        session_id='sess-1',
    )

    assert 'show_card' in STREAMABLE_UI_TOOLS

    # Non-streamable tools are ignored
    assert stream.feed('tc-other', 'search', '{"query": "hi"}') is None
    assert emitted == []

    # First valid partial snapshot emits immediately
    ev1 = stream.feed('tc-1', 'Show_Card', '{"card": {"title": "Sales", "text": "Part 1')
    assert ev1 is not None
    assert len(emitted) == 1
    assert ev1['type'] == 'card_delta'
    assert ev1['tool_call_id'] == 'tc-1'
    assert ev1['complete'] is False
    assert ev1['session_id'] == 'sess-1'
    assert ev1['card']['title'] == 'Sales'
    first_card_id = ev1['card']['id']
    assert first_card_id

    # Small delta within 120ms and <512B is throttled
    now[0] = 0.05
    assert stream.feed('tc-1', 'Show_Card', ' more') is None
    assert len(emitted) == 1

    # Advancing past 120ms emits the updated snapshot with the same stable card id
    now[0] = 0.15
    ev2 = stream.feed('tc-1', 'Show_Card', ' text"}}')
    assert ev2 is not None
    assert len(emitted) == 2
    assert ev2['card']['id'] == first_card_id
    assert ev2['card']['blocks'][0]['text'] == 'Part 1 more text'

    # Whitespace-only delta after interval produces identical snapshot -> deduplicated
    now[0] = 1.0
    assert stream.feed('tc-1', 'Show_Card', '   ') is None
    assert len(emitted) == 2

    # Byte threshold (>= 512B) bypasses the time throttle
    emitted2: list[dict[str, Any]] = []
    now[0] = 0.0
    stream2 = CardDeltaStream(emit=emitted2.append, min_interval_s=10.0, min_bytes=64, clock=lambda: now[0])
    assert stream2.feed('tc-2', 'show_card', '{"card": {"title": "Big", "text": "start') is not None
    now[0] = 0.001
    assert stream2.feed('tc-2', 'show_card', 'x' * 10) is None  # < 64B and < 10s
    assert stream2.feed('tc-2', 'show_card', 'y' * 70) is not None  # >= 64B triggers emit
    assert len(emitted2) == 2


def test_card_delta_stream_partial_blocks_and_strict_false_support(monkeypatch):
    # Fallback partial normalization handles incomplete table row & chart series
    emitted: list[dict[str, Any]] = []
    stream = CardDeltaStream(emit=emitted.append, min_interval_s=0.0, min_bytes=1)
    partial_args = json.dumps({
        'card': {
            'title': 'Metrics',
            'table': {'columns': ['A', 'B'], 'rows': [['1', '2'], ['3']]},
            'chart': {'kind': 'bar', 'labels': ['Mon', 'Tue', 'Wed'], 'series': [{'name': 'S', 'values': [10, 20]}]},
        }
    })
    ev = stream.feed('tc-partial', 'show_card', partial_args)
    assert ev is not None
    blocks = ev['card']['blocks']
    assert blocks[0]['type'] == 'table'
    assert blocks[0]['rows'] == [['1', '2']]
    assert blocks[1]['type'] == 'chart'
    assert blocks[1]['labels'] == ['Mon', 'Tue']
    assert blocks[1]['series'][0]['values'] == [10.0, 20.0]

    # When spec.normalize supports strict=False, lenient_normalize invokes it with strict=False
    seen_strict: list[bool] = []

    def fake_normalize(spec: Any, *, strict: bool = True) -> dict[str, Any]:
        seen_strict.append(strict)
        return {'id': 'card_fake', 'title': spec.get('title', ''), 'subtitle': '', 'blocks': []}

    monkeypatch.setattr(card_stream.card_spec, 'normalize', fake_normalize)
    emitted_strict: list[dict[str, Any]] = []
    s3 = CardDeltaStream(emit=emitted_strict.append, min_interval_s=0.0, min_bytes=1)
    ev3 = s3.feed('tc-strict', 'show_card', '{"card": {"title": "StrictFalse"}}')
    assert ev3 is not None
    assert seen_strict == [False]
    assert ev3['card']['title'] == 'StrictFalse'


def test_card_delta_stream_json_string_card_argument():
    emitted: list[dict[str, Any]] = []
    stream = CardDeltaStream(emit=emitted.append, min_interval_s=0.0, min_bytes=1)
    # Model passes card as an escaped JSON string
    raw = r'{"card": "{\"title\": \"Escaped\", \"text\": \"Hel'
    ev = stream.feed('tc-str', 'show_card', raw)
    assert ev is not None
    assert ev['card']['title'] == 'Escaped'
    assert ev['card']['blocks'][0]['text'] == 'Hel'


@pytest.mark.asyncio
async def test_card_delta_stream_serializes_async_emits_and_coalesces_to_latest():
    # BE-2: slower older delta must never overtake newer delta; intermediate
    # deltas queued while an emit is in-flight coalesce to the latest snapshot.
    started_titles: list[str] = []
    finished_titles: list[str] = []
    first_emit_started = asyncio.Event()
    release_first_emit = asyncio.Event()

    async def slow_emit(ev: dict[str, Any]) -> None:
        title = ev['card']['title']
        started_titles.append(title)
        if title == 'V1':
            first_emit_started.set()
            await release_first_emit.wait()
        finished_titles.append(title)

    stream = CardDeltaStream(emit=slow_emit, min_interval_s=0.0, min_bytes=1)
    assert stream.feed('tc-ord', 'show_card', '{"card":{"title":"V1"}}') is not None
    await asyncio.wait_for(first_emit_started.wait(), timeout=2.0)

    # While V1 is blocked, push V2, V3, V4 on the same tool_call_id.
    stream.clear_buffers()
    assert stream.feed('tc-ord', 'show_card', '{"card":{"title":"V2"}}') is not None
    stream.clear_buffers()
    assert stream.feed('tc-ord', 'show_card', '{"card":{"title":"V3"}}') is not None
    stream.clear_buffers()
    assert stream.feed('tc-ord', 'show_card', '{"card":{"title":"V4"}}') is not None

    release_first_emit.set()
    await asyncio.wait_for(stream.drain(), timeout=2.0)

    # V1 finished strictly before V4 started; V2/V3 were coalesced away.
    assert started_titles == ['V1', 'V4']
    assert finished_titles == ['V1', 'V4']


@pytest.mark.asyncio
async def test_card_delta_stream_cancel_stops_in_flight_worker_and_drops_pending():
    emit_started = asyncio.Event()
    cancelled_seen = False

    async def blocking_emit(_ev: dict[str, Any]) -> None:
        nonlocal cancelled_seen
        emit_started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled_seen = True
            raise

    stream = CardDeltaStream(emit=blocking_emit, min_interval_s=0.0, min_bytes=1)
    assert stream.feed('tc-c', 'show_card', '{"card":{"title":"Pending"}}') is not None
    await asyncio.wait_for(emit_started.wait(), timeout=2.0)

    await asyncio.wait_for(stream.cancel(), timeout=2.0)
    assert cancelled_seen is True
    assert stream._pending_events == {}
    assert stream._buffers == {}
    # Post-cancel feeds are silently ignored
    stream.feed('tc-c', 'show_card', '{"card":{"title":"AfterCancel"}}')
    assert stream._worker_task is None


# ---------------------------------------------------------------------------
# 3. Provider adapter opt-in streaming hooks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_openai_compatible_provider_opt_in_delta_sink():
    from cognitrix.providers.base import LLMManager

    chunks = [
        SimpleNamespace(
            usage=None,
            service_tier=None,
            choices=[SimpleNamespace(
                finish_reason=None,
                delta=SimpleNamespace(
                    content=None,
                    tool_calls=[SimpleNamespace(
                        index=0,
                        id='call_card_1',
                        function=SimpleNamespace(name='Show_Card', arguments='{"card":{"title":"Live'),
                    )],
                ),
            )],
        ),
        SimpleNamespace(
            usage=None,
            service_tier=None,
            choices=[SimpleNamespace(
                finish_reason=None,
                delta=SimpleNamespace(
                    content=None,
                    tool_calls=[
                        SimpleNamespace(
                            index=0,
                            id=None,
                            function=SimpleNamespace(name=None, arguments=' Card"}}'),
                        ),
                        SimpleNamespace(
                            index=1,
                            id='call_search_1',
                            function=SimpleNamespace(name='search', arguments='{"q":"ignore"}'),
                        ),
                    ],
                ),
            )],
        ),
        SimpleNamespace(
            usage=None,
            service_tier=None,
            choices=[SimpleNamespace(finish_reason='tool_calls', delta=SimpleNamespace(content=None, tool_calls=[]))],
        ),
    ]

    async def _fake_stream():
        for c in chunks:
            yield c

    class _FakeClient:
        class chat:
            class completions:
                @staticmethod
                async def create(**_kwargs):
                    return _fake_stream()

    recorded: list[tuple[str, str, str]] = []
    token = tool_arg_delta_sink.set(lambda tid, name, delta: recorded.append((tid, name, delta)))
    try:
        final = None
        async for resp in LLMManager._handle_streaming_response(_FakeClient(), {'model': 'gpt-test', 'stream': True}):
            final = resp
    finally:
        tool_arg_delta_sink.reset(token)

    assert recorded == [
        ('call_card_1', 'Show_Card', '{"card":{"title":"Live'),
        ('call_card_1', 'Show_Card', ' Card"}}'),
    ]
    assert final is not None and len(final.tool_calls) == 2

    # Sink errors never break streaming
    def _boom(_tid: str, _name: str, _delta: str) -> None:
        raise RuntimeError('sink boom')

    token = tool_arg_delta_sink.set(_boom)
    try:
        final2 = None
        async for resp in LLMManager._handle_streaming_response(_FakeClient(), {'model': 'gpt-test', 'stream': True}):
            final2 = resp
    finally:
        tool_arg_delta_sink.reset(token)
    assert final2 is not None and not final2.error and len(final2.tool_calls) == 2


@pytest.mark.asyncio
async def test_openai_compatible_provider_materializes_fallback_tool_call_id_when_missing():
    # BE-10: when dtc.id is omitted, streamed card_delta and finalized tool call
    # must share the exact same materialized fallback tool_call_id.
    from cognitrix.providers.base import LLMManager

    chunks = [
        SimpleNamespace(
            usage=None,
            service_tier=None,
            choices=[SimpleNamespace(
                finish_reason=None,
                delta=SimpleNamespace(
                    content=None,
                    tool_calls=[SimpleNamespace(
                        index=0,
                        id=None,
                        function=SimpleNamespace(name='show_card', arguments='{"card":{"title":"NoId'),
                    )],
                ),
            )],
        ),
        SimpleNamespace(
            usage=None,
            service_tier=None,
            choices=[SimpleNamespace(
                finish_reason='tool_calls',
                delta=SimpleNamespace(
                    content=None,
                    tool_calls=[SimpleNamespace(
                        index=0,
                        id=None,
                        function=SimpleNamespace(name=None, arguments=' Card"}}'),
                    )],
                ),
            )],
        ),
    ]

    async def _fake_stream():
        for c in chunks:
            yield c

    class _FakeClient:
        class chat:
            class completions:
                @staticmethod
                async def create(**_kwargs):
                    return _fake_stream()

    recorded: list[tuple[str, str, str]] = []
    token = tool_arg_delta_sink.set(lambda tid, name, delta: recorded.append((tid, name, delta)))
    try:
        final = None
        async for resp in LLMManager._handle_streaming_response(_FakeClient(), {'model': 'gemini-compat', 'stream': True}):
            final = resp
    finally:
        tool_arg_delta_sink.reset(token)

    assert recorded == [
        ('call_0', 'show_card', '{"card":{"title":"NoId'),
        ('call_0', 'show_card', ' Card"}}'),
    ]
    assert final is not None and len(final.tool_calls) == 1
    assert final.tool_calls[0]['tool_call_id'] == 'call_0'


@pytest.mark.asyncio
async def test_anthropic_native_provider_opt_in_delta_sink():
    from cognitrix.providers import anthropic_native

    events = [
        SimpleNamespace(type='content_block_start', index=0, content_block=SimpleNamespace(type='tool_use', id='toolu_1', name='show_card')),
        SimpleNamespace(type='content_block_delta', index=0, delta=SimpleNamespace(type='input_json_delta', partial_json='{"card": {"title": "Anthro')),
        SimpleNamespace(type='content_block_delta', index=0, delta=SimpleNamespace(type='input_json_delta', partial_json='pic"}}')),
        SimpleNamespace(type='content_block_start', index=1, content_block=SimpleNamespace(type='tool_use', id='toolu_2', name='read_file')),
        SimpleNamespace(type='content_block_delta', index=1, delta=SimpleNamespace(type='input_json_delta', partial_json='{"path":"x"}')),
        SimpleNamespace(type='message_delta', delta=SimpleNamespace(stop_reason='tool_use'), usage=SimpleNamespace(output_tokens=10)),
    ]

    async def _fake_events():
        for e in events:
            yield e

    class _FakeClient:
        class messages:
            @staticmethod
            async def create(**_kwargs):
                return _fake_events()

    recorded: list[tuple[str, str, str]] = []
    token = tool_arg_delta_sink.set(lambda tid, name, delta: recorded.append((tid, name, delta)))
    try:
        final = None
        async for resp in anthropic_native.stream(_FakeClient(), {'model': 'claude-sonnet-4-6'}):
            final = resp
    finally:
        tool_arg_delta_sink.reset(token)

    assert recorded == [
        ('toolu_1', 'show_card', '{"card": {"title": "Anthro'),
        ('toolu_1', 'show_card', 'pic"}}'),
    ]
    assert final is not None and len(final.tool_calls) == 2


def test_openai_responses_accumulator_opt_in_delta_sink():
    from cognitrix.providers.base import StreamTimer
    from cognitrix.providers.openai_responses import _EventAccumulator

    acc = _EventAccumulator(StreamTimer(provider='openai', model='gpt-5'))
    recorded: list[tuple[str, str, str]] = []
    token = tool_arg_delta_sink.set(lambda tid, name, delta: recorded.append((tid, name, delta)))
    try:
        acc.handle({
            'type': 'response.output_item.added',
            'output_index': 0,
            'item': {'type': 'function_call', 'id': 'fc_1', 'call_id': 'call_resp_1', 'name': 'show_card'},
        })
        acc.handle({
            'type': 'response.function_call_arguments.delta',
            'item_id': 'fc_1',
            'output_index': 0,
            'delta': '{"card":{"title":"Resp',
        })
        acc.handle({
            'type': 'response.function_call_arguments.delta',
            'item_id': 'fc_1',
            'output_index': 0,
            'delta': 'onses"}}',
        })
        acc.handle({
            'type': 'response.output_item.added',
            'output_index': 1,
            'item': {'type': 'function_call', 'id': 'fc_2', 'call_id': 'call_other', 'name': 'bash'},
        })
        acc.handle({
            'type': 'response.function_call_arguments.delta',
            'item_id': 'fc_2',
            'output_index': 1,
            'delta': '{"cmd":"ls"}',
        })
        acc.handle({
            'type': 'response.output_item.done',
            'item': {
                'type': 'function_call',
                'id': 'fc_1',
                'call_id': 'call_resp_1',
                'name': 'show_card',
                'arguments': '{"card":{"title":"Responses"}}',
            },
        })
        acc.handle({'type': 'response.completed', 'response': {'id': 'resp_1'}})
    finally:
        tool_arg_delta_sink.reset(token)

    assert recorded == [
        ('call_resp_1', 'show_card', '{"card":{"title":"Resp'),
        ('call_resp_1', 'show_card', 'onses"}}'),
    ]
    final = acc.finalize()
    assert final.tool_calls[0]['tool_call_id'] == 'call_resp_1'


@pytest.mark.asyncio
async def test_chatgpt_plan_provider_opt_in_delta_sink(monkeypatch):
    from cognitrix.providers import chatgpt_plan

    events = [
        {
            'type': 'response.output_item.added',
            'output_index': 0,
            'item': {'type': 'function_call', 'id': 'fc_plan_1', 'call_id': 'call_plan_1', 'name': 'Show_Card'},
        },
        {
            'type': 'response.function_call_arguments.delta',
            'item_id': 'fc_plan_1',
            'output_index': 0,
            'delta': '{"card":{"title":"Plan',
        },
        {
            'type': 'response.function_call_arguments.delta',
            'item_id': 'fc_plan_1',
            'output_index': 0,
            'delta': ' Card"}}',
        },
        {
            'type': 'response.output_item.added',
            'output_index': 1,
            'item': {'type': 'function_call', 'id': 'fc_plan_2', 'call_id': 'call_plan_2', 'name': 'grep'},
        },
        {
            'type': 'response.function_call_arguments.delta',
            'item_id': 'fc_plan_2',
            'output_index': 1,
            'delta': '{"pattern":"x"}',
        },
        {
            'type': 'response.output_item.done',
            'item': {
                'type': 'function_call',
                'id': 'fc_plan_1',
                'call_id': 'call_plan_1',
                'name': 'Show_Card',
                'arguments': '{"card":{"title":"Plan Card"}}',
            },
        },
        {'type': 'response.completed', 'response': {'id': 'resp_plan'}},
    ]

    async def _fake_events():
        for e in events:
            yield e

    class _FakeClient:
        class responses:
            @staticmethod
            async def create(**_kwargs):
                return _fake_events()

    recorded: list[tuple[str, str, str]] = []
    token = tool_arg_delta_sink.set(lambda tid, name, delta: recorded.append((tid, name, delta)))
    try:
        final = None
        async for resp in chatgpt_plan.stream(SimpleNamespace(model='gpt-5'), {'model': 'gpt-5'}, client=_FakeClient()):
            final = resp
    finally:
        tool_arg_delta_sink.reset(token)

    assert recorded == [
        ('call_plan_1', 'Show_Card', '{"card":{"title":"Plan'),
        ('call_plan_1', 'Show_Card', ' Card"}}'),
    ]
    assert final is not None and len(final.tool_calls) == 1


# ---------------------------------------------------------------------------
# 4. ChatRun.record() O(1) card_delta coalescing & cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_run_coalesces_card_delta_in_place_and_cleans_up_on_tool_complete():
    chat_runs._RUNS.clear()
    try:
        run = chat_runs.start_run('u1', 'a1', 's1')
        run.record({'type': 'generate', 'content': 'Checking...', 'session_id': 's1'})

        # Record 50 deltas for tc1 and 10 deltas for tc2
        for i in range(50):
            run.record({
                'type': 'card_delta',
                'tool_call_id': 'tc1',
                'card': {'id': 'card_stream_tc1', 'title': f'Step {i}', 'blocks': []},
                'complete': False,
                'session_id': 's1',
            })
        for j in range(10):
            run.record({
                'type': 'card_delta',
                'tool_call_id': 'tc2',
                'card': {'id': 'card_stream_tc2', 'title': f'Other {j}', 'blocks': []},
                'complete': False,
                'session_id': 's1',
            })

        # O(1) memory per tool_call_id: 1 generate + 1 tc1 delta + 1 tc2 delta
        assert len(run.events) == 3
        deltas = [e for e in run.events if e['type'] == 'card_delta']
        assert len(deltas) == 2
        assert deltas[0]['card']['title'] == 'Step 49'
        assert deltas[1]['card']['title'] == 'Other 9'

        # Completing tc1 removes ONLY tc1's card_delta and appends tool completed
        run.record({
            'type': 'tool',
            'status': 'completed',
            'tool_name': 'Show Card',
            'tool_call_id': 'tc1',
            'outcome': {'status': 'success', 'card': {'id': 'card_final_1', 'title': 'Final 1', 'blocks': []}},
            'session_id': 's1',
        })
        assert [e['type'] for e in run.events] == ['generate', 'card_delta', 'tool']
        assert run.events[1]['tool_call_id'] == 'tc2'

        # Updating tc2 after tc1 removal re-appends at the tail so _event_seqs stays strictly monotonic
        run.record({
            'type': 'card_delta',
            'tool_call_id': 'tc2',
            'card': {'id': 'card_stream_tc2', 'title': 'Other 10', 'blocks': []},
            'complete': False,
            'session_id': 's1',
        })
        assert len(run.events) == 3
        assert [e['type'] for e in run.events] == ['generate', 'tool', 'card_delta']
        assert run.events[-1]['card']['title'] == 'Other 10'
        assert run._event_seqs == sorted(run._event_seqs)
        assert len(set(run._event_seqs)) == len(run._event_seqs)

        # Erroring tc2 also cleans up its superseded card_delta
        run.record({
            'type': 'tool',
            'status': 'error',
            'tool_name': 'Show Card',
            'tool_call_id': 'tc2',
            'session_id': 's1',
        })
        run.finish({'type': 'turn_complete', 'content': '', 'session_id': 's1'})

        assert [e['type'] for e in run.events] == ['generate', 'tool', 'tool', 'turn_complete']

        # Reattaching follower never sees superseded card_deltas
        replayed = []
        async for ev in run.follow(idle_timeout=0.05):
            if ev is not chat_runs.IDLE:
                replayed.append(ev)
        assert [e['type'] for e in replayed] == ['generate', 'tool', 'tool', 'turn_complete']
    finally:
        chat_runs._RUNS.clear()


@pytest.mark.asyncio
async def test_chat_run_live_follower_sees_card_delta_updates_and_terminal_tool():
    chat_runs._RUNS.clear()
    try:
        run = chat_runs.start_run('u1', 'a1', 's2')
        seen: list[tuple[str, Any]] = []

        async def _follow():
            async for ev in run.follow(idle_timeout=0.05):
                if ev is chat_runs.IDLE:
                    continue
                seen.append((ev['type'], ev.get('card', {}).get('title') or ev.get('status')))

        task = asyncio.create_task(_follow())
        await asyncio.sleep(0.01)
        run.record({
            'type': 'card_delta',
            'tool_call_id': 'tc-live',
            'card': {'id': 'card_stream_tc-live', 'title': 'V1', 'blocks': []},
            'complete': False,
        })
        await asyncio.sleep(0.01)
        run.record({
            'type': 'card_delta',
            'tool_call_id': 'tc-live',
            'card': {'id': 'card_stream_tc-live', 'title': 'V2', 'blocks': []},
            'complete': False,
        })
        await asyncio.sleep(0.01)
        run.record({
            'type': 'tool',
            'status': 'completed',
            'tool_name': 'Show Card',
            'tool_call_id': 'tc-live',
        })
        await asyncio.sleep(0.01)
        run.finish({'type': 'turn_complete', 'content': ''})
        await asyncio.wait_for(task, timeout=2.0)

        assert ('card_delta', 'V1') in seen
        assert ('card_delta', 'V2') in seen
        assert ('tool', 'completed') in seen
        assert seen[-1][0] == 'turn_complete'
    finally:
        chat_runs._RUNS.clear()


@pytest.mark.asyncio
async def test_chat_run_interleaved_generate_card_delta_status_preserves_monotonic_seqs_and_replay():
    # BE-1: updating card_delta after interleaved generate/status events must keep
    # _event_seqs strictly monotonic and never cause live or reconnecting followers
    # to skip events.
    chat_runs._RUNS.clear()
    try:
        run = chat_runs.start_run('u1', 'a1', 's-interleave')
        live_seen: list[tuple[str, Any]] = []

        async def _follow(out: list[tuple[str, Any]]) -> None:
            async for ev in run.follow(idle_timeout=0.05):
                if ev is chat_runs.IDLE:
                    continue
                detail = (
                    ev.get('content')
                    or ev.get('message')
                    or (ev.get('card') or {}).get('title')
                    or ev.get('status')
                )
                out.append((ev['type'], detail))

        live_task = asyncio.create_task(_follow(live_seen))
        await asyncio.sleep(0.01)

        run.record({'type': 'generate', 'content': 'Intro ', 'session_id': 's-interleave'})
        run.record({
            'type': 'card_delta',
            'tool_call_id': 'tc1',
            'card': {'id': 'card_stream_tc1', 'title': 'Delta 1', 'blocks': []},
            'complete': False,
            'session_id': 's-interleave',
        })
        run.record({'type': 'status', 'message': 'working-1', 'session_id': 's-interleave'})
        run.record({'type': 'generate', 'content': 'Mid ', 'session_id': 's-interleave'})
        # Updating tc1 must re-append at tail, NOT bump seq in place before status/Mid!
        run.record({
            'type': 'card_delta',
            'tool_call_id': 'tc1',
            'card': {'id': 'card_stream_tc1', 'title': 'Delta 2', 'blocks': []},
            'complete': False,
            'session_id': 's-interleave',
        })
        assert run._event_seqs == sorted(run._event_seqs)
        assert len(set(run._event_seqs)) == len(run._event_seqs)

        # Mid-turn reconnect follower joins right after Delta 2 was re-appended.
        reconnect_seen: list[tuple[str, Any]] = []
        reconnect_task = asyncio.create_task(_follow(reconnect_seen))
        await asyncio.sleep(0.02)

        run.record({'type': 'status', 'message': 'working-2', 'session_id': 's-interleave'})
        run.record({'type': 'generate', 'content': 'Tail', 'session_id': 's-interleave'})
        run.record({
            'type': 'card_delta',
            'tool_call_id': 'tc1',
            'card': {'id': 'card_stream_tc1', 'title': 'Delta 3', 'blocks': []},
            'complete': False,
            'session_id': 's-interleave',
        })
        assert run._event_seqs == sorted(run._event_seqs)
        await asyncio.sleep(0.01)

        run.record({
            'type': 'tool',
            'status': 'completed',
            'tool_name': 'Show Card',
            'tool_call_id': 'tc1',
            'session_id': 's-interleave',
        })
        run.finish({'type': 'turn_complete', 'content': '', 'session_id': 's-interleave'})

        await asyncio.wait_for(live_task, timeout=2.0)
        await asyncio.wait_for(reconnect_task, timeout=2.0)

        # Neither live nor reconnecting follower skipped status or generate events.
        for label, seq in (('live', live_seen), ('reconnect', reconnect_seen)):
            assert ('generate', 'Intro ') in seq, f'{label} missed Intro: {seq}'
            assert ('status', 'working-1') in seq, f'{label} missed working-1: {seq}'
            assert ('generate', 'Mid ') in seq, f'{label} missed Mid: {seq}'
            assert ('status', 'working-2') in seq, f'{label} missed working-2: {seq}'
            assert ('generate', 'Tail') in seq, f'{label} missed Tail: {seq}'
            assert ('tool', 'completed') in seq, f'{label} missed tool completed: {seq}'
            assert seq[-1][0] == 'turn_complete', f'{label} did not end with turn_complete: {seq}'

        # Full post-finish replay gets every non-superseded event cleanly.
        post_seen: list[tuple[str, Any]] = []
        await _follow(post_seen)
        assert [t for t, _ in post_seen] == [
            'generate', 'status', 'generate', 'status', 'generate', 'tool', 'turn_complete'
        ]
    finally:
        chat_runs._RUNS.clear()


# ---------------------------------------------------------------------------
# 5. Session._run_turn binds and resets tool_arg_delta_sink
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_run_turn_binds_and_resets_tool_arg_delta_sink(tmp_path, monkeypatch):
    from odbms import DBMS

    import cognitrix.agents  # noqa: F401
    import cognitrix.tools  # noqa: F401
    from cognitrix.file_changes import turns as file_snapshots
    from cognitrix.models import Agent
    from cognitrix.providers import harness as _harness
    from cognitrix.providers.base import LLM
    from cognitrix.sessions.base import Session
    from cognitrix.tools import code_mode as _code_mode
    from cognitrix.utils.llm_response import LLMResponse

    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'turn-stream.db'))
    await Session.create_table_async()

    session = Session(agent_id='agent-1', user_id='user-1')
    await session.save()

    observed_sinks: list[Any] = []
    emitted: list[dict[str, Any]] = []
    should_raise = [False]

    async def fake_output(payload: dict[str, Any]) -> None:
        emitted.append(payload)

    async def noop_async(*_a, **_k):
        return None

    async def fake_build_prompt(_self, _agent, _session):
        return [
            {'role': 'system', 'type': 'text', 'content': 'BASE_SYSTEM'},
            {'role': 'user', 'type': 'text', 'content': 'hi'},
        ]

    async def fake_generate(_llm, _prompt, stream=False, tools=None, **_kw):
        sink = tool_arg_delta_sink.get()
        observed_sinks.append(sink)
        if sink is not None:
            sink('tc_turn_1', 'show_card', '{"card": {"title": "In Turn"}}')
        if should_raise[0]:
            raise RuntimeError('forced llm error')
        if stream:
            async def _gen():
                r = LLMResponse(llm_response='Done')
                r.current_chunk = 'Done'
                r.finish_reason = 'stop'
                yield r

            return _gen()
        r = LLMResponse(llm_response='Done')
        r.finish_reason = 'stop'
        return r

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))
    monkeypatch.setattr('cognitrix.memory.hybrid_context.HybridContextManager.build_prompt', fake_build_prompt)
    monkeypatch.setattr(Session, 'set_ran_on', noop_async)
    monkeypatch.setattr(Session, '_checkpoint', noop_async)
    monkeypatch.setattr(Session, '_save_default_folders', noop_async)
    monkeypatch.setattr(Session, 'save', noop_async)
    monkeypatch.setattr(Session, '_turn_sandbox', lambda _self, _a, _i, ctx=None: False)
    monkeypatch.setattr(file_snapshots, 'start', noop_async)
    monkeypatch.setattr(_harness, '_wait_exited', noop_async)
    monkeypatch.setattr(_code_mode, 'turn_tools', lambda _a: [])
    monkeypatch.setattr('cognitrix.computer.sandbox.client.sandbox_mode', lambda: '')

    agent = Agent(
        id='agent-1',
        name='Assistant',
        llm=LLM(
            provider='openai',
            base_url='http://localhost:9/v1',
            api_key='sk-test',
            model='gpt-test',
            supports_tool_use=True,
        ),
        system_prompt='You are {name}.',
        tools=[],
        owner_id='user-1',
        permission_level='allow',
    )

    assert tool_arg_delta_sink.get() is None
    await session._run_turn(
        'hi',
        agent,
        interface='web',
        stream=True,
        output=fake_output,
        wsquery={'type': 'generate', 'action': 'chat_message'},
        save_history=False,
    )
    assert tool_arg_delta_sink.get() is None
    assert len(observed_sinks) == 1
    assert isinstance(observed_sinks[0], CardDeltaStream)
    card_events = [e for e in emitted if isinstance(e, dict) and e.get('type') == 'card_delta']
    assert len(card_events) == 1
    assert card_events[0]['tool_call_id'] == 'tc_turn_1'
    assert card_events[0]['session_id'] == str(session.id)
    assert card_events[0]['card']['title'] == 'In Turn'
    assert card_events[0]['complete'] is False

    # CLI interface does NOT bind tool_arg_delta_sink
    observed_sinks.clear()
    await session._run_turn(
        'hi',
        agent,
        interface='cli',
        stream=False,
        output=lambda *_a, **_k: None,
        save_history=False,
    )
    assert observed_sinks == [None]
    assert tool_arg_delta_sink.get() is None

    # ContextVar is still reset when an error occurs inside the turn
    should_raise[0] = True
    await session._run_turn(
        'hi',
        agent,
        interface='ws',
        stream=True,
        output=fake_output,
        wsquery={'type': 'generate', 'action': 'chat_message'},
        save_history=False,
    )
    assert tool_arg_delta_sink.get() is None


@pytest.mark.asyncio
async def test_session_run_turn_drains_card_deltas_before_tool_started_and_clears_buffers(tmp_path, monkeypatch):
    # BE-2: card_delta must finish draining before tool started/completed is emitted,
    # and buffers must be cleared between LLM rounds so fallback IDs never bleed.
    from odbms import DBMS

    import cognitrix.agents  # noqa: F401
    import cognitrix.tools  # noqa: F401
    from cognitrix.file_changes import turns as file_snapshots
    from cognitrix.models import Agent
    from cognitrix.providers import harness as _harness
    from cognitrix.providers.base import LLM
    from cognitrix.sessions.base import Session
    from cognitrix.tools import code_mode as _code_mode
    from cognitrix.utils.llm_response import LLMResponse

    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'turn-order.db'))
    await Session.create_table_async()

    session = Session(agent_id='agent-1', user_id='user-1')
    await session.save()

    event_log: list[tuple[str, str | None, str | None]] = []
    round_num = [0]

    async def slow_output(payload: dict[str, Any]) -> None:
        if isinstance(payload, dict) and payload.get('type') == 'card_delta':
            await asyncio.sleep(0.02)
            event_log.append(('card_delta', payload.get('tool_call_id'), (payload.get('card') or {}).get('title')))
        elif isinstance(payload, dict) and payload.get('type') == 'tool':
            event_log.append((f"tool:{payload.get('status')}", payload.get('tool_call_id'), payload.get('tool_name')))

    async def noop_async(*_a, **_k):
        return None

    async def fake_build_prompt(_self, _agent, _session):
        return [
            {'role': 'system', 'type': 'text', 'content': 'BASE_SYSTEM'},
            {'role': 'user', 'type': 'text', 'content': 'hi'},
        ]

    async def fake_generate(_llm, _prompt, stream=False, tools=None, **_kw):
        round_num[0] += 1
        current = round_num[0]
        sink = tool_arg_delta_sink.get()
        if current == 1:
            if sink is not None:
                sink('call_0', 'show_card', '{"card":{"title":"Round 1"}}')
            async def _gen1():
                r = LLMResponse(llm_response='')
                r.current_chunk = ''
                r.tool_calls = [{'name': 'show_card', 'arguments': {'card': {'title': 'Round 1'}}, 'tool_call_id': 'call_0'}]
                r.finish_reason = 'tool_calls'
                yield r
            return _gen1()
        if sink is not None:
            # Same fallback ID 'call_0' in round 2 must start from a clean buffer
            sink('call_0', 'show_card', '{"card":{"title":"Round 2"}}')
        async def _gen2():
            r = LLMResponse(llm_response='All set')
            r.current_chunk = 'All set'
            r.finish_reason = 'stop'
            yield r
        return _gen2()

    async def fake_call_tools(_self, tool_calls, interface='web'):
        return {
            'type': 'tool_calls_result',
            'result': [
                {
                    'tool_call_id': tc['tool_call_id'],
                    'name': tc['name'],
                    'data': 'ok',
                    'success': True,
                    'outcome': {'status': 'success', 'text': 'ok'},
                }
                for tc in tool_calls
            ],
        }

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))
    monkeypatch.setattr('cognitrix.memory.hybrid_context.HybridContextManager.build_prompt', fake_build_prompt)
    monkeypatch.setattr(Agent, 'call_tools', fake_call_tools)
    monkeypatch.setattr(Session, 'set_ran_on', noop_async)
    monkeypatch.setattr(Session, '_checkpoint', noop_async)
    monkeypatch.setattr(Session, '_save_default_folders', noop_async)
    monkeypatch.setattr(Session, 'save', noop_async)
    monkeypatch.setattr(Session, '_turn_sandbox', lambda _self, _a, _i, ctx=None: False)
    monkeypatch.setattr(file_snapshots, 'start', noop_async)
    monkeypatch.setattr(_harness, '_wait_exited', noop_async)
    monkeypatch.setattr(_code_mode, 'turn_tools', lambda _a: [])
    monkeypatch.setattr('cognitrix.computer.sandbox.client.sandbox_mode', lambda: '')

    agent = Agent(
        id='agent-1',
        name='Assistant',
        llm=LLM(
            provider='openai',
            base_url='http://localhost:9/v1',
            api_key='sk-test',
            model='gpt-test',
            supports_tool_use=True,
        ),
        system_prompt='You are {name}.',
        tools=[],
        owner_id='user-1',
        permission_level='allow',
    )

    await session._run_turn(
        'hi',
        agent,
        interface='web',
        stream=True,
        output=slow_output,
        wsquery={'type': 'generate', 'action': 'chat_message'},
        save_history=False,
    )
    assert tool_arg_delta_sink.get() is None
    assert event_log == [
        ('card_delta', 'call_0', 'Round 1'),
        ('tool:started', 'call_0', 'show_card'),
        ('tool:completed', 'call_0', 'show_card'),
        ('card_delta', 'call_0', 'Round 2'),
    ]


# ---------------------------------------------------------------------------
# 6. Server Card State Sync Endpoints (PATCH / GET)
# ---------------------------------------------------------------------------


def _auth_ctx(user_id: str, *, with_api_key: bool = False):
    from cognitrix.common.security import AuthContext
    from cognitrix.models.api_key import APIKey

    key = None
    if with_api_key:
        key = APIKey(
            name='test-key',
            user_id=user_id,
            key_hash='hash',
            prefix='ctx_test',
            scopes=['read', 'write'],
            allowed_agents=[],
            allowed_teams=[],
            webhook_secret='secret',
        )
    return AuthContext(
        user=SimpleNamespace(id=user_id, email=f'{user_id}@example.com'),
        api_key=key,
    )


async def _init_state_db(tmp_path):
    from odbms import DBMS

    from cognitrix.session_ownership import SessionOwnership
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.index import ChatIndex

    db_file = str(tmp_path / 'card-state.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await Session.create_table_async()
    await SessionOwnership.create_table_async()
    await ChatIndex.create_table_async()


async def _create_owned_session(user_id: str, agent_id: str = 'agent-1'):
    from cognitrix.session_ownership import claim_new
    from cognitrix.sessions.base import Session

    session = Session(agent_id=agent_id, user_id=user_id)
    await session.save()
    await claim_new(str(session.id), user_id, agent_id)
    return session


@pytest.mark.asyncio
async def test_card_state_endpoints_happy_path_and_ownership_isolation(tmp_path):
    from cognitrix.api.routes import sessions as routes
    from cognitrix.api.routes.sessions import CardState, CardStatePatch

    assert CardState.model_fields['updated_at'].annotation is datetime

    await _init_state_db(tmp_path)
    s_alice = await _create_owned_session('alice')
    s_bob = await _create_owned_session('bob')
    alice_ctx = _auth_ctx('alice')
    bob_ctx = _auth_ctx('bob')

    # Initially empty
    res = await routes.get_card_states(str(s_alice.id), alice_ctx)
    assert res == {'states': {}}

    # Save first card state
    patch1 = await routes.patch_card_state(
        str(s_alice.id),
        'card_abc-1.2:3',
        CardStatePatch(state={'discountPct': 15, 'region': 'EMEA', 'nested': {'level2': {'level3': True}}}),
        alice_ctx,
    )
    assert patch1 == {
        'ok': True,
        'card_id': 'card_abc-1.2:3',
        'state': {'discountPct': 15, 'region': 'EMEA', 'nested': {'level2': {'level3': True}}},
    }
    inserted_row = await CardState.find_one({'session_id': str(s_alice.id), 'card_id': 'card_abc-1.2:3'})
    assert inserted_row is not None
    assert isinstance(inserted_row.updated_at, datetime)

    # Save second card state and update first card state
    await routes.patch_card_state(
        str(s_alice.id),
        'card_second',
        CardStatePatch(state={'tab': 'overview'}),
        alice_ctx,
    )
    patch1_updated = await routes.patch_card_state(
        str(s_alice.id),
        'card_abc-1.2:3',
        CardStatePatch(state={'discountPct': 25}),
        alice_ctx,
    )
    assert patch1_updated == {'ok': True, 'card_id': 'card_abc-1.2:3', 'state': {'discountPct': 25}}
    updated_row = await CardState.find_one({'session_id': str(s_alice.id), 'card_id': 'card_abc-1.2:3'})
    assert updated_row is not None
    assert isinstance(updated_row.updated_at, datetime)

    # Persists across GET requests
    fetched = await routes.get_card_states(str(s_alice.id), alice_ctx)
    assert fetched == {
        'states': {
            'card_abc-1.2:3': {'discountPct': 25},
            'card_second': {'tab': 'overview'},
        }
    }

    # Bob cannot read or write Alice's session card states
    with pytest.raises(HTTPException) as get_err:
        await routes.get_card_states(str(s_alice.id), bob_ctx)
    assert get_err.value.status_code == 404

    with pytest.raises(HTTPException) as patch_err:
        await routes.patch_card_state(str(s_alice.id), 'card_abc-1.2:3', CardStatePatch(state={'x': 1}), bob_ctx)
    assert patch_err.value.status_code == 404

    # Bob's own session stays isolated
    assert await routes.get_card_states(str(s_bob.id), bob_ctx) == {'states': {}}


@pytest.mark.asyncio
async def test_card_state_endpoints_validation_rejections(tmp_path):
    from cognitrix.api.routes import sessions as routes
    from cognitrix.api.routes.sessions import CardStatePatch

    await _init_state_db(tmp_path)
    session = await _create_owned_session('alice')
    ctx = _auth_ctx('alice')
    sid = str(session.id)

    # Invalid card_id values (including SEC-5 blocked / dunder keys)
    for bad_id in ('', 'bad id', 'a/b', 'x' * 129, 'card$1', '__proto__', 'constructor', 'prototype', '__dunder'):
        with pytest.raises(HTTPException) as exc:
            await routes.patch_card_state(sid, bad_id, CardStatePatch(state={'a': 1}), ctx)
        assert exc.value.status_code == 422

    # 64 keys allowed; 65 keys rejected
    ok_64 = {f'k{i}': i for i in range(64)}
    res_64 = await routes.patch_card_state(sid, 'card_64', CardStatePatch(state=ok_64), ctx)
    assert res_64['ok'] is True and len(res_64['state']) == 64

    bad_65 = {f'k{i}': i for i in range(65)}
    with pytest.raises(HTTPException) as exc_keys:
        await routes.patch_card_state(sid, 'card_65', CardStatePatch(state=bad_65), ctx)
    assert exc_keys.value.status_code == 422

    # Depth 3 allowed; depth 4 rejected (dicts and lists)
    ok_depth3 = {'a': {'b': {'c': 1}}, 'arr': [[1, 2]]}
    assert (await routes.patch_card_state(sid, 'card_d3', CardStatePatch(state=ok_depth3), ctx))['ok'] is True

    with pytest.raises(HTTPException) as exc_depth_dict:
        await routes.patch_card_state(sid, 'card_d4', CardStatePatch(state={'a': {'b': {'c': {'d': 1}}}}), ctx)
    assert exc_depth_dict.value.status_code == 422

    with pytest.raises(HTTPException) as exc_depth_list:
        await routes.patch_card_state(sid, 'card_d4l', CardStatePatch(state={'a': [[[1]]]}), ctx)
    assert exc_depth_list.value.status_code == 422

    # Prototype pollution / dunder keys rejected at root and nested levels
    for bad_state in (
        {'__proto__': {'polluted': True}},
        {'constructor': 'bad'},
        {'prototype': 'bad'},
        {'__class__': 'bad'},
        {'nested': {'__proto__': 1}},
        {'nested': {'constructor': 1}},
        {'nested': {'__dunder': 1}},
    ):
        with pytest.raises(HTTPException) as exc_proto:
            await routes.patch_card_state(sid, 'card_proto', CardStatePatch(state=bad_state), ctx)
        assert exc_proto.value.status_code == 422

    # BE-3: up to 32,768 bytes allowed; > 32,768 bytes rejected
    ok_20kb = {'blob': 'x' * 20_000}
    res_20kb = await routes.patch_card_state(sid, 'card_20kb', CardStatePatch(state=ok_20kb), ctx)
    assert res_20kb['ok'] is True

    oversized = {'blob': 'x' * 32_800}
    with pytest.raises(HTTPException) as exc_size:
        await routes.patch_card_state(sid, 'card_big', CardStatePatch(state=oversized), ctx)
    assert exc_size.value.status_code == 422

    # SEC-5: total visited node cap (> 2000 values rejected even when under 32 KB)
    too_many_nodes = {'items': [1] * 2_005}
    with pytest.raises(HTTPException) as exc_nodes:
        await routes.patch_card_state(sid, 'card_nodes', CardStatePatch(state=too_many_nodes), ctx)
    assert exc_nodes.value.status_code == 422

    # Non-finite float rejected
    with pytest.raises(HTTPException) as exc_nan:
        await routes.patch_card_state(sid, 'card_nan', CardStatePatch(state={'v': float('nan')}), ctx)
    assert exc_nan.value.status_code == 422


@pytest.mark.asyncio
async def test_card_state_routes_enforce_jwt_only_over_http(tmp_path):
    from cognitrix.api.routes.sessions import sessions_api
    from cognitrix.common.security import crud_scope, get_auth_context

    await _init_state_db(tmp_path)
    session = await _create_owned_session('alice')
    sid = str(session.id)

    app = FastAPI()
    app.include_router(sessions_api, prefix='/api/v1')

    # API key auth must be rejected by jwt_only (403)
    app.dependency_overrides[crud_scope] = lambda: None
    app.dependency_overrides[get_auth_context] = lambda: _auth_ctx('alice', with_api_key=True)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        r_get = await client.get(f'/api/v1/sessions/{sid}/cards/state')
        assert r_get.status_code == 403
        r_patch = await client.patch(f'/api/v1/sessions/{sid}/cards/card_1/state', json={'state': {'a': 1}})
        assert r_patch.status_code == 403

        # JWT auth succeeds end-to-end over HTTP
        app.dependency_overrides[get_auth_context] = lambda: _auth_ctx('alice', with_api_key=False)
        r_patch_ok = await client.patch(
            f'/api/v1/sessions/{sid}/cards/card_1/state',
            json={'state': {'slider': 42}},
        )
        assert r_patch_ok.status_code == 200
        assert r_patch_ok.json() == {'ok': True, 'card_id': 'card_1', 'state': {'slider': 42}}

        r_get_ok = await client.get(f'/api/v1/sessions/{sid}/cards/state')
        assert r_get_ok.status_code == 200
        assert r_get_ok.json() == {'states': {'card_1': {'slider': 42}}}


@pytest.mark.asyncio
async def test_card_states_cleared_on_session_clear_and_delete(tmp_path, monkeypatch):
    from cognitrix.api.routes import sessions as routes
    from cognitrix.api.routes.sessions import CardState, CardStatePatch

    await _init_state_db(tmp_path)
    s1 = await _create_owned_session('alice')
    s2 = await _create_owned_session('alice')
    ctx = _auth_ctx('alice')

    async def noop_cleanup(**_kwargs):
        return None

    monkeypatch.setattr(routes, 'cleanup_owned_session_resources', noop_cleanup)

    await routes.patch_card_state(str(s1.id), 'card_a', CardStatePatch(state={'v': 1}), ctx)
    await routes.patch_card_state(str(s2.id), 'card_b', CardStatePatch(state={'v': 2}), ctx)
    assert len(await CardState.find({'session_id': str(s1.id)}) or []) == 1
    assert len(await CardState.find({'session_id': str(s2.id)}) or []) == 1

    # Clearing s1 drops s1 card states without touching s2
    await routes.delete_chat(str(s1.id), ctx)
    assert await routes.get_card_states(str(s1.id), ctx) == {'states': {}}
    assert await routes.get_card_states(str(s2.id), ctx) == {'states': {'card_b': {'v': 2}}}

    # Deleting s2 drops s2 card states
    await routes.delete_session(str(s2.id), ctx)
    assert (await CardState.find({'session_id': str(s2.id)}) or []) == []


@pytest.mark.sqlite_only
@pytest.mark.asyncio
async def test_card_state_schema_creates_unique_sqlite_index(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    db_file = str(tmp_path / 'card-state-idx.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()

    idx_rows = await DBMS.Database.query("PRAGMA index_list('card_states')")
    idx_map = {row['name']: row for row in (idx_rows or [])}
    assert 'ux_card_states_session_card' in idx_map
    assert int(idx_map['ux_card_states_session_card']['unique']) == 1


@pytest.mark.asyncio
async def test_card_state_empty_patch_deletes_row_and_schema_and_device_cleanup(tmp_path, monkeypatch):
    # BE-11: empty {} patch deletes row, config._ensure_schema registers table +
    # unique index, _ensure_card_state_table guards active tx & index failures,
    # get/patch check bool return, and devices/chats._clean_up_deleted clears CardState.
    from odbms import DBMS

    import cognitrix.config as cfg_mod
    from cognitrix.api.routes import sessions as routes
    from cognitrix.api.routes.sessions import CardState, CardStatePatch
    from cognitrix.config import _ensure_schema
    from cognitrix.devices import chats as device_chats
    from cognitrix.session_ownership import SessionOwnership

    db_file = str(tmp_path / 'card-state-be11.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()

    s1 = await _create_owned_session('alice')
    ctx = _auth_ctx('alice')
    sid = str(s1.id)

    # Empty patch deletes existing CardState row instead of leaving tombstone.
    await routes.patch_card_state(sid, 'card_reset', CardStatePatch(state={'x': 1}), ctx)
    assert len(await CardState.find({'session_id': sid}) or []) == 1
    reset_res = await routes.patch_card_state(sid, 'card_reset', CardStatePatch(state={}), ctx)
    assert reset_res == {'ok': True, 'card_id': 'card_reset', 'state': {}}
    assert (await CardState.find({'session_id': sid}) or []) == []
    assert await routes.get_card_states(sid, ctx) == {'states': {}}

    # Active transaction guard: do NOT cache DB in _CARD_STATE_ENSURED_DBS while inside a transaction.
    routes._CARD_STATE_ENSURED_DBS.clear()
    db = CardState._db()
    monkeypatch.setattr(routes, '_in_transaction', lambda _db: True)
    assert await routes._ensure_card_state_table() is True
    assert db not in routes._CARD_STATE_ENSURED_DBS

    # Index failure: return False and do NOT cache DB in _CARD_STATE_ENSURED_DBS.
    monkeypatch.setattr(routes, '_in_transaction', lambda _db: False)
    async def fail_index(*_a, **_k):
        raise RuntimeError('index boom')

    if hasattr(db, 'create_index'):
        monkeypatch.setattr(db, 'create_index', fail_index)
    monkeypatch.setattr(cfg_mod, '_create_mysql_index', fail_index)
    assert await routes._ensure_card_state_table() is False
    assert db not in routes._CARD_STATE_ENSURED_DBS

    # get_card_states & patch_card_state check bool return and raise 503 when unavailable.
    with pytest.raises(HTTPException) as get_503:
        await routes.get_card_states(sid, ctx)
    assert get_503.value.status_code == 503
    with pytest.raises(HTTPException) as patch_503:
        await routes.patch_card_state(sid, 'card_fail', CardStatePatch(state={'a': 1}), ctx)
    assert patch_503.value.status_code == 503
    monkeypatch.undo()

    # Synced delete via devices/chats._clean_up_deleted clears CardState rows.
    s2 = await _create_owned_session('alice')
    await routes.patch_card_state(str(s2.id), 'card_sync', CardStatePatch(state={'k': 'v'}), ctx)
    assert len(await CardState.find({'session_id': str(s2.id)}) or []) == 1
    binding = await SessionOwnership.find_one({'session_id': str(s2.id)})
    assert binding is not None

    async def noop_cleanup(**_kwargs):
        return None

    monkeypatch.setattr(routes, 'cleanup_owned_session_resources', noop_cleanup)
    await device_chats._clean_up_deleted(binding)
    assert (await CardState.find({'session_id': str(s2.id)}) or []) == []
