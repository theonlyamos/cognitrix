"""OpenAI prompt_cache_key derivation, scoping, length bounds, and provider gating."""
from __future__ import annotations

import re
import types

import pytest

from cognitrix import usage
from cognitrix.config import settings
from cognitrix.providers import anthropic_native, base, chatgpt_plan
from cognitrix.providers.base import (
    LLM,
    LLMManager,
    _apply_provider_param_rules,
    _is_official_openai_api,
    prompt_cache_key_for,
)
from cognitrix.sessions.base import live_session
from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context

TOOLS = [{
    'type': 'function',
    'function': {
        'name': 'get_weather',
        'description': 'Weather lookup',
        'parameters': {'type': 'object', 'properties': {'city': {'type': 'string'}}},
    },
}]

_KEY_PATTERN = re.compile(r'^cognitrix:[as]:[0-9a-f]{32}$')


@pytest.fixture(autouse=True)
def _clean_context():
    owner_tok = usage._owner.set(None)
    session_tok = live_session.set(None)
    ctx_tok = set_execution_context(ToolExecutionContext())
    try:
        yield
    finally:
        reset_execution_context(ctx_tok)
        live_session.reset(session_tok)
        usage._owner.reset(owner_tok)


def _stub_openai_transport(monkeypatch, *, helicone: bool = False):
    """Capture params sent to Chat Completions and Responses API without network calls."""
    captured: list[tuple[str, dict]] = []

    async def fake_non_stream(_client, params):
        captured.append(('chat_completions', dict(params)))
        return 'ok'

    def fake_stream(_client, params):
        captured.append(('chat_completions_stream', dict(params)))

        async def _gen():
            yield 'ok'

        return _gen()

    async def fake_responses_respond(_llm, params, client=None):
        captured.append(('responses' if client is not None else 'chatgpt_plan', dict(params)))
        return 'ok'

    def fake_responses_stream(_llm, params, client=None):
        captured.append(('responses_stream' if client is not None else 'chatgpt_plan_stream', dict(params)))

        async def _gen():
            yield 'ok'

        return _gen()

    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, name: helicone if name == 'helicone' else False)
    if helicone:
        monkeypatch.setattr(type(settings), 'get_api_key', lambda self, name: 'hel-key' if name == 'helicone' else '')
    monkeypatch.setattr(base, 'assert_key_destination_allowed', lambda *a, **k: None)
    monkeypatch.setattr(base, '_get_or_create_client', lambda *a, **k: object())
    monkeypatch.setattr(LLMManager, '_handle_non_streaming_response', staticmethod(fake_non_stream))
    monkeypatch.setattr(LLMManager, '_handle_streaming_response', staticmethod(fake_stream))
    monkeypatch.setattr(chatgpt_plan, 'respond', fake_responses_respond)
    monkeypatch.setattr(chatgpt_plan, 'stream', fake_responses_stream)
    return captured


def _openai_llm(model: str = 'gpt-5.4', base_url: str = 'https://api.openai.com/v1', **extra) -> LLM:
    return LLM(provider='openai', model=model, api_key='sk-test', base_url=base_url, **extra)


# --- key derivation, stability, bounds & PII safety ----------------------------


def test_key_is_deterministic_bounded_and_hides_pii():
    email = 'alice.smith+billing@sensitive-company.example.com'
    long_agent = 'agent-' + ('x' * 300)
    token = usage.set_owner(email, long_agent)
    try:
        llm = _openai_llm()
        k1 = prompt_cache_key_for(llm)
        k2 = prompt_cache_key_for(_openai_llm(model='gpt-6.1-sol'))
    finally:
        usage.reset_owner(token)

    assert k1 is not None
    assert k1 == k2
    assert len(k1) <= 64
    assert _KEY_PATTERN.match(k1)
    assert 'alice' not in k1
    assert 'sensitive-company' not in k1
    assert 'xxxx' not in k1


