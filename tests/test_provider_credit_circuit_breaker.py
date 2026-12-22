"""Tests for P0-2 provider credit/quota classification, fail-fast, cooldown circuit-breaker, and OpenRouter clamping."""
from __future__ import annotations

from types import SimpleNamespace as NS

import anthropic
import httpx
import openai
import pytest

from cognitrix import app_settings
from cognitrix.providers import anthropic_native, backup, base, chatgpt_plan
from cognitrix.providers.base import LLM, LLMManager
from cognitrix.tasks.accounting import task_accounting_scope
from cognitrix.tasks.budget import BudgetLedger, TaskBudget
from cognitrix.utils.llm_response import LLMResponse


@pytest.fixture(autouse=True)
def _clean(tmp_path, monkeypatch):
    from cognitrix.config import settings
    from cognitrix.providers import saved_keys

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(saved_keys, '_cache', None)
    backup.reset()
    yield
    backup.reset()
    app_settings.override('COGNITRIX_BACKUP_ON', None)
    app_settings.override('COGNITRIX_BACKUP_MODEL', None)
    app_settings.override('COGNITRIX_PROVIDER_CREDIT_COOLDOWN_SECONDS', None)


def _openai_status_error(
    status: int,
    message: str = '',
    body: dict | str | None = None,
    url: str = 'https://api.openai.com/v1/chat/completions',
) -> openai.APIStatusError:
    resp = httpx.Response(status, request=httpx.Request('POST', url))
    if status == 429:
        return openai.RateLimitError(message, response=resp, body=body)
    if status == 400:
        return openai.BadRequestError(message, response=resp, body=body)
    return openai.APIStatusError(message, response=resp, body=body)


def _anthropic_error(status: int, message: str, body: dict | None = None):
    resp = httpx.Response(status, request=httpx.Request('POST', 'https://api.anthropic.com/v1/messages'))
    if status == 429:
        return anthropic.RateLimitError(message, response=resp, body=body)
    return anthropic.BadRequestError(message, response=resp, body=body)


# --- 1. Classification: billing/quota vs transient rate limit ----------------

def test_billing_vs_transient_error_classification():
    # OpenAI 429 zero-credit / insufficient_quota -> non-transient CREDIT
    no_credits = _openai_status_error(
        429, 'Error code: 429 - You have no credits remaining',
        body={'error': {'message': 'You have no credits remaining', 'type': 'insufficient_quota'}},
    )
    assert backup.is_billing_or_quota_error(no_credits) is True
    assert backup.failure_reason(no_credits) == backup.CREDIT

    # Stringified OpenAI 429 zero-credit error (as produced by _handle_non_streaming_response) -> CREDIT, not RATE
    str_no_credits = 'Response error: Error code: 429 - You have no credits remaining. Please add credits.'
    assert backup.is_billing_or_quota_error(str_no_credits) is True
    assert backup.failure_reason(str_no_credits) == backup.CREDIT

    # OpenAI 429 zero-credit exception without structured insufficient_quota code -> still CREDIT
    no_credits_no_code = _openai_status_error(
        429, 'Error code: 429 - You have no credits remaining',
        body={'error': {'message': 'You have no credits remaining'}},
    )
    assert backup.is_billing_or_quota_error(no_credits_no_code) is True
    assert backup.failure_reason(no_credits_no_code) == backup.CREDIT

    quota_code_only = _openai_status_error(
        429, '', body={'error': {'code': 'insufficient_quota', 'type': 'insufficient_quota'}},
    )
    assert backup.is_billing_or_quota_error(quota_code_only) is True
    assert backup.failure_reason(quota_code_only) == backup.CREDIT

    # Normal transient RPM/TPM 429 -> NOT billing; stays RATE
    transient_429 = _openai_status_error(
        429, 'Error code: 429 - Rate limit reached for gpt-5.4 on tokens per min (TPM)',
        body={'error': {'code': 'rate_limit_exceeded', 'message': 'Rate limit reached for gpt-5.4'}},
    )
    assert backup.is_billing_or_quota_error(transient_429) is False
    assert backup.failure_reason(transient_429) == backup.RATE
    assert backup.failure_reason(
        'Response error: Error code: 429 - Rate limit reached for gpt-5.4 on tokens per min (TPM)'
    ) == backup.RATE

    # Anthropic 400 credit balance -> CREDIT
    anthropic_credit = _anthropic_error(
        400, 'Your credit balance is too low to access the Anthropic API.',
        body={'type': 'error', 'error': {'type': 'invalid_request_error',
                                         'message': 'Your credit balance is too low to access the Anthropic API.'}},
    )
    assert backup.is_billing_or_quota_error(anthropic_credit) is True
    assert backup.failure_reason(anthropic_credit) == backup.CREDIT

    # Unrelated 400 mentioning 'billing' or 'line 402' -> NOT billing
    bad_schema = _anthropic_error(400, "Invalid schema for function 'update_billing': syntax error at line 402")
    assert backup.is_billing_or_quota_error(bad_schema) is False
    assert backup.failure_reason(bad_schema) == ''
    assert backup.failure_reason("Error code: 400 - syntax error at line 402") == ''

    # Bare HTTP 402 with empty body (Google) -> CREDIT
    bare_402 = _openai_status_error(402, '', body=None, url='https://generativelanguage.googleapis.com/v1beta/openai/v1')
    assert backup.is_billing_or_quota_error(bare_402) is True
    assert backup.failure_reason(bare_402) == backup.CREDIT
    assert base._error_text(bare_402) == 'Error code: 402'
    assert backup.failure_reason(f'Response error: {base._error_text(bare_402)}') == backup.CREDIT


