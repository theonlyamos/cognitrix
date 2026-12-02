"""Amazon Bedrock provider and Amazon Ergo model rules."""
from types import SimpleNamespace

import openai
import pytest

BEDROCK_KEY = 'ABSK-test-bedrock-key-123456'


@pytest.fixture
def bedrock_key(monkeypatch):
    monkeypatch.setenv('BEDROCK_API_KEY', BEDROCK_KEY)
    monkeypatch.delenv('BEDROCK_BASE_URL', raising=False)
    monkeypatch.delenv('COGNITRIX_TRUSTED_BASE_URLS', raising=False)
    return BEDROCK_KEY


class _Completions:
    def __init__(self, error=None):
        self.calls: list[dict] = []
        self.error = error

    async def create(self, **params):
        self.calls.append(params)
        if self.error is not None:
            raise self.error
        message = SimpleNamespace(content='OK', tool_calls=None, reasoning_content=None)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason='stop')],
            usage=SimpleNamespace(prompt_tokens=3, completion_tokens=1, prompt_tokens_details=None),
        )


def _fake_client(monkeypatch, error=None):
    from cognitrix.providers import base

    completions = _Completions(error)
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    seen: dict = {}

    def make(base_url, api_key, headers=None):
        seen.update(base_url=base_url, api_key=api_key)
        return client

    monkeypatch.setattr(base, '_get_or_create_client', make)
    return completions, seen


def test_ergo_names_are_recognised():
    from cognitrix.providers.base import is_ergo_model

    for name in ('global.amazon.ergo-1.0', 'us.amazon.ergo-1.0', 'amazon.ergo-1.0', 'amazon/ergo-1.0'):
        assert is_ergo_model(name), name
    for name in ('gpt-6.2-sol', 'ergonomic-7b', 'claude-sonnet-5-5', ''):
        assert not is_ergo_model(name), name


def test_bedrock_resolves_to_the_openai_compatible_endpoint(bedrock_key):
    from cognitrix.providers.base import BEDROCK_DEFAULT_BASE_URL, LLM

    llm = LLM(provider='bedrock')
    assert llm.base_url == BEDROCK_DEFAULT_BASE_URL
    assert llm.base_url.endswith('/openai/v1')
    assert llm.api_key == bedrock_key
    assert llm.model == 'global.amazon.ergo-1.0'


def test_bedrock_key_is_not_sent_to_a_foreign_address(bedrock_key):
    from cognitrix.providers.base import LLM, ProviderKeyDestinationError

    with pytest.raises(ProviderKeyDestinationError):
        LLM(provider='bedrock', base_url='http://attacker.example/v1', model='global.amazon.ergo-1.0')


def test_another_region_set_in_settings_is_trusted(bedrock_key, monkeypatch):
    from cognitrix.providers.base import LLM

    west = 'https://bedrock-runtime.us-west-2.amazonaws.com/openai/v1'
    monkeypatch.setenv('BEDROCK_BASE_URL', west)
    llm = LLM(provider='bedrock', model='us.amazon.ergo-1.0')
    assert llm.base_url == west and llm.api_key == bedrock_key


def test_ergo_limits_wherever_it_is_served(bedrock_key):
    from cognitrix.providers.base import LARGE_MAX_TOKENS, LLM, output_token_limit, sees_images

    for llm in (LLM(provider='bedrock', model='global.amazon.ergo-1.0'),
                LLM(provider='openrouter', model='amazon/ergo-1.0', api_key='or-key')):
        assert llm.get_context_window() == 1_000_000
        assert output_token_limit(llm) == LARGE_MAX_TOKENS
        assert not sees_images(llm)


def test_ergo_gets_no_images(bedrock_key):
    from cognitrix.providers.base import LLM, LLMManager

    llm = LLM(provider='bedrock', model='global.amazon.ergo-1.0')
    out = LLMManager.format_query(llm, [
        {'role': 'user', 'type': 'screenshot', 'content': 'data:image/png;base64,AAAA'},
        {'role': 'user', 'type': 'text', 'content': 'hi'},
    ])
    assert 'image_url' not in str(out)