def test_key_scoping_across_sessions_agents_and_owners():
    llm = _openai_llm()

    # Two chats for the same owner + agent share the same cache shard key.
    owner_tok = usage.set_owner('user-1', 'agent-coder')
    try:
        s1_tok = live_session.set(types.SimpleNamespace(id='sess-1', agent_id='agent-coder', user_id='user-1'))
        key_chat1 = prompt_cache_key_for(llm)
        live_session.reset(s1_tok)

        s2_tok = live_session.set(types.SimpleNamespace(id='sess-2', agent_id='agent-coder', user_id='user-1'))
        key_chat2 = prompt_cache_key_for(llm)
        live_session.reset(s2_tok)
    finally:
        usage.reset_owner(owner_tok)

    assert key_chat1 is not None and key_chat1 == key_chat2

    # Different agent for the same user gets a different key.
    other_agent_tok = usage.set_owner('user-1', 'agent-reviewer')
    try:
        key_other_agent = prompt_cache_key_for(llm)
    finally:
        usage.reset_owner(other_agent_tok)
    assert key_other_agent is not None and key_other_agent != key_chat1

    # Different user for the same agent gets a different key (tenant isolation).
    other_user_tok = usage.set_owner('user-2', 'agent-coder')
    try:
        key_other_user = prompt_cache_key_for(llm)
    finally:
        usage.reset_owner(other_user_tok)
    assert key_other_user is not None and key_other_user != key_chat1


def test_falls_back_to_live_session_and_execution_context():
    llm = _openai_llm()

    # Local CLI turn with no usage owner: live_session supplies agent_id.
    tok = live_session.set(types.SimpleNamespace(id='sess-cli', agent_id='agent-cli', user_id=None))
    try:
        key_agent = prompt_cache_key_for(llm)
    finally:
        live_session.reset(tok)
    assert key_agent is not None and key_agent.startswith('cognitrix:a:') and len(key_agent) <= 64

    # Session without agent_id falls back to session scope.
    tok = live_session.set(types.SimpleNamespace(id='sess-only', agent_id=None, user_id='user-1'))
    try:
        key_sess = prompt_cache_key_for(llm)
    finally:
        live_session.reset(tok)
    assert key_sess is not None and key_sess.startswith('cognitrix:s:') and len(key_sess) <= 64

    # Same raw id string under agent scope vs session scope must not collide.
    tok_a = live_session.set(types.SimpleNamespace(id='other', agent_id='same-id', user_id=''))
    try:
        same_as_agent = prompt_cache_key_for(llm)
    finally:
        live_session.reset(tok_a)
    tok_s = live_session.set(types.SimpleNamespace(id='same-id', agent_id=None, user_id=''))
    try:
        same_as_session = prompt_cache_key_for(llm)
    finally:
        live_session.reset(tok_s)
    assert same_as_agent != same_as_session

    # Execution context fallback when neither usage owner nor live_session is set.
    ctx_tok = set_execution_context(ToolExecutionContext(user_id='u9', agent_id='a9', session_id='s9'))
    try:
        key_ctx = prompt_cache_key_for(llm)
    finally:
        reset_execution_context(ctx_tok)
    assert key_ctx is not None and key_ctx.startswith('cognitrix:a:')


def test_omitted_without_stable_agent_or_session_context():
    llm = _openai_llm()
    assert prompt_cache_key_for(llm) is None

    # Owner with user_id only (no agent_id, no session_id) does not invent a key.
    tok = usage.set_owner('user-only', None)
    try:
        assert prompt_cache_key_for(llm) is None
    finally:
        usage.reset_owner(tok)


# --- OpenAI Chat Completions & Responses API end-to-end ------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize('stream', [False, True])
async def test_openai_chat_completions_receives_prompt_cache_key(monkeypatch, stream):
    captured = _stub_openai_transport(monkeypatch)
    tok = usage.set_owner('user-1', 'agent-1')
    try:
        llm = _openai_llm(model='gpt-5.4')
        expected = prompt_cache_key_for(llm)
        result = await LLMManager.generate_response(llm, [{'role': 'user', 'content': 'hi'}], stream=stream)
        if stream:
            _ = [chunk async for chunk in result]
    finally:
        usage.reset_owner(tok)

    assert len(captured) == 1
    route, params = captured[0]
    assert route == ('chat_completions_stream' if stream else 'chat_completions')
    assert params['prompt_cache_key'] == expected
    assert len(params['prompt_cache_key']) <= 64