# --- 2. Non-transient billing errors fail fast without 5x backoff ------------

@pytest.mark.asyncio
async def test_openai_429_zero_credits_fails_fast_without_retries(monkeypatch):
    sleeps: list[float] = []
    calls = 0

    async def fake_sleep(delay):
        sleeps.append(delay)

    async def create(**_params):
        nonlocal calls
        calls += 1
        raise _openai_status_error(
            429,
            'Error code: 429 - You have no credits remaining',
            body={'error': {'code': 'insufficient_quota', 'type': 'insufficient_quota',
                            'message': 'You have no credits remaining'}},
        )

    monkeypatch.setattr(base.asyncio, 'sleep', fake_sleep)
    client = NS(chat=NS(completions=NS(create=create)), base_url='https://api.openai.com/v1')
    with pytest.raises(openai.RateLimitError):
        await base._create_with_retry(client, {'model': 'gpt-5.4', 'messages': []})

    assert calls == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_openai_transient_429_still_retries(monkeypatch):
    sleeps: list[float] = []
    calls = 0

    async def fake_sleep(delay):
        sleeps.append(delay)

    async def create(**_params):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _openai_status_error(
                429, 'Error code: 429 - Rate limit reached for gpt-5.4',
                body={'error': {'code': 'rate_limit_exceeded', 'message': 'Rate limit reached'}},
            )
        return 'ok'

    monkeypatch.setattr(base.asyncio, 'sleep', fake_sleep)
    client = NS(chat=NS(completions=NS(create=create)), base_url='https://api.openai.com/v1')
    assert await base._create_with_retry(client, {'model': 'gpt-5.4', 'messages': []}) == 'ok'
    assert calls == 2
    assert len(sleeps) == 1