@pytest.mark.asyncio
async def test_bedrock_request_shape_and_ergo_effort(bedrock_key, monkeypatch):
    from cognitrix.providers import base

    completions, seen = _fake_client(monkeypatch)
    llm = base.LLM(provider='bedrock', model='global.amazon.ergo-1.0', reasoning_effort='none')
    result = await base.LLMManager.generate_response(llm, [{'role': 'user', 'content': 'hi'}])
    assert not result.error, result.error
    params = completions.calls[0]
    assert seen['base_url'] == base.BEDROCK_DEFAULT_BASE_URL  # never through Helicone
    assert 'max_tokens' not in params and params['max_completion_tokens'] == base.LARGE_MAX_TOKENS
    # Ergo can't stop reasoning: 'none' becomes its lightest level.
    assert params['reasoning_effort'] == 'low'


@pytest.mark.asyncio
async def test_ergo_keeps_high_effort(bedrock_key, monkeypatch):
    from cognitrix.providers import base

    completions, _ = _fake_client(monkeypatch)
    llm = base.LLM(provider='bedrock', model='global.amazon.ergo-1.0', reasoning_effort='xhigh')
    await base.LLMManager.generate_response(llm, [{'role': 'user', 'content': 'hi'}])
    assert completions.calls[0]['reasoning_effort'] == 'xhigh'


@pytest.mark.asyncio
async def test_ergo_is_never_retried_with_reasoning_off(monkeypatch):
    import httpx

    from cognitrix.providers import base

    request = httpx.Request('POST', 'https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1/chat/completions')
    response = httpx.Response(400, request=request)
    error = openai.BadRequestError(
        "reasoning_effort is not supported with function tools", response=response, body=None)
    completions = _Completions(error)
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    params = {'model': 'global.amazon.ergo-1.0', 'messages': [], 'tools': [{'type': 'function'}],
              'reasoning_effort': 'high'}
    with pytest.raises(openai.BadRequestError):
        await base._create_with_retry(client, params)
    assert len(completions.calls) == 1
    assert 'global.amazon.ergo-1.0' not in base._NO_REASONING_WITH_TOOLS


def test_bedrock_is_offered_everywhere():
    from cognitrix.api.routes.onboarding import SETUP_PROVIDERS
    from cognitrix.api.routes.providers import KEY_PROVIDERS
    from cognitrix.providers.base import CHAT_MODEL_PROVIDERS

    for listing in (SETUP_PROVIDERS, KEY_PROVIDERS, CHAT_MODEL_PROVIDERS):
        assert 'bedrock' in listing


def test_long_bedrock_keys_can_be_saved(tmp_path, monkeypatch):
    from cognitrix.config import settings
    from cognitrix.providers import saved_keys

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    long_key = 'bedrock-api-key-' + 'A' * 1500
    saved_keys.set_saved_key('bedrock', long_key)
    assert saved_keys.get_saved_key('bedrock') == long_key


def test_key_test_falls_back_to_a_chat_call(monkeypatch):
    from cognitrix.api.routes import providers

    calls = []

    class FakeError(Exception):
        def __init__(self, status):
            self.status_code = status

    class FakeOpenAI:
        def __init__(self, **kw):
            self.models = SimpleNamespace(list=self._list)
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _list(self):
            raise FakeError(404)

        def _create(self, **params):
            calls.append(params)
            return SimpleNamespace()

    import openai as openai_mod

    monkeypatch.setattr(openai_mod, 'OpenAI', FakeOpenAI)
    monkeypatch.setattr('cognitrix.providers.base._resolve_runtime_config', lambda p: {
        'api_key': 'k', 'base_url': 'https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1',
        'model': 'global.amazon.ergo-1.0'})
    result = providers._probe('bedrock')
    assert result['ok'] and calls and calls[0]['model'] == 'global.amazon.ergo-1.0'


def test_bedrock_profiles_are_priced():
    from cognitrix.usage import pricing

    prices = {'amazon/ergo-1.0': {'prompt': 1e-6, 'completion': 3e-6}}
    counts = {'prompt_tokens': 1_000_000, 'completion_tokens': 1_000_000}
    assert pricing.cost(prices, 'bedrock', 'global.amazon.ergo-1.0', counts) == pytest.approx(4.0)
    assert pricing.cost(prices, 'bedrock', 'us.amazon.ergo-1.0', counts) == pytest.approx(4.4)
    assert pricing.cost(prices, 'bedrock', 'amazon.ergo-1.0', counts) == pytest.approx(4.0)
    assert pricing.cost(prices, 'openrouter', 'amazon/ergo-1.0', counts) == pytest.approx(4.0)
    assert pricing.cost(prices, 'bedrock', 'global.amazon.unknown-9', counts) is None