@pytest.mark.asyncio
@pytest.mark.parametrize('stream', [False, True])
async def test_openai_responses_api_key_receives_prompt_cache_key(monkeypatch, stream):
    captured = _stub_openai_transport(monkeypatch)
    tok = usage.set_owner('user-1', 'agent-1')
    try:
        llm = _openai_llm(model='gpt-6.1-sol')
        expected = prompt_cache_key_for(llm)
        result = await LLMManager.generate_response(
            llm, [{'role': 'user', 'content': 'check weather'}], stream=stream, tools=TOOLS,
        )
        if stream:
            _ = [chunk async for chunk in result]
    finally:
        usage.reset_owner(tok)

    assert len(captured) == 1
    route, params = captured[0]
    assert route == ('responses_stream' if stream else 'responses')
    assert params['prompt_cache_key'] == expected
    assert len(params['prompt_cache_key']) <= 64


@pytest.mark.asyncio
async def test_chat_completions_and_responses_share_identical_key(monkeypatch):
    captured = _stub_openai_transport(monkeypatch)
    tok = usage.set_owner('user-1', 'agent-1')
    try:
        # Without tools gpt-6.1-sol uses Chat Completions; with tools it uses Responses API.
        llm = _openai_llm(model='gpt-6.1-sol')
        await LLMManager.generate_response(llm, [{'role': 'user', 'content': 'hi'}], stream=False)
        await LLMManager.generate_response(llm, [{'role': 'user', 'content': 'hi'}], stream=False, tools=TOOLS)
    finally:
        usage.reset_owner(tok)

    assert [r for r, _ in captured] == ['chat_completions', 'responses']
    assert captured[0][1]['prompt_cache_key'] == captured[1][1]['prompt_cache_key']


@pytest.mark.asyncio
async def test_no_context_omits_prompt_cache_key_on_both_openai_routes(monkeypatch):
    captured = _stub_openai_transport(monkeypatch)
    await LLMManager.generate_response(_openai_llm(model='gpt-5.4'), [{'role': 'user', 'content': 'hi'}])
    await LLMManager.generate_response(
        _openai_llm(model='gpt-6.1-sol'), [{'role': 'user', 'content': 'hi'}], tools=TOOLS,
    )
    assert [r for r, _ in captured] == ['chat_completions', 'responses']
    assert 'prompt_cache_key' not in captured[0][1]
    assert 'prompt_cache_key' not in captured[1][1]


@pytest.mark.asyncio
async def test_openai_through_helicone_still_sets_prompt_cache_key(monkeypatch):
    captured = _stub_openai_transport(monkeypatch, helicone=True)
    tok = usage.set_owner('user-1', 'agent-1')
    try:
        llm = _openai_llm(model='gpt-5.4')
        expected = prompt_cache_key_for(llm)
        await LLMManager.generate_response(llm, [{'role': 'user', 'content': 'hi'}])
    finally:
        usage.reset_owner(tok)
    assert expected is not None
    assert captured[0][1]['prompt_cache_key'] == expected


# --- ChatGPT plan route safety -------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('tools', [None, TOOLS])
async def test_chatgpt_plan_route_never_sends_prompt_cache_key(monkeypatch, stream, tools):
    captured = _stub_openai_transport(monkeypatch)
    owner_tok = usage.set_owner('user-1', 'agent-1')
    sess_tok = live_session.set(types.SimpleNamespace(id='sess-1', agent_id='agent-1', user_id='user-1'))
    try:
        llm = LLM(provider='chatgpt', model='gpt-6.1-sol')
        assert prompt_cache_key_for(llm) is None
        built = chatgpt_plan.build_params(llm, [{'role': 'user', 'content': 'hi'}], tools, 'high')
        assert 'prompt_cache_key' not in built

        result = await LLMManager.generate_response(
            llm, [{'role': 'user', 'content': 'hi'}], stream=stream, tools=tools,
        )
        if stream:
            _ = [chunk async for chunk in result]
    finally:
        live_session.reset(sess_tok)
        usage.reset_owner(owner_tok)

    assert len(captured) == 1
    route, params = captured[0]
    assert route == ('chatgpt_plan_stream' if stream else 'chatgpt_plan')
    assert 'prompt_cache_key' not in params


# --- official OpenAI URL gating ------------------------------------------------


@pytest.mark.parametrize('url', [
    'https://api.openai.com/v1',
    'https://api.openai.com/v1/',
    'HTTPS://API.OPENAI.COM/v1/',
    'https://api.openai.com:443/v1',
    'https://us.api.openai.com/v1',
    'https://eu.api.openai.com/v1',
])
def test_official_openai_urls_are_accepted(url):
    tok = usage.set_owner('user-1', 'agent-1')
    try:
        llm = _openai_llm(base_url=url)
        assert _is_official_openai_api(llm)
        assert prompt_cache_key_for(llm) is not None
    finally:
        usage.reset_owner(tok)