@pytest.mark.asyncio
async def test_anthropic_429_credit_error_fails_fast_without_retries(monkeypatch):
    sleeps: list[float] = []
    calls = 0

    async def fake_sleep(delay):
        sleeps.append(delay)

    async def create(**_params):
        nonlocal calls
        calls += 1
        raise _anthropic_error(
            429,
            'Your credit balance is too low to access the Anthropic API.',
            body={'type': 'error', 'error': {'type': 'credit_balance_too_low',
                                             'message': 'Your credit balance is too low to access the Anthropic API.'}},
        )

    monkeypatch.setattr(anthropic_native.asyncio, 'sleep', fake_sleep)
    client = NS(messages=NS(create=create))
    with pytest.raises(anthropic.RateLimitError):
        await anthropic_native._create(client, {'model': 'claude-sonnet-5-5', 'messages': []})

    assert calls == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_chatgpt_plan_open_stream_429_zero_credits_fails_fast(monkeypatch):
    sleeps: list[float] = []
    calls = 0

    async def fake_sleep(delay):
        sleeps.append(delay)

    async def create(**_params):
        nonlocal calls
        calls += 1
        raise _openai_status_error(
            429,
            'You have no credits remaining',
            body={'error': {'code': 'insufficient_quota', 'message': 'You have no credits remaining'}},
        )

    monkeypatch.setattr(chatgpt_plan.asyncio, 'sleep', fake_sleep)
    client = NS(responses=NS(create=create))
    with pytest.raises(chatgpt_plan.ChatGPTPlanError) as exc_info:
        await chatgpt_plan._open_stream({'model': 'gpt-6.2-sol', 'input': []}, client=client)

    assert calls == 1
    assert sleeps == []
    assert backup.failure_reason(str(exc_info.value)) == backup.CREDIT


@pytest.mark.asyncio
async def test_chatgpt_plan_open_stream_transient_429_still_retries(monkeypatch):
    sleeps: list[float] = []
    calls = 0

    async def fake_sleep(delay):
        sleeps.append(delay)

    async def create(**_params):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _openai_status_error(
                429,
                'Rate limit reached',
                body={'error': {'code': 'rate_limit_exceeded', 'message': 'Rate limit reached'}},
            )
        return 'stream-ok'

    monkeypatch.setattr(chatgpt_plan.asyncio, 'sleep', fake_sleep)
    client = NS(responses=NS(create=create))
    assert await chatgpt_plan._open_stream({'model': 'gpt-6.2-sol', 'input': []}, client=client) == 'stream-ok'
    assert calls == 2
    assert len(sleeps) == 1


# --- 3. Anthropic 400 credit errors skip Helicone/OpenAI-compat fallback -----

@pytest.mark.asyncio
async def test_anthropic_400_credit_skips_compat_fallback_in_respond_and_stream():
    credit_err = _anthropic_error(
        400,
        'Your credit balance is too low to access the Anthropic API.',
        body={'type': 'error', 'error': {'type': 'invalid_request_error',
                                         'message': 'Your credit balance is too low to access the Anthropic API.'}},
    )
    fallback_calls = 0

    async def create(**_params):
        raise credit_err

    client = NS(messages=NS(create=create))

    async def fallback_reply():
        nonlocal fallback_calls
        fallback_calls += 1
        return LLMResponse(llm_response='compat')

    reply = await anthropic_native.respond(client, {'model': 'claude-sonnet-5-5', 'messages': []}, fallback_reply)
    assert fallback_calls == 0
    assert reply.error and backup.failure_reason(reply.error) == backup.CREDIT

    async def fallback_stream():
        nonlocal fallback_calls
        fallback_calls += 1
        yield LLMResponse(llm_response='compat')

    chunks = [c async for c in anthropic_native.stream(client, {'model': 'claude-sonnet-5-5', 'messages': []}, fallback_stream)]
    assert fallback_calls == 0
    assert len(chunks) == 1
    assert chunks[0].error and backup.failure_reason(chunks[0].error) == backup.CREDIT


# --- 4. Google bare HTTP 402 & per-(provider, key) cooldown circuit-breaker --

