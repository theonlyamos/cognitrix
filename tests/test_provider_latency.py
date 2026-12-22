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


# --- #6 service_tier & text_verbosity --------------------------------------------


def test_normalize_service_tier_and_text_verbosity():
    from cognitrix.providers.base import normalize_service_tier, normalize_text_verbosity

    for raw, expected in (
        ('standard', 'standard'),
        (' FAST ', 'fast'),
        ('UltraFast', 'ultrafast'),
        ('', ''),
        (None, ''),
        ('priority', ''),
        ('turbo', ''),
    ):
        assert normalize_service_tier(raw) == expected

    for raw, expected in (
        ('low', 'low'),
        (' Medium ', 'medium'),
        ('HIGH', 'high'),
        ('', ''),
        (None, ''),
        ('verbose', ''),
    ):
        assert normalize_text_verbosity(raw) == expected


def test_openai_service_tier_and_verbosity_resolution_and_gating():
    from cognitrix import app_settings
    from cognitrix.providers.base import (
        LLM,
        _apply_provider_param_rules,
        turn_service_tier,
        turn_text_verbosity,
    )

    llm = LLM(provider='openai', model='gpt-5.4', api_key='sk-test', base_url='https://api.openai.com/v1')
    # Default: omitted
    out = _apply_provider_param_rules(llm, {'model': llm.model, 'messages': []})
    assert 'service_tier' not in out and 'verbosity' not in out

    # App setting fallback: COGNITRIX_MODEL_SPEED -> priority
    app_settings.override('COGNITRIX_MODEL_SPEED', 'fast')
    try:
        out = _apply_provider_param_rules(llm, {'model': llm.model, 'messages': []})
        assert out['service_tier'] == 'priority'

        # llm.service_tier wins over COGNITRIX_MODEL_SPEED
        llm_std = llm.model_copy(update={'service_tier': 'standard', 'text_verbosity': 'low'})
        out = _apply_provider_param_rules(llm_std, {'model': llm_std.model, 'messages': []})
        assert out['service_tier'] == 'default'
        assert out['verbosity'] == 'low'

        # turn_service_tier & turn_text_verbosity win over llm fields
        t_tier = turn_service_tier.set('ultrafast')
        t_verb = turn_text_verbosity.set('high')
        try:
            out = _apply_provider_param_rules(llm_std, {'model': llm_std.model, 'messages': []})
            assert out['service_tier'] == 'priority'
            assert out['verbosity'] == 'high'
        finally:
            turn_service_tier.reset(t_tier)
            turn_text_verbosity.reset(t_verb)

        # Older OpenAI model (gpt-4o) gets service_tier but not verbosity
        llm_4o = LLM(
            provider='openai', model='gpt-4o', api_key='sk-test',
            base_url='https://api.openai.com/v1', service_tier='fast', text_verbosity='low',
        )
        out_4o = _apply_provider_param_rules(llm_4o, {'model': llm_4o.model, 'messages': []})
        assert out_4o['service_tier'] == 'priority'
        assert 'verbosity' not in out_4o

        # Custom proxy / non-official OpenAI URL and ChatGPT plan never receive service_tier/verbosity
        proxy_llm = LLM(
            provider='openai', model='gpt-5.4', api_key='sk-test',
            base_url='https://proxy.example.com/v1', service_tier='fast', text_verbosity='low',
        )
        out_proxy = _apply_provider_param_rules(proxy_llm, {'model': proxy_llm.model, 'messages': []})
        assert 'service_tier' not in out_proxy and 'verbosity' not in out_proxy

        plan_llm = LLM(provider='chatgpt', model='gpt-6.1-sol', service_tier='fast', text_verbosity='low')
        plan_params = cp.build_params(plan_llm, [{'role': 'user', 'content': 'hi'}], None, 'low')
        assert 'service_tier' not in plan_params and 'verbosity' not in (plan_params.get('text') or {})
    finally:
        app_settings.override('COGNITRIX_MODEL_SPEED', None)