@pytest.mark.asyncio
@pytest.mark.parametrize('custom_url', [
    'http://localhost:1234/v1',
    'https://proxy.example.com/v1',
    'https://my-resource.openai.azure.com/openai/v1',
    'https://openrouter.ai/api/v1',
    'https://api.openai.com.evil.com/v1',
    'https://evilapi.openai.com/v1',
    'http://api.openai.com/v1',
    'https://api.openai.com:8443/v1',
    'https://api.openai.com/v2',
    'https://api.openai.com/v1?x=1',
    'https://user@api.openai.com/v1',
])
async def test_custom_non_openai_base_urls_never_get_prompt_cache_key(monkeypatch, custom_url):
    captured = _stub_openai_transport(monkeypatch)
    tok = usage.set_owner('user-1', 'agent-1')
    try:
        llm = _openai_llm(model='gpt-6.1-sol', base_url=custom_url)
        assert not _is_official_openai_api(llm)
        assert prompt_cache_key_for(llm) is None
        await LLMManager.generate_response(llm, [{'role': 'user', 'content': 'hi'}], tools=TOOLS)
    finally:
        usage.reset_owner(tok)

    assert len(captured) == 1
    route, params = captured[0]
    assert route == 'chat_completions'
    assert 'prompt_cache_key' not in params


# --- non-OpenAI providers gating -----------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize('provider,model,base_url', [
    ('anthropic', 'claude-sonnet-4-6', 'https://api.anthropic.com/v1/'),
    ('vertex', 'gemini-2.5-pro', 'https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/us-central1/endpoints/openapi'),
    ('bedrock', 'amazon.ergo-1.0', 'https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1'),
    ('groq', 'llama-3.3-70b-versatile', 'https://api.groq.com/openai/v1'),
    ('cerebras', 'llama-3.3-70b', 'https://api.cerebras.ai/v1'),
    ('ollama', 'llama3.2', 'http://localhost:11434/v1'),
    ('openrouter', 'openai/gpt-5.4', 'https://openrouter.ai/api/v1'),
    ('google', 'gemini-2.5-pro', 'https://generativelanguage.googleapis.com/v1beta/openai/v1'),
])
async def test_non_openai_providers_never_receive_prompt_cache_key(monkeypatch, provider, model, base_url):
    captured = _stub_openai_transport(monkeypatch)
    # Disable anthropic native path so Anthropic's OpenAI-compat completion_params is also checked directly.
    monkeypatch.setattr(anthropic_native, 'can_handle', lambda *a, **k: False)
    if provider == 'vertex':
        from cognitrix.providers import vertex

        monkeypatch.setattr(vertex, 'VertexClient', lambda **k: object())

    tok = usage.set_owner('user-1', 'agent-1')
    try:
        llm = LLM.model_construct(
            id='llm-1',
            provider=provider,
            model=model,
            api_key='test-key',
            base_url=base_url,
            temperature=0.4,
            max_tokens=8192,
            context_window=0,
            is_multimodal=True,
            supports_tool_use=True,
            extra_headers={},
            extra_body={},
            response_format=None,
            reasoning_effort='',
            fast_mode=False,
            backup_provider='',
            backup_model='',
            side_for='',
            harness_mode='',
        )
        assert prompt_cache_key_for(llm) is None
        out = _apply_provider_param_rules(llm, {'model': model, 'messages': [], 'max_tokens': 1024, 'temperature': 0.4})
        assert 'prompt_cache_key' not in out

        await LLMManager.generate_response(llm, [{'role': 'user', 'content': 'hi'}], tools=TOOLS)
    finally:
        usage.reset_owner(tok)

    assert len(captured) == 1
    assert 'prompt_cache_key' not in captured[0][1]


# --- explicit extra_body overrides & opt-outs ----------------------------------