@pytest.mark.asyncio
async def test_google_bare_402_surfaces_error_code_and_marks_backup_depleted(monkeypatch):
    from cognitrix.config import settings

    keys = {'anthropic': 'sk-ant', 'google': 'sk-goog', 'groq': 'sk-groq'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))

    # Direct handler test: bare HTTP 402 with empty message never produces blank error text.
    async def bare_402_create(**_params):
        raise _openai_status_error(402, '', body=None, url='https://generativelanguage.googleapis.com/v1beta/openai/v1')

    google_client = NS(
        chat=NS(completions=NS(create=bare_402_create)),
        base_url='https://generativelanguage.googleapis.com/v1beta/openai/v1',
    )
    non_stream = await LLMManager._handle_non_streaming_response(google_client, {'model': 'gemini-3.6-flash'})
    assert non_stream.error == 'Response error: Error code: 402'
    assert backup.failure_reason(non_stream.error) == backup.CREDIT

    stream_chunks = [c async for c in LLMManager._handle_streaming_response(google_client, {'model': 'gemini-3.6-flash'})]
    assert stream_chunks[-1].error == 'Streaming error: Error code: 402'
    assert backup.failure_reason(stream_chunks[-1].error) == backup.CREDIT

    # Cascade test: Anthropic 400 credit -> Google backup bare 402 -> Google is also marked depleted,
    # so the next call skips BOTH Anthropic and Google and routes straight to Groq.
    calls: list[str] = []

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwds):
        calls.append(llm.provider)
        if llm.provider == 'anthropic':
            return LLMResponse(error='Response error: Your credit balance is too low to access the Anthropic API.')
        if llm.provider == 'google':
            return LLMResponse(error='Response error: Error code: 402')
        reply = LLMResponse()
        reply.add_chunk('from groq')
        return reply

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(fake_generate))
    llm = LLM(provider='anthropic', model='claude-sonnet-5-5', api_key='sk-ant')
    first = await llm([{'role': 'user', 'content': 'hi'}])
    assert first.error and '402' in first.error
    assert calls == ['anthropic', 'google']

    second = await llm([{'role': 'user', 'content': 'hi'}])
    assert second.error is None and second.llm_response == 'from groq'
    assert calls == ['anthropic', 'google', 'groq']

    # Streaming cascade: when a backup fails on stream, it is also marked depleted.
    backup.reset()
    stream_calls: list[str] = []

    async def fake_stream_generate(llm, prompt, stream=False, tools=None, **kwds):
        stream_calls.append(llm.provider)

        async def gen():
            if llm.provider == 'anthropic':
                yield LLMResponse(error='Streaming error: Your credit balance is too low.')
            elif llm.provider == 'google':
                yield LLMResponse(error='Streaming error: Error code: 402')
            else:
                r = LLMResponse()
                r.add_chunk('streamed from groq')
                r.current_chunk = 'streamed from groq'
                yield r
        return gen()

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(fake_stream_generate))
    first_stream = [c async for c in await llm([{'role': 'user', 'content': 'hi'}], stream=True)]
    assert first_stream[-1].error and '402' in first_stream[-1].error
    assert stream_calls == ['anthropic', 'google']

    second_stream = [c async for c in await llm([{'role': 'user', 'content': 'hi'}], stream=True)]
    assert second_stream[-1].error is None and second_stream[-1].llm_response == 'streamed from groq'
    assert stream_calls == ['anthropic', 'google', 'groq']


@pytest.mark.asyncio
async def test_credit_cooldown_is_scoped_per_provider_and_key_not_model(monkeypatch):
    from cognitrix.config import settings

    keys = {'openai': 'sk-empty', 'anthropic': 'sk-healthy'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))

    # Mark openai:gpt-6.2-sol depleted on sk-empty; another model on the SAME key is also down
    # (even with trailing-slash differences), while a DIFFERENT key is immediately usable.
    primary = LLM(provider='openai', model='gpt-6.2-sol', api_key='sk-empty', base_url='https://api.openai.com/v1/')
    sibling = LLM(provider='openai', model='gpt-5.4-mini', api_key='sk-empty', base_url='https://api.openai.com/v1')
    fresh_key = LLM(provider='openai', model='gpt-6.2-sol', api_key='sk-funded', base_url='https://api.openai.com/v1')

    backup.mark_down(primary, backup.CREDIT)
    assert backup.known_down(primary) == backup.CREDIT
    assert backup.known_down(sibling) == backup.CREDIT
    assert backup.known_down(fresh_key) == ''
    # Raw API key never stored in cooldown dict keys.
    assert all('sk-empty' not in k for k in backup._provider_down)
    assert all('sk-empty' not in k for k in backup._down)

    # Same-provider backup on the same exhausted key is skipped on CREDIT, routing to anthropic instead.
    calls: list[str] = []

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwds):
        calls.append(f'{llm.provider}:{llm.model}')
        if llm.provider == 'openai':
            return LLMResponse(error='Error code: 429 - insufficient_quota: You have no credits remaining')
        reply = LLMResponse()
        reply.add_chunk('ok')
        return reply

    backup.reset()
    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(fake_generate))
    with_same_provider_backup = LLM(
        provider='openai', model='gpt-6.2-sol', api_key='sk-empty',
        backup_provider='openai', backup_model='gpt-5.4-mini',
    )
    got = await with_same_provider_backup([{'role': 'user', 'content': 'hi'}])
    assert got.llm_response == 'ok'
    assert calls == ['openai:gpt-6.2-sol', 'anthropic:' + settings.get_default_model('anthropic')]