async def test_anthropic_native_service_tier_and_clean_retry_without_it():
    import anthropic
    import httpx2

    from cognitrix.providers.base import LLM, turn_service_tier

    llm = LLM(
        provider='anthropic', model='claude-sonnet-5-6', api_key='k',
        base_url='https://api.anthropic.com/v1/', service_tier='fast',
    )
    params = native.build_params(llm, [{'role': 'user', 'content': 'hi'}], None, 'low')
    assert params['service_tier'] == 'auto'

    t_tok = turn_service_tier.set('standard')
    try:
        std_params = native.build_params(llm, [{'role': 'user', 'content': 'hi'}], None, 'low')
        assert std_params['service_tier'] == 'standard_only'
    finally:
        turn_service_tier.reset(t_tok)

    # When Anthropic rejects service_tier with BadRequestError, _create strips it and retries cleanly.
    NS = types.SimpleNamespace
    calls: list[dict] = []
    fallback_used: list[bool] = []

    class Messages:
        async def create(self, **p):
            calls.append(dict(p))
            if 'service_tier' in p:
                raise anthropic.BadRequestError(
                    'service_tier is not supported for this organization',
                    response=httpx2.Response(400, request=httpx2.Request('POST', 'https://api.anthropic.com/v1/messages')),
                    body={'error': {'message': 'service_tier not supported'}},
                )
            return NS(
                content=[NS(type='text', text='Recovered natively')],
                stop_reason='end_turn',
                usage=NS(
                    input_tokens=10, cache_read_input_tokens=0, cache_creation_input_tokens=0,
                    output_tokens=4, service_tier='standard',
                ),
            )

    async def compat_fallback():
        fallback_used.append(True)
        return types.SimpleNamespace(llm_response='compat')

    reply = await native.respond(NS(messages=Messages()), params, compat_fallback)
    assert reply.llm_response == 'Recovered natively'
    assert reply.timing is not None and reply.timing['service_tier'] == 'standard'
    assert len(calls) == 2
    assert 'service_tier' in calls[0] and 'service_tier' not in calls[1]
    assert fallback_used == []


async def test_non_streaming_openai_preserves_returned_service_tier_in_timing():
    NS = types.SimpleNamespace

    async def create(**params):
        return NS(
            service_tier='priority',
            choices=[NS(finish_reason='stop', message=NS(content='Fast answer', tool_calls=None))],
            usage=NS(prompt_tokens=12, completion_tokens=5),
        )

    client = NS(chat=NS(completions=NS(create=create)))
    resp = await LLMManager._handle_non_streaming_response(client, {'model': 'gpt-5.4'})
    assert resp.error is None
    assert resp.llm_response == 'Fast answer'
    assert resp.timing is not None
    assert resp.timing['service_tier'] == 'priority'
    assert resp.timing['stream_ms'] is not None


async def test_cli_harness_maps_service_tier_to_fast_mode_unless_explicitly_false(monkeypatch):
    from cognitrix import app_settings
    from cognitrix.providers import harness
    from cognitrix.providers.base import LLM, turn_fast_mode, turn_service_tier

    seen: list[bool] = []

    async def fake_respond(llm, messages, effort):
        seen.append(harness.fast_mode_for(llm))
        return types.SimpleNamespace(llm_response='ok', error=None)

    monkeypatch.setattr(harness, 'respond', fake_respond)

    cli_llm = LLM(provider='claude-code', model='claude-opus-5-6', fast_mode=False, service_tier='fast')
    await LLMManager.generate_response(cli_llm, [{'role': 'user', 'content': 'hi'}], stream=False)
    assert seen == [True]
    # Original LLM is not mutated.
    assert cli_llm.fast_mode is False

    # Explicit turn_fast_mode=False overrides service_tier='ultrafast'.
    seen.clear()
    t_fast = turn_fast_mode.set(False)
    t_tier = turn_service_tier.set('ultrafast')
    try:
        await LLMManager.generate_response(cli_llm, [{'role': 'user', 'content': 'hi'}], stream=False)
        assert seen == [False]
    finally:
        turn_service_tier.reset(t_tier)
        turn_fast_mode.reset(t_fast)

    # COGNITRIX_MODEL_SPEED='ultrafast' also maps to fast_mode=True for codex.
    seen.clear()
    codex_llm = LLM(provider='codex', model='gpt-6.2-sol', fast_mode=False)
    app_settings.override('COGNITRIX_MODEL_SPEED', 'ultrafast')
    try:
        await LLMManager.generate_response(codex_llm, [{'role': 'user', 'content': 'hi'}], stream=False)
        assert seen == [True]
    finally:
        app_settings.override('COGNITRIX_MODEL_SPEED', None)


# --- #11 async model listing & cached ChatGPT plan state -------------------------