@pytest.mark.asyncio
async def test_extra_body_override_and_opt_out_are_respected(monkeypatch):
    captured = _stub_openai_transport(monkeypatch)
    tok = usage.set_owner('user-1', 'agent-1')
    try:
        # Chat Completions: explicit extra_body key is not duplicated at top level.
        await LLMManager.generate_response(
            _openai_llm(model='gpt-5.4', extra_body={'prompt_cache_key': 'custom-key'}),
            [{'role': 'user', 'content': 'hi'}],
        )
        # Chat Completions: explicit None opts out.
        await LLMManager.generate_response(
            _openai_llm(model='gpt-5.4', extra_body={'prompt_cache_key': None}),
            [{'role': 'user', 'content': 'hi'}],
        )
        # Chat Completions: unrelated extra_body (e.g. retention) still gets auto key.
        await LLMManager.generate_response(
            _openai_llm(model='gpt-5.4', extra_body={'prompt_cache_retention': '24h'}),
            [{'role': 'user', 'content': 'hi'}],
        )
        # Responses API: explicit valid key forwarded, opt-out respected, oversized dropped.
        await LLMManager.generate_response(
            _openai_llm(model='gpt-6.1-sol', extra_body={'prompt_cache_key': 'custom-resp-key'}),
            [{'role': 'user', 'content': 'hi'}],
            tools=TOOLS,
        )
        await LLMManager.generate_response(
            _openai_llm(model='gpt-6.1-sol', extra_body={'prompt_cache_key': ''}),
            [{'role': 'user', 'content': 'hi'}],
            tools=TOOLS,
        )
        await LLMManager.generate_response(
            _openai_llm(model='gpt-6.1-sol', extra_body={'prompt_cache_key': 'k' * 65}),
            [{'role': 'user', 'content': 'hi'}],
            tools=TOOLS,
        )
    finally:
        usage.reset_owner(tok)

    assert 'prompt_cache_key' not in captured[0][1]
    assert captured[0][1]['extra_body'] == {'prompt_cache_key': 'custom-key'}
    assert 'prompt_cache_key' not in captured[1][1]
    assert 'extra_body' not in captured[1][1]
    assert captured[2][1]['prompt_cache_key'].startswith('cognitrix:a:')
    assert captured[3][1]['prompt_cache_key'] == 'custom-resp-key'
    assert 'prompt_cache_key' not in captured[4][1]
    assert 'prompt_cache_key' not in captured[5][1]


@pytest.mark.parametrize('malformed_url', [
    'https://api.openai.com:99999/v1',
    'https://api.openai.com:abc/v1',
    'https://[::1/v1',
    'https://api.openai.com]/v1',
])
def test_malformed_openai_base_urls_return_false_without_raising(malformed_url):
    tok = usage.set_owner('user-1', 'agent-1')
    try:
        llm = _openai_llm(model='gpt-6.1-sol', base_url=malformed_url)
        assert _is_official_openai_api(llm) is False
        assert base._wants_responses_api(llm) is False
        assert prompt_cache_key_for(llm) is None
    finally:
        usage.reset_owner(tok)


@pytest.mark.asyncio
async def test_chat_completions_extra_body_prompt_cache_key_sanitized_without_mutating_llm(monkeypatch):
    captured = _stub_openai_transport(monkeypatch)
    tok = usage.set_owner('user-1', 'agent-1')
    try:
        cases = [
            {'prompt_cache_key': None},
            {'prompt_cache_key': ''},
            {'prompt_cache_key': '   '},
            {'prompt_cache_key': 12345},
            {'prompt_cache_key': 'k' * 65},
            {'prompt_cache_key': None, 'prompt_cache_retention': '24h'},
            {'prompt_cache_key': '', 'prompt_cache_retention': '24h'},
            {'prompt_cache_key': 'k' * 65, 'prompt_cache_retention': '24h'},
            {'prompt_cache_key': '  trimmed-key  ', 'prompt_cache_retention': '24h'},
        ]
        originals = [dict(c) for c in cases]
        llms = [_openai_llm(model='gpt-5.4', extra_body=c) for c in cases]
        for llm in llms:
            await LLMManager.generate_response(llm, [{'role': 'user', 'content': 'hi'}])
    finally:
        usage.reset_owner(tok)

    # Never mutates llm.extra_body.
    for llm, original in zip(llms, originals, strict=True):
        assert llm.extra_body == original

    # Pure opt-out / invalid / oversized cases: neither top-level prompt_cache_key nor extra_body serialized.
    for idx in range(5):
        params = captured[idx][1]
        assert 'prompt_cache_key' not in params
        assert 'extra_body' not in params

    # Mixed opt-out / invalid / oversized with other extra_body keys: invalid prompt_cache_key stripped, others kept.
    for idx in (5, 6, 7):
        params = captured[idx][1]
        assert 'prompt_cache_key' not in params
        assert params['extra_body'] == {'prompt_cache_retention': '24h'}
        assert 'prompt_cache_key' not in params['extra_body']

    # Valid string trimmed in shallow copy; no top-level duplicate.
    assert 'prompt_cache_key' not in captured[8][1]
    assert captured[8][1]['extra_body'] == {
        'prompt_cache_key': 'trimmed-key',
        'prompt_cache_retention': '24h',
    }