@pytest.mark.asyncio
async def test_credit_cooldown_short_circuits_when_no_backup_and_expires(monkeypatch):
    from cognitrix.config import settings

    keys = {'openai': 'sk-empty'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))
    app_settings.override('COGNITRIX_PROVIDER_CREDIT_COOLDOWN_SECONDS', '300')

    now = [1000.0]
    monkeypatch.setattr(backup.time, 'monotonic', lambda: now[0])

    calls: list[str] = []

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwds):
        calls.append(llm.model)
        err = LLMResponse(error='Error code: 429 - insufficient_quota: You have no credits remaining')
        if not stream:
            return err

        async def gen():
            err.current_chunk = err.error
            yield err
        return gen()

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(fake_generate))
    llm = LLM(provider='openai', model='gpt-6.2-sol', api_key='sk-empty')
    sibling = LLM(provider='openai', model='gpt-5.4-mini', api_key='sk-empty')

    # First call hits provider and trips 300s credit cooldown.
    first = await llm([{'role': 'user', 'content': 'hi'}])
    assert first.error and calls == ['gpt-6.2-sol']

    # Second call (even on another model on the same key, and streaming) short-circuits with 0 provider calls.
    second = await sibling([{'role': 'user', 'content': 'hi'}])
    assert second.error and 'out of credit' in second.error and 'cooldown' in second.error
    assert calls == ['gpt-6.2-sol']

    streamed = [c async for c in await llm([{'role': 'user', 'content': 'hi'}], stream=True)]
    assert len(streamed) == 1 and streamed[0].error and 'cooldown' in streamed[0].current_chunk
    assert calls == ['gpt-6.2-sol']

    # After cooldown expires, provider is tried again.
    now[0] += 301.0
    await llm([{'role': 'user', 'content': 'hi'}])
    assert calls == ['gpt-6.2-sol', 'gpt-6.2-sol']


def test_saving_provider_key_clears_credit_cooldown(tmp_path, monkeypatch):
    from cognitrix.common import secret_box
    from cognitrix.config import settings
    from cognitrix.providers import saved_keys

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(saved_keys, '_cache', None)
    secret_box.reset_key_cache()
    try:
        llm = LLM(provider='openai', model='gpt-6.2-sol', api_key='fake' + 'a' * 12)
        backup.mark_down(llm, backup.CREDIT)
        assert backup.known_down(llm) == backup.CREDIT

        saved_keys.set_saved_key('openai', 'fake' + 'b' * 12)
        assert backup.known_down(llm) == ''
    finally:
        secret_box.reset_key_cache()


# --- 5. OpenRouter 402 max_tokens clamping -----------------------------------

@pytest.mark.asyncio
async def test_openrouter_402_clamps_max_tokens_and_retries_once():
    seen: list[dict] = []

    async def create(**params):
        seen.append(dict(params))
        if len(seen) == 1:
            raise _openai_status_error(
                402,
                'Error code: 402 - This request requires more credits, or fewer max_tokens. '
                'You requested up to 32000 tokens, but can only afford 5,104. '
                'To increase, visit https://openrouter.ai/settings/credits',
                url='https://gateway.helicone.ai/api/v1/chat/completions',
            )
        return 'ok'

    # Works through Helicone gateway via Helicone-Target-Provider header.
    client = NS(
        chat=NS(completions=NS(create=create)),
        base_url='https://gateway.helicone.ai/api/v1',
        default_headers={'Helicone-Target-Provider': 'OPENROUTER'},
    )
    result = await base._create_with_retry(
        client, {'model': 'anthropic/claude-sonnet-5-5', 'messages': [], 'max_tokens': 32000},
    )
    assert result == 'ok'
    assert [p['max_tokens'] for p in seen] == [32000, int(5104 * base._OPENROUTER_CLAMP_SAFETY_RATIO)]