async def test_async_get_supported_models_uses_async_clients(monkeypatch):
    from cognitrix.providers import base
    from cognitrix.providers.base import LLM, async_get_supported_models

    # OpenAI-compatible provider uses AsyncOpenAI (never sync openai.OpenAI)
    called_async = []

    class FakeAsyncClient:
        def __init__(self, **kw):
            called_async.append(kw)
            self.models = types.SimpleNamespace(list=self._list)

        async def _list(self):
            return types.SimpleNamespace(data=[types.SimpleNamespace(id='gpt-5.4')])

    def forbid_sync(*a, **kw):
        raise AssertionError('sync openai.OpenAI must not be called on async path')

    base._client_cache.clear()
    monkeypatch.setattr(base, 'AsyncOpenAI', FakeAsyncClient)
    monkeypatch.setattr(openai, 'OpenAI', forbid_sync)
    llm = LLM(provider='openai', model='gpt-5.4', api_key='sk-async-test', base_url='https://api.openai.com/v1')
    result = await async_get_supported_models(llm)
    assert [m.id for m in result.data] == ['gpt-5.4']
    assert len(called_async) == 1

    # OpenRouter uses httpx.AsyncClient
    or_called = []

    class FakeAsyncHTTP:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, headers=None):
            or_called.append(url)
            return types.SimpleNamespace(
                status_code=200,
                json=lambda: {'data': [{'id': 'openai/gpt-5.4'}, {'id': 'anthropic/claude-sonnet-5-6'}]},
            )

    monkeypatch.setattr(httpx, 'AsyncClient', FakeAsyncHTTP)
    or_llm = LLM(provider='openrouter', model='openai/gpt-5.4', api_key='or-key')
    models = await or_llm.async_get_supported_models()
    assert models == ['openai/gpt-5.4', 'anthropic/claude-sonnet-5-6']
    assert or_called == ['https://openrouter.ai/api/v1/models']


def test_sync_openrouter_list_models_uses_httpx_not_requests(monkeypatch):
    from cognitrix.providers import base

    seen_urls: list[str] = []

    def fake_get(url, headers=None, timeout=None):
        seen_urls.append(url)
        return types.SimpleNamespace(status_code=200, json=lambda: {'data': [{'id': 'm1'}]})

    monkeypatch.setattr(httpx, 'get', fake_get)
    assert base._openrouter_list_models('k') == ['m1']
    assert seen_urls == ['https://openrouter.ai/api/v1/models']


async def test_chatgpt_access_token_caches_disk_reads_and_reloads_on_change(tmp_path, monkeypatch):
    import time as time_mod

    from cognitrix.common import secret_box
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    cp._state_cache = None

    unseal_calls = 0
    real_unseal = secret_box.unseal_or_empty

    def counting_unseal(val):
        nonlocal unseal_calls
        unseal_calls += 1
        return real_unseal(val)

    monkeypatch.setattr(secret_box, 'unseal_or_empty', counting_unseal)

    session = {
        'subject': 's1', 'email': 'a@example.com', 'client_id': 'c1', 'owner_id': 'o1',
        'access_token': 'tok-v1', 'refresh_token': 'rt-1', 'expires_at': time_mod.time() + 3600,
    }
    cp._write({'host_id': 'urn:uuid:1', 'session': session})
    cp._state_cache = None  # force cold disk read

    assert await cp.access_token() == 'tok-v1'
    assert unseal_calls == 1
    # Subsequent calls hit the mtime/size/inode cache without re-reading or decrypting disk.
    assert await cp.access_token() == 'tok-v1'
    assert await cp.access_token() == 'tok-v1'
    assert unseal_calls == 1

    # When the state file changes on disk, cache invalidates and loads the fresh token.
    session2 = {**session, 'access_token': 'tok-v2'}
    cp._write({'host_id': 'urn:uuid:1', 'session': session2})
    cp._state_cache = None  # simulate another process writing the file
    assert await cp.access_token() == 'tok-v2'
    assert unseal_calls == 2


async def test_provider_key_test_route_uses_async_probe(monkeypatch):
    from cognitrix.api.routes import providers
    from cognitrix.providers import base

    closed = []

    class FakeAsyncProbeClient:
        def __init__(self, **kw):
            self.models = types.SimpleNamespace(list=self._list)

        async def _list(self):
            return types.SimpleNamespace(data=[types.SimpleNamespace(id='m1'), types.SimpleNamespace(id='m2')])

        async def close(self):
            closed.append(True)

    def forbid_sync(*a, **kw):
        raise AssertionError('sync openai.OpenAI must not be used in async test_provider_key route')

    monkeypatch.setattr(base, 'AsyncOpenAI', FakeAsyncProbeClient)
    monkeypatch.setattr(openai, 'OpenAI', forbid_sync)
    monkeypatch.setattr(base, '_resolve_runtime_config', lambda p: {
        'api_key': 'sk-probe', 'base_url': 'https://api.openai.com/v1', 'model': 'gpt-5.4',
    })
    res = await providers.test_provider_key('openai', _ctx=None)
    assert res == {'ok': True, 'message': 'Works. 2 models available.'}
    assert closed == [True]