def test_agentless_side_call_does_not_inherit_outer_live_session_or_execution_context():
    llm = _openai_llm()

    # Outer turn sets both live_session and execution context.
    sess_tok = live_session.set(types.SimpleNamespace(id='sess-outer', agent_id='agent-outer', user_id='user-1'))
    ctx_tok = set_execution_context(ToolExecutionContext(user_id='user-1', agent_id='agent-outer', session_id='sess-outer'))
    try:
        # Sanity check: with owner=None, fallback to live_session works.
        assert prompt_cache_key_for(llm) is not None

        # Explicit agent-less side call must NOT inherit outer live_session or execution context.
        side_tok = usage.set_owner('user-1', None)
        try:
            assert prompt_cache_key_for(llm) is None
        finally:
            usage.reset_owner(side_tok)
    finally:
        reset_execution_context(ctx_tok)
        live_session.reset(sess_tok)

    # Also holds when outer live_session is a public-link session.
    pub_tok = live_session.set(
        types.SimpleNamespace(id='pub-sess', agent_id='agent-1', user_id='owner-1', public_link_id='link-1'),
    )
    try:
        side_tok = usage.set_owner('owner-1', None)
        try:
            assert prompt_cache_key_for(llm) is None
        finally:
            usage.reset_owner(side_tok)
    finally:
        live_session.reset(pub_tok)


def test_public_link_sessions_shard_by_visitor_session_not_shared_agent():
    llm = _openai_llm()
    owner_tok = usage.set_owner('owner-1', 'agent-1')
    try:
        # Owner's own private chat uses agent shard.
        priv_tok = live_session.set(
            types.SimpleNamespace(id='priv-1', agent_id='agent-1', user_id='owner-1', public_link_id=None),
        )
        key_owner = prompt_cache_key_for(llm)
        live_session.reset(priv_tok)

        # Two independent public-link visitors get distinct session-scoped shards.
        v1_tok = live_session.set(
            types.SimpleNamespace(id='visitor-1', agent_id='agent-1', user_id='owner-1', public_link_id='link-1'),
        )
        key_v1_a = prompt_cache_key_for(llm)
        key_v1_b = prompt_cache_key_for(llm)
        live_session.reset(v1_tok)

        v2_tok = live_session.set(
            types.SimpleNamespace(id='visitor-2', agent_id='agent-1', user_id='owner-1', public_link_id='link-1'),
        )
        key_v2 = prompt_cache_key_for(llm)
        live_session.reset(v2_tok)

        # Unsaved public-link session without an id omits key instead of sharing owner's agent shard.
        unsaved_tok = live_session.set(
            types.SimpleNamespace(id=None, agent_id='agent-1', user_id='owner-1', public_link_id='link-1'),
        )
        key_unsaved = prompt_cache_key_for(llm)
        live_session.reset(unsaved_tok)
    finally:
        usage.reset_owner(owner_tok)

    assert key_owner is not None and key_owner.startswith('cognitrix:a:')
    assert key_v1_a is not None and _KEY_PATTERN.match(key_v1_a) and key_v1_a.startswith('cognitrix:s:')
    assert key_v1_a == key_v1_b
    assert key_v2 is not None and _KEY_PATTERN.match(key_v2) and key_v2.startswith('cognitrix:s:')
    assert key_v1_a != key_v2
    assert key_v1_a != key_owner
    assert key_v2 != key_owner
    assert key_unsaved is None

    # Public-link fallback when usage.current_owner() is None also shards by session id.
    v1_tok = live_session.set(
        types.SimpleNamespace(id='visitor-1', agent_id='agent-1', user_id='owner-1', public_link_id='link-1'),
    )
    try:
        key_v1_no_owner = prompt_cache_key_for(llm)
    finally:
        live_session.reset(v1_tok)
    assert key_v1_no_owner == key_v1_a