@pytest.mark.asyncio
async def test_openrouter_402_clamp_bounds_and_single_retry_guard():
    # 1. If the clamped retry STILL hits 402, stop after 1 clamp retry (2 total calls).
    calls = 0

    async def always_402(**_params):
        nonlocal calls
        calls += 1
        raise _openai_status_error(
            402,
            'This request requires more credits, or fewer max_tokens. You requested up to 32000 tokens, '
            'but can only afford 5104.',
            url='https://openrouter.ai/api/v1/chat/completions',
        )

    or_client = NS(chat=NS(completions=NS(create=always_402)), base_url='https://openrouter.ai/api/v1')
    with pytest.raises(openai.APIStatusError):
        await base._create_with_retry(or_client, {'model': 'm', 'messages': [], 'max_tokens': 32000})
    assert calls == 2

    # 2. Below minimum floor (affordable=0 or 100) -> fail fast on attempt 1 (no pointless tiny retry).
    calls = 0

    async def tiny_budget(**_params):
        nonlocal calls
        calls += 1
        raise _openai_status_error(
            402,
            'This request requires more credits, or fewer max_tokens. You requested up to 8192 tokens, '
            'but can only afford 100.',
            url='https://openrouter.ai/api/v1/chat/completions',
        )

    or_client_tiny = NS(chat=NS(completions=NS(create=tiny_budget)), base_url='https://openrouter.ai/api/v1')
    with pytest.raises(openai.APIStatusError):
        await base._create_with_retry(or_client_tiny, {'model': 'm', 'messages': [], 'max_tokens': 8192})
    assert calls == 1

    # 3. Requested max_tokens already below affordable limit -> do NOT raise or retry.
    calls = 0
    or_client_small_req = NS(chat=NS(completions=NS(create=always_402)), base_url='https://openrouter.ai/api/v1')
    with pytest.raises(openai.APIStatusError):
        await base._create_with_retry(or_client_small_req, {'model': 'm', 'messages': [], 'max_tokens': 1000})
    assert calls == 1

    # 4. Non-OpenRouter provider (Google via Helicone) NEVER clamps on 402.
    calls = 0
    google_via_helicone = NS(
        chat=NS(completions=NS(create=always_402)),
        base_url='https://gateway.helicone.ai/v1beta/openai/v1',
        default_headers={'Helicone-Target-Provider': 'GOOGLE'},
    )
    with pytest.raises(openai.APIStatusError):
        await base._create_with_retry(google_via_helicone, {'model': 'gemini-3.6-flash', 'messages': [], 'max_tokens': 32000})
    assert calls == 1


@pytest.mark.asyncio
async def test_openrouter_402_clamp_not_overwritten_by_task_accounting(monkeypatch):
    class _Limiter:
        def slot(self, *_args, **_kwargs):
            class _Slot:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_exc):
                    return False
            return _Slot()

    seen: list[int] = []

    async def create(**params):
        seen.append(params['max_tokens'])
        if len(seen) == 1:
            raise _openai_status_error(
                402,
                'This request requires more credits, or fewer max_tokens. '
                'You requested up to 32000 tokens, but can only afford 5104.',
                url='https://openrouter.ai/api/v1/chat/completions',
            )
        return NS(
            choices=[NS(message=NS(content='clamped ok', tool_calls=[], reasoning_content=None), finish_reason='stop')],
            usage=NS(prompt_tokens=10, completion_tokens=5),
        )

    client = NS(chat=NS(completions=NS(create=create)), base_url='https://openrouter.ai/api/v1')
    monkeypatch.setattr(base, '_get_or_create_client', lambda *_a, **_k: client)
    monkeypatch.setattr(base, 'assert_key_destination_allowed', lambda *_a, **_k: None)
    from cognitrix.config import settings
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: False)

    llm = LLM(provider='openrouter', model='anthropic/claude-sonnet-5-5', api_key='sk-or', max_tokens=32000)
    ledger = BudgetLedger(TaskBudget(max_llm_calls=4, max_retries=2, max_tokens=200_000))

    async with task_accounting_scope(ledger, actor_key='system', limiter=_Limiter()):
        reply = await llm([{'role': 'user', 'content': 'hi'}])

    assert reply.error is None
    assert reply.llm_response == 'clamped ok'
    expected_clamped = int(5104 * base._OPENROUTER_CLAMP_SAFETY_RATIO)
    assert seen == [32000, expected_clamped]

    # When task accounting has a stricter remaining token budget than the OpenRouter clamp,
    # the stricter accounting budget still wins (min(retry_output_tokens, credit_token_cap)).
    seen_strict: list[int] = []

    async def create_strict(**params):
        seen_strict.append(params['max_tokens'])
        if len(seen_strict) == 1:
            raise _openai_status_error(
                402,
                'This request requires more credits, or fewer max_tokens. '
                'You requested up to 10000 tokens, but can only afford 5104.',
                url='https://openrouter.ai/api/v1/chat/completions',
            )
        return NS(
            choices=[NS(message=NS(content='strict ok', tool_calls=[], reasoning_content=None), finish_reason='stop')],
            usage=NS(prompt_tokens=10, completion_tokens=5),
        )

    strict_client = NS(chat=NS(completions=NS(create=create_strict)), base_url='https://openrouter.ai/api/v1')
    monkeypatch.setattr(base, '_get_or_create_client', lambda *_a, **_k: strict_client)
    strict_llm = LLM(provider='openrouter', model='anthropic/claude-sonnet-5-5', api_key='sk-or', max_tokens=10_000)
    # 12_000 total budget -> attempt 1 consumes ~10_001 conservative tokens, leaving < 2_000 for attempt 2.
    strict_ledger = BudgetLedger(TaskBudget(max_llm_calls=4, max_retries=2, max_tokens=12_000))
    async with task_accounting_scope(strict_ledger, actor_key='system', limiter=_Limiter()):
        strict_reply = await strict_llm([{'role': 'user', 'content': 'hi'}])

    assert strict_reply.error is None
    assert strict_reply.llm_response == 'strict ok'
    assert seen_strict[0] == 10_000
    assert 0 < seen_strict[1] < expected_clamped


# --- 6. H1 & M1 audit regressions: Gemini 429 RPM & HTTP 403 scoping ---------

@pytest.mark.asyncio
async def test_gemini_per_minute_429_is_rate_not_billing_and_retries_per_model(monkeypatch):
    gemini_msg = (
        'You exceeded your current quota, please check your plan and billing details. '
        'For more information on this error, head to: https://ai.google.dev/gemini-api/docs/rate-limits. '
        '* Quota exceeded for metric: generativelanguage.googleapis.com/generate_content_free_tier_requests, '
        'limit: 15, model: gemini-2.5-pro (requests per minute). Please retry in 12s.'
    )
    gemini_429 = _openai_status_error(
        429,
        f'Error code: 429 - {gemini_msg}',
        body=[{'error': {'code': 429, 'message': gemini_msg, 'status': 'RESOURCE_EXHAUSTED'}}],
        url='https://generativelanguage.googleapis.com/v1beta/openai/v1/chat/completions',
    )
    assert backup.is_billing_or_quota_error(gemini_429) is False
    assert backup.failure_reason(gemini_429) == backup.RATE
    assert backup.failure_reason(f'Response error: {base._error_text(gemini_429)}') == backup.RATE

    # Generic quota text on 429 without a structured billing code or mentioning per-day/RESOURCE_EXHAUSTED -> RATE.
    generic_429 = _openai_status_error(
        429,
        'Error code: 429 - You exceeded your current quota, please check your plan and billing details.',
        body={'error': {'message': 'You exceeded your current quota, please check your plan and billing details.'}},
    )
    assert backup.is_billing_or_quota_error(generic_429) is False
    assert backup.failure_reason(generic_429) == backup.RATE
    assert backup.failure_reason('Quota exceeded for metric requests per day (RESOURCE_EXHAUSTED)') == backup.RATE

    # Structured billing code on 429 (OpenAI insufficient_quota) STILL classifies as CREDIT.
    openai_quota_429 = _openai_status_error(
        429,
        "Error code: 429 - {'error': {'code': 'insufficient_quota', 'message': 'You exceeded your current quota, please check your plan and billing details.'}}",
        body={'error': {'code': 'insufficient_quota', 'type': 'insufficient_quota',
                        'message': 'You exceeded your current quota, please check your plan and billing details.'}},
    )
    assert backup.is_billing_or_quota_error(openai_quota_429) is True
    assert backup.failure_reason(openai_quota_429) == backup.CREDIT
    assert backup.failure_reason(f'Response error: {base._error_text(openai_quota_429)}') == backup.CREDIT

    # Gemini per-minute 429 is retried normally by _create_with_retry (NOT fail-fast).
    sleeps: list[float] = []
    calls = 0

    async def fake_sleep(delay):
        sleeps.append(delay)

    async def create(**_params):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise gemini_429
        return 'gemini-ok'

    monkeypatch.setattr(base.asyncio, 'sleep', fake_sleep)
    client = NS(chat=NS(completions=NS(create=create)), base_url='https://generativelanguage.googleapis.com/v1beta/openai/v1')
    assert await base._create_with_retry(client, {'model': 'gemini-2.5-pro', 'messages': []}) == 'gemini-ok'
    assert calls == 2 and len(sleeps) == 1

    # Marking the rate-limited Gemini model down cools down ONLY that model, not other models on the same Google key.
    pro = LLM(provider='google', model='gemini-2.5-pro', api_key='sk-google-shared')
    flash = LLM(provider='google', model='gemini-2.5-flash', api_key='sk-google-shared')
    backup.mark_down(pro, backup.failure_reason(gemini_429))
    assert backup.known_down(pro) == backup.RATE
    assert backup.known_down(flash) == ''


def test_401_is_key_wide_while_403_permission_denied_and_text_auth_are_per_model():
    primary = LLM(provider='google', model='gemini-disabled', api_key='sk-shared')
    sibling = LLM(provider='google', model='gemini-2.5-flash', api_key='sk-shared')
    other_key = LLM(provider='google', model='gemini-disabled', api_key='sk-other')

    # HTTP 403 PERMISSION_DENIED cools down ONLY the failing model, leaving sibling models on the same key usable.
    err_403 = _openai_status_error(
        403,
        'Error code: 403 - PERMISSION_DENIED: model gemini-disabled is not enabled for this project',
        body={'error': {'code': 403, 'status': 'PERMISSION_DENIED', 'message': 'model disabled'}},
    )
    reason_403 = backup.failure_reason(err_403)
    assert reason_403 == backup.PERMISSION
    assert backup.failure_reason(f'Response error: {base._error_text(err_403)}') == backup.PERMISSION
    backup.mark_down(primary, reason_403)
    assert backup.known_down(primary) == backup.PERMISSION
    assert backup.known_down(sibling) == ''

    # Text-only auth/permission match (no HTTP 401) also stays per-model.
    backup.reset()
    text_reason = backup.failure_reason('PERMISSION_DENIED: caller lacks permission for this model')
    assert text_reason == backup.PERMISSION
    backup.mark_down(primary, text_reason)
    assert backup.known_down(primary) == backup.PERMISSION
    assert backup.known_down(sibling) == ''

    # HTTP 401 cools down the entire key across sibling models, while a different key stays unaffected.
    backup.reset()
    err_401 = _openai_status_error(
        401,
        'Incorrect API key provided',
        body={'error': {'code': 'invalid_api_key', 'message': 'Incorrect API key provided'}},
    )
    assert backup.failure_reason(err_401) == backup.KEY
    assert backup.failure_reason(f'Response error: {base._error_text(err_401)}') == backup.KEY
    backup.mark_down(primary, backup.failure_reason(err_401))
    assert backup.known_down(primary) == backup.KEY
    assert backup.known_down(sibling) == backup.KEY
    assert backup.known_down(other_key) == ''
