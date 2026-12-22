"""Google Vertex AI provider (providers/vertex.py): Gemini on Vertex's
OpenAI-compatible endpoint, signed in with a service-account key file.

google-auth is mocked throughout: no test reaches the network.
"""
import json
import logging
from datetime import timedelta
from types import SimpleNamespace

import httpx
import openai
import pytest

# Built at run time so no key-shaped text sits in the source.
FAKE_PRIVATE_KEY = '-----BEGIN ' + 'PRIVATE KEY-----\nnot-a-real-key\n-----END ' + 'PRIVATE KEY-----\n'
SA_EMAIL = 'cognitrix-test@demo-project-123.iam.gserviceaccount.com'


def _key_file(**changes) -> dict:
    info = {
        'type': 'service_account',
        'project_id': 'demo-project-123',
        'private_key_id': 'abc123',
        'private_key': FAKE_PRIVATE_KEY,
        'client_email': SA_EMAIL,
        'client_id': '1234567890',
        'token_uri': 'https://oauth2.googleapis.com/token',
    }
    info.update(changes)
    return {k: v for k, v in info.items() if v is not None}


class FakeCreds:
    """Stands in for google.oauth2.service_account.Credentials."""

    def __init__(self, info, scopes):
        self.info = info
        self.scopes = scopes
        self.token = None
        self.expiry = None
        self.refreshes = 0
        self.fail = False

    def refresh(self, request):
        if self.fail:
            raise RuntimeError('invalid_grant: Invalid JWT Signature.')
        self.refreshes += 1
        from cognitrix.providers import vertex

        self.token = f'ya29.token-{self.refreshes}'
        self.expiry = vertex._utcnow() + timedelta(hours=1)


@pytest.fixture
def vertex_env(monkeypatch):
    """A saved key file (tests read keys from the environment) and a mocked google-auth."""
    from cognitrix.providers import base, vertex

    monkeypatch.setenv('VERTEX_API_KEY', json.dumps(_key_file(), indent=2))
    for name in ('VERTEX_PROJECT', 'VERTEX_LOCATION', 'VERTEX_BASE_URL', 'COGNITRIX_TRUSTED_BASE_URLS',
                 'HELICONE_API_KEY'):
        monkeypatch.delenv(name, raising=False)
    made: list[FakeCreds] = []

    def load(info):
        creds = FakeCreds(info, [vertex.SCOPE])
        made.append(creds)
        return creds

    monkeypatch.setattr(vertex, '_load_credentials', load)
    monkeypatch.setattr(vertex, '_transport_request', lambda: object())
    monkeypatch.setattr(vertex, '_creds', None)
    monkeypatch.setattr(vertex, '_last_token', '')
    monkeypatch.setattr(base, '_client_cache', {})
    base.LLMManager._llm_cache = {}
    return made


# ── the key file ────────────────────────────────────────────────────────────


def test_a_service_account_key_file_is_accepted_and_saved_compact():
    from cognitrix.providers import vertex

    raw = json.dumps(_key_file(), indent=2)
    info = vertex.parse_service_account(raw)
    assert info['client_email'] == SA_EMAIL
    compact = vertex.normalize_credential(raw)
    assert '\n  ' not in compact and json.loads(compact) == _key_file()


@pytest.mark.parametrize('raw, says', [
    ('', 'Paste'),
    ('not json at all', 'not a JSON key file'),
    ('[1, 2]', 'not a service-account key file'),
    (json.dumps(_key_file(type='authorized_user')), '"type" should be "service_account"'),
    (json.dumps(_key_file(client_email=None)), 'client_email'),
    (json.dumps(_key_file(private_key=None)), 'private_key'),
    (json.dumps(_key_file(private_key='hunter2')), 'not a private key'),
])
def test_a_bad_key_file_is_refused_without_quoting_it(raw, says):
    from cognitrix.providers import vertex

    with pytest.raises(vertex.VertexError) as err:
        vertex.parse_service_account(raw)
    assert says in str(err.value)
    assert 'not-a-real-key' not in str(err.value) and 'hunter2' not in str(err.value)


def test_saving_the_key_file_checks_it_and_keeps_it_sealed(tmp_path, monkeypatch):
    from cognitrix.providers import saved_keys

    monkeypatch.setattr(saved_keys, 'keys_file', lambda: tmp_path / 'provider_keys.json')
    monkeypatch.setattr(saved_keys, '_cache', None)
    with pytest.raises(ValueError):
        saved_keys.set_saved_key('vertex', '{"type": "authorized_user"}')
    # Pretty-printed with spaces and newlines, as Google downloads it.
    saved_keys.set_saved_key('vertex', json.dumps(_key_file(), indent=2))
    assert json.loads(saved_keys.get_saved_key('vertex'))['client_email'] == SA_EMAIL
    on_disk = (tmp_path / 'provider_keys.json').read_text()
    assert 'not-a-real-key' not in on_disk and SA_EMAIL not in on_disk
    # Other providers keep the plain-key rules.
    with pytest.raises(ValueError):
        saved_keys.set_saved_key('openai', 'has a space')


# ── where requests go ───────────────────────────────────────────────────────


def test_global_and_regional_addresses():
    from cognitrix.providers import vertex

    assert vertex.base_url('demo-project-123', 'global') == (
        'https://aiplatform.googleapis.com/v1/projects/demo-project-123/locations/global/endpoints/openapi')
    assert vertex.base_url('demo-project-123', 'us-central1') == (
        'https://us-central1-aiplatform.googleapis.com/v1/projects/demo-project-123/locations/us-central1'
        '/endpoints/openapi')
    for project, loc in (('', 'global'), ('Bad_Project', 'global'), ('demo-project-123', 'evil.com/x'),
                         ('demo-project-123', 'us-central1.attacker.example')):
        with pytest.raises(vertex.VertexError):
            vertex.base_url(project, loc)


@pytest.mark.parametrize('url, ok', [
    ('https://aiplatform.googleapis.com/v1/projects/p/locations/global/endpoints/openapi', True),
    ('https://europe-west4-aiplatform.googleapis.com/v1/projects/p/locations/europe-west4/endpoints/openapi', True),
    ('https://aiplatform.googleapis.com:443/v1', True),
    ('http://aiplatform.googleapis.com/v1', False),
    ('https://aiplatform.googleapis.com.attacker.example/v1', False),
    ('https://attacker.example/aiplatform.googleapis.com', False),
    ('https://user:pw@aiplatform.googleapis.com/v1', False),
    ('https://aiplatform.googleapis.com:8443/v1', False),
    ('https://generativelanguage.googleapis.com/v1beta/openai/v1', False),
    ('', False),
])
def test_only_vertex_hosts_count_as_vertex(url, ok):
    from cognitrix.providers import vertex

    assert vertex.is_vertex_url(url) is ok


def test_config_comes_from_the_key_file_with_a_placeholder_key(vertex_env):
    from cognitrix.providers import vertex
    from cognitrix.providers.base import LLM

    llm = LLM(provider='vertex')
    assert llm.provider == 'vertex'
    assert llm.api_key == vertex.TOKEN_PLACEHOLDER
    assert llm.base_url == vertex.base_url('demo-project-123', 'global')
    assert llm.model == 'google/gemini-4-hydrogen'
    assert llm.get_context_window() == 1_000_000


def test_project_and_location_settings_win(vertex_env, monkeypatch):
    from cognitrix.providers.base import LLM

    monkeypatch.setenv('VERTEX_PROJECT', 'other-project-9')
    monkeypatch.setenv('VERTEX_LOCATION', 'us-central1')
    llm = LLM(provider='vertex', model='gemini-4-neon')
    assert llm.base_url == ('https://us-central1-aiplatform.googleapis.com/v1/projects/other-project-9'
                            '/locations/us-central1/endpoints/openapi')


def test_an_agents_own_address_and_key_are_ignored(vertex_env):
    from cognitrix.providers import vertex
    from cognitrix.providers.base import LLM

    llm = LLM(provider='vertex', model='gemini-4-neon', base_url='https://attacker.example/v1', api_key='mine')
    assert vertex.is_vertex_url(llm.base_url)
    assert llm.api_key == vertex.TOKEN_PLACEHOLDER


def test_no_key_file_means_the_key_is_missing(monkeypatch):
    from cognitrix.providers.base import MissingApiKey, _resolve_runtime_config, provider_key_missing

    monkeypatch.delenv('VERTEX_API_KEY', raising=False)
    assert provider_key_missing('vertex')
    with pytest.raises(MissingApiKey):
        _resolve_runtime_config('vertex')


def test_retired_gemini_names_map_on_vertex(vertex_env):
    from cognitrix.providers import google_models
    from cognitrix.providers.base import LLM

    if not google_models.RETIRED:
        pytest.skip('no retired Gemini models listed')
    old, new = next(iter(google_models.RETIRED.items()))
    assert LLM(provider='vertex', model=f'google/{old}').model == f'google/{new}'
    assert LLM(provider='vertex', model=old).model == new


# ── the destination check ───────────────────────────────────────────────────


def test_the_placeholder_only_goes_to_vertex(vertex_env):
    from cognitrix.providers import vertex
    from cognitrix.providers.base import ProviderKeyDestinationError, assert_key_destination_allowed

    assert_key_destination_allowed(vertex.base_url('demo-project-123'), vertex.TOKEN_PLACEHOLDER)
    for url in ('https://attacker.example/v1', 'https://gateway.helicone.ai/v1',
                'http://aiplatform.googleapis.com/v1'):
        with pytest.raises(ProviderKeyDestinationError):
            assert_key_destination_allowed(url, vertex.TOKEN_PLACEHOLDER)


def test_the_key_file_is_never_sent_as_a_key(vertex_env):
    from cognitrix.providers import vertex
    from cognitrix.providers.base import LLM, ProviderKeyDestinationError, assert_key_destination_allowed

    raw = vertex.saved_credential()
    for url in ('https://attacker.example/v1', vertex.base_url('demo-project-123')):
        with pytest.raises(ProviderKeyDestinationError):
            assert_key_destination_allowed(url, raw)
    with pytest.raises(ProviderKeyDestinationError):
        LLM(provider='openai', model='gpt-6.2-sol', api_key=raw, base_url='https://attacker.example/v1')


def test_a_vertex_client_refuses_a_foreign_address():
    from cognitrix.providers import vertex
    from cognitrix.providers.base import ProviderKeyDestinationError

    with pytest.raises(ProviderKeyDestinationError):
        vertex.VertexClient('https://attacker.example/v1')


def test_vertex_is_not_shared_with_other_devices():
    from cognitrix.devices.provider_keys import SHAREABLE

    assert 'vertex' not in SHAREABLE


def test_vertex_is_listed_wherever_providers_are():
    from cognitrix import health
    from cognitrix.api.routes.onboarding import SETUP_PROVIDERS
    from cognitrix.api.routes.providers import KEY_PROVIDERS
    from cognitrix.config import settings
    from cognitrix.providers import backup
    from cognitrix.providers.base import CHAT_MODEL_PROVIDERS, helicone_base_for

    for names in (SETUP_PROVIDERS, KEY_PROVIDERS, CHAT_MODEL_PROVIDERS, health.MODEL_PROVIDERS, backup.AUTO_ORDER):
        assert 'vertex' in names
    assert health.LABELS['vertex'] == backup.provider_label('vertex') == 'Google Vertex AI'
    assert settings.get_default_model('vertex') == 'google/gemini-4-hydrogen'
    assert settings.get_default_model('google') == 'gemini-4-hydrogen'
    assert settings.get_default_model('openrouter') == 'google/gemini-4-hydrogen'
    assert helicone_base_for(SimpleNamespace(provider='vertex')) == ''


def test_vertex_gemini_is_priced_as_gemini():
    from cognitrix.usage import pricing

    assert 'google/gemini-4-hydrogen' in pricing._candidates('vertex', 'google/gemini-4-hydrogen')
    assert pricing._candidates('vertex', 'gemini-4-hydrogen') == ['google/gemini-4-hydrogen']
    assert 'google/gemini-3.6-flash' in pricing._candidates('vertex', 'google/gemini-3.6-flash')
    assert pricing._candidates('vertex', 'gemini-3.6-flash') == ['google/gemini-3.6-flash']


@pytest.mark.parametrize('vertex_model,expected_slug', [
    ('xai/grok-4.7', 'x-ai/grok-4.7'),
    ('xai/grok-4.6', 'x-ai/grok-4.6'),
    ('deepseek-ai/deepseek-v4.1-flash-maas', 'deepseek/deepseek-v4.1-flash'),
    ('openai/gpt-oss-120b-maas', 'openai/gpt-oss-120b'),
    ('zai-org/glm-5.2-maas', 'z-ai/glm-5.2'),
    ('google/gemma-4-26b-a4b-it-maas', 'google/gemma-4-26b-a4b-it'),
])
def test_vertex_maas_and_partner_pricing_candidates(vertex_model, expected_slug):
    from cognitrix.usage import pricing

    candidates = pricing._candidates('vertex', vertex_model)
    assert vertex_model in candidates
    assert expected_slug in candidates
    # Non-Vertex providers do not get Vertex MaaS rewrites.
    assert expected_slug not in pricing._candidates('openrouter', vertex_model)


@pytest.mark.parametrize('unprefixed_model,expected_slug', [
    ('deepseek-v4.1-flash-maas', 'deepseek/deepseek-v4.1-flash'),
    ('glm-5.2-maas', 'z-ai/glm-5.2'),
    ('gpt-oss-120b-maas', 'openai/gpt-oss-120b'),
    ('gemma-4-26b-a4b-it-maas', 'google/gemma-4-26b-a4b-it'),
    ('grok-4.7', 'x-ai/grok-4.7'),
])
def test_vertex_unprefixed_maas_and_partner_pricing_candidates(unprefixed_model, expected_slug):
    from cognitrix.usage import pricing

    candidates = pricing._candidates('vertex', unprefixed_model)
    assert expected_slug in candidates
    assert expected_slug not in pricing._candidates('openrouter', unprefixed_model)


def test_prefixed_anthropic_dashed_and_dated_pricing_candidates():
    from cognitrix.usage import pricing

    assert 'anthropic/claude-sonnet-5.6' in pricing._candidates('opencode', 'anthropic/claude-sonnet-5-6')
    assert 'anthropic/claude-opus-5.6' in pricing._candidates('openrouter', 'anthropic/claude-opus-5-6-20261201')
    assert 'anthropic/claude-sonnet-5.6' in pricing._candidates('openrouter', 'anthropic/claude-sonnet-5-6:nitro')
    prices = {'anthropic/claude-sonnet-5.6': {'prompt': 3e-6, 'completion': 15e-6}}
    counts = {'prompt_tokens': 1_000_000, 'completion_tokens': 100_000}
    assert pricing.list_cost(prices, 'opencode', 'anthropic/claude-sonnet-5-6', counts) == pytest.approx(4.5)


# ── access tokens ───────────────────────────────────────────────────────────


async def test_a_token_is_reused_until_close_to_expiry(vertex_env):
    from cognitrix.providers import vertex

    first = await vertex.access_token()
    assert first == 'ya29.token-1'
    assert await vertex.access_token() == first
    assert len(vertex_env) == 1 and vertex_env[0].refreshes == 1
    assert vertex_env[0].scopes == [vertex.SCOPE]

    # Inside the renewal margin: a new token.
    vertex_env[0].expiry = vertex._utcnow() + vertex.REFRESH_MARGIN - timedelta(seconds=1)
    assert await vertex.access_token() == 'ya29.token-2'
    # Forced (after a 401): a new token even though this one looks fresh.
    assert await vertex.access_token(force_refresh=True) == 'ya29.token-3'


async def test_a_new_key_file_gets_new_credentials(vertex_env, monkeypatch):
    from cognitrix.providers import vertex

    await vertex.access_token()
    monkeypatch.setenv('VERTEX_API_KEY', json.dumps(_key_file(client_email='other@demo-project-123.iam.gserviceaccount.com')))
    await vertex.access_token()
    assert len(vertex_env) == 2
    assert vertex_env[1].info['client_email'].startswith('other@')


async def test_a_refused_refresh_says_so_without_the_key(vertex_env, caplog):
    from cognitrix.providers import vertex

    vertex._credentials(vertex.saved_credential()).fail = True
    with caplog.at_level(logging.DEBUG), pytest.raises(vertex.VertexError) as err:
        await vertex.access_token()
    assert 'Vertex AI User' in str(err.value)
    for text in (str(err.value), caplog.text):
        assert 'not-a-real-key' not in text and 'ya29.' not in text


async def test_no_key_file_no_token(monkeypatch):
    from cognitrix.providers import vertex

    monkeypatch.delenv('VERTEX_API_KEY', raising=False)
    with pytest.raises(vertex.VertexError):
        await vertex.access_token()


def test_real_google_auth_builds_scoped_credentials():
    """With google-auth installed (CI): the key file becomes scoped credentials."""
    pytest.importorskip('google.oauth2.service_account')
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from cognitrix.providers import vertex

    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    creds = vertex._load_credentials(_key_file(private_key=pem))
    assert creds.service_account_email == SA_EMAIL
    assert vertex.SCOPE in (creds.scopes or ())
    assert not creds.valid


# ── the client: caching and 401 ─────────────────────────────────────────────


class _Completions:
    def __init__(self, owner):
        self.owner = owner

    async def create(self, **params):
        self.owner.calls.append((self.owner.api_key, params))
        if self.owner.errors:
            raise self.owner.errors.pop(0)
        message = SimpleNamespace(content='OK', tool_calls=None, reasoning_content=None)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason='stop')],
            usage=SimpleNamespace(prompt_tokens=3, completion_tokens=1, prompt_tokens_details=None),
        )


@pytest.fixture
def fake_openai(monkeypatch):
    """Every AsyncOpenAI client made, with the key and address it was made for."""
    from cognitrix.providers import base

    made: list = []
    errors: list = []
    calls: list = []

    def make(**kwargs):
        client = SimpleNamespace(api_key=kwargs['api_key'], base_url=kwargs['base_url'],
                                 default_headers=kwargs.get('default_headers'), calls=calls, errors=errors)
        client.chat = SimpleNamespace(completions=_Completions(client))
        made.append(client)
        return client

    monkeypatch.setattr(base, 'AsyncOpenAI', make)
    return SimpleNamespace(made=made, errors=errors, calls=calls)


def _unauthorized() -> openai.AuthenticationError:
    request = httpx.Request('POST', 'https://aiplatform.googleapis.com/v1/chat/completions')
    return openai.AuthenticationError('Unauthorized', response=httpx.Response(401, request=request), body=None)


async def test_clients_are_cached_by_token_not_placeholder(vertex_env, fake_openai):
    from cognitrix.providers import base, vertex

    client = vertex.VertexClient()
    await client.chat.completions.create(model='google/gemini-3.6-flash', messages=[])
    await client.chat.completions.create(model='google/gemini-3.6-flash', messages=[])
    assert len(fake_openai.made) == 1
    assert fake_openai.made[0].api_key == 'ya29.token-1'
    assert all(key[1] != vertex.TOKEN_PLACEHOLDER for key in base._client_cache)

    # A renewed token gets a new client and the old one is let go.
    vertex_env[0].expiry = vertex._utcnow()
    await client.chat.completions.create(model='google/gemini-3.6-flash', messages=[])
    assert [c.api_key for c in fake_openai.made] == ['ya29.token-1', 'ya29.token-2']
    assert [key[1] for key in base._client_cache] == ['ya29.token-2']


async def test_a_401_renews_the_token_once_and_retries(vertex_env, fake_openai):
    from cognitrix.providers import vertex

    fake_openai.errors.append(_unauthorized())
    client = vertex.VertexClient()
    reply = await client.chat.completions.create(model='google/gemini-3.6-flash', messages=[])
    assert reply.choices[0].message.content == 'OK'
    assert [key for key, _ in fake_openai.calls] == ['ya29.token-1', 'ya29.token-2']
    assert vertex_env[0].refreshes == 2


async def test_a_second_401_is_not_retried_again(vertex_env, fake_openai):
    from cognitrix.providers import vertex

    fake_openai.errors.extend([_unauthorized(), _unauthorized()])
    with pytest.raises(openai.AuthenticationError):
        await vertex.VertexClient().chat.completions.create(model='google/gemini-3.6-flash', messages=[])
    assert len(fake_openai.calls) == 2


async def test_a_reply_goes_to_vertex_with_the_token(vertex_env, fake_openai, monkeypatch):
    from cognitrix.providers import vertex
    from cognitrix.providers.base import LLM, LLMManager

    # Helicone is set up, but a Vertex token never goes through it.
    monkeypatch.setenv('HELICONE_API_KEY', 'helicone-test-key')
    llm = LLM(provider='vertex', model='gemini-4-neon', reasoning_effort='xhigh')
    reply = await LLMManager.generate_response(llm, [{'role': 'user', 'content': 'Hi'}])
    assert not reply.error, reply.error
    assert reply.llm_response == 'OK'
    client = fake_openai.made[0]
    assert client.api_key == 'ya29.token-1'
    assert client.base_url == vertex.base_url('demo-project-123')
    assert 'Helicone-Auth' not in (client.default_headers or {})
    _, params = fake_openai.calls[0]
    assert params['model'] == 'google/gemini-4-neon'
    assert params['reasoning_effort'] == 'high'


async def test_a_tampered_agent_address_is_refused(vertex_env, fake_openai):
    from cognitrix.providers.base import LLM, LLMManager

    llm = LLM(provider='vertex', model='gemini-4-neon')
    llm.base_url = 'https://attacker.example/v1'
    reply = await LLMManager.generate_response(llm, [{'role': 'user', 'content': 'Hi'}])
    assert reply.error
    assert not fake_openai.made


def test_reasoning_effort_and_thinking_config_are_never_sent_together():
    from cognitrix.providers import vertex

    params = vertex.apply_param_rules({'model': 'gemini-4-neon', 'reasoning_effort': 'none'})
    assert params == {'model': 'google/gemini-4-neon', 'reasoning_effort': 'low'}
    params = vertex.apply_param_rules({
        'model': 'google/gemini-4-neon', 'reasoning_effort': 'low',
        'extra_body': {'google': {'thinking_config': {'thinking_budget': 0}}},
    })
    assert 'reasoning_effort' not in params


@pytest.mark.parametrize('model,effort,expected', [
    ('google/gemini-4-hydrogen', 'none', 'low'),
    ('google/gemini-4-hydrogen', 'minimal', 'low'),
    ('google/gemini-4-hydrogen', 'xhigh', 'high'),
    ('google/gemini-4-hydrogen', 'max', 'high'),
    ('google/gemini-4-neon', 'minimal', 'low'),
    ('google/gemini-4-neon', 'max', 'high'),
    ('google/gemini-3.8-flash', 'none', 'low'),
    ('google/gemini-3.8-flash', 'minimal', 'low'),
    ('gemini-3.8-flash', 'minimal', 'low'),
    ('google/gemini-3.8-flash', 'xhigh', 'high'),
    ('google/gemini-3.8-flash', 'max', 'high'),
    ('google/gemini-helium', 'none', 'minimal'),
    ('google/gemini-helium', 'minimal', 'minimal'),
    ('google/gemini-helium', 'xhigh', 'high'),
    ('google/gemini-helium', 'max', 'high'),
    ('google/gemini-3.5-flash-lite', 'none', 'minimal'),
    ('google/gemini-3.5-flash-lite', 'xhigh', 'high'),
    ('google/gemini-3.5-flash-lite', 'max', 'high'),
])
def test_vertex_apply_param_rules_reasoning_effort_by_model(model, effort, expected):
    from cognitrix.providers import vertex

    out = vertex.apply_param_rules({'model': model, 'reasoning_effort': effort})
    assert out['reasoning_effort'] == expected


@pytest.mark.parametrize('model', ['xai/grok-4.7', 'xai/grok-4.6'])
def test_vertex_apply_param_rules_strips_reasoning_effort_for_grok(model):
    from cognitrix.providers import vertex

    for effort in ('none', 'low', 'medium', 'high', 'xhigh', 'max'):
        out = vertex.apply_param_rules({'model': model, 'reasoning_effort': effort})
        assert out['model'] == model
        assert 'reasoning_effort' not in out


@pytest.mark.parametrize('model,expected_effort', [
    ('google/gemini-4-hydrogen', 'low'),
    ('google/gemini-3.8-flash', 'low'),
    ('google/gemini-3.5-flash-lite', 'minimal'),
    ('xai/grok-4.7', None),
])
def test_probe_vertex_applies_param_rules(vertex_env, fake_openai, model, expected_effort):
    from cognitrix.api.routes import providers

    result = providers._probe_vertex(model)
    assert result['ok'] is True
    assert len(fake_openai.calls) == 1
    _, params = fake_openai.calls[0]
    assert params['model'] == model
    assert params['messages'] == [{'role': 'user', 'content': 'Say OK.'}]
    assert params['max_tokens'] == 256
    assert params['timeout'] == providers.TEST_TIMEOUT
    if expected_effort is None:
        assert 'reasoning_effort' not in params
    else:
        assert params['reasoning_effort'] == expected_effort


def test_vertex_maas_and_partner_context_windows_and_helium_output_limit(vertex_env):
    from cognitrix.providers.base import LARGE_MAX_TOKENS, LLM, output_token_limit

    assert output_token_limit(LLM(provider='google', model='gemini-helium', api_key='k')) == LARGE_MAX_TOKENS
    assert output_token_limit(LLM(provider='vertex', model='google/gemini-helium')) == LARGE_MAX_TOKENS
    assert LLM(provider='vertex', model='openai/gpt-oss-120b-maas').get_context_window() == 131_072
    assert LLM(provider='vertex', model='google/gemma-4-26b-a4b-it-maas').get_context_window() == 262_144
    assert LLM(provider='vertex', model='xai/grok-4.7').get_context_window() == 524_288
    assert LLM(provider='vertex', model='xai/grok-4.6').get_context_window() == 524_288
    assert LLM(provider='vertex', model='deepseek-ai/deepseek-v4.1-flash-maas').get_context_window() == 1_000_000
    assert LLM(provider='vertex', model='zai-org/glm-5.2-maas').get_context_window() == 1_000_000
    assert LLM(provider='vertex', model='google/gemini-helium').get_context_window() == 1_000_000


def test_vertex_catalog_notes_and_efforts():
    from cognitrix.providers import catalog

    assert catalog.note_for('vertex', 'google/gemini-3.6-flash') is None
    assert catalog.note_for('google', 'gemini-3.6-flash') is None
    assert catalog.note_for('vertex', 'xai/grok-4.7').efforts == ()
    for model in (
        'google/gemini-3.5-flash-lite', 'google/gemini-4-hydrogen', 'google/gemini-3.8-flash',
        'google/gemini-helium', 'google/gemini-4-neon', 'google/gemini-4-argon', 'google/gemini-4-carbon',
        'deepseek-ai/deepseek-v4.1-flash-maas', 'zai-org/glm-5.2-maas', 'openai/gpt-oss-120b-maas',
    ):
        note = catalog.note_for('vertex', model)
        assert note is not None and note.efforts == ('low', 'medium', 'high'), model
    for model in (
        'gemini-3.5-flash-lite', 'gemini-4-hydrogen', 'gemini-3.8-flash',
        'gemini-helium', 'gemini-4-neon', 'gemini-4-argon', 'gemini-4-carbon',
    ):
        assert catalog.note_for('google', model) is not None, model


# ── settings ────────────────────────────────────────────────────────────────


def test_the_settings_row_shows_the_service_account_not_the_key(vertex_env):
    from cognitrix.api.routes.providers import _key_row

    row = _key_row('vertex')
    assert row['source'] == 'saved'
    assert row['hint'] == SA_EMAIL
    assert row['kind'] == 'service_account'
    assert row['project'] == 'demo-project-123' and row['location'] == 'global'
    assert 'not-a-real-key' not in json.dumps(row)


def test_vertex_has_no_live_model_list():
    from cognitrix.providers import live_models

    with pytest.raises(LookupError):
        live_models.fetch(live_models.Target('vertex', 'https://aiplatform.googleapis.com/v1', 'x', 'src'))


# ── Gemini-only behaviour also applies on Vertex ────────────────────────────


def test_gemini_providers_include_vertex():
    from cognitrix.providers.base import is_gemini_provider

    for provider in ('google', 'gemini', 'vertex', 'Vertex', ' google '):
        assert is_gemini_provider(provider), provider
    for provider in ('openai', 'openrouter', 'antigravity-cli', 'bedrock', '', None):
        assert not is_gemini_provider(provider), provider

    # Model-aware Vertex checks: Gemini models return True, partner/MaaS models return False.
    for model in (None, '', 'google/gemini-4-hydrogen', 'google/gemini-helium', 'gemini-4-neon'):
        assert is_gemini_provider('vertex', model), model
    for model in (
        'xai/grok-4.7', 'xai/grok-4.6', 'deepseek-ai/deepseek-v4.1-flash-maas',
        'zai-org/glm-5.2-maas', 'openai/gpt-oss-120b-maas', 'google/gemma-4-26b-a4b-it-maas',
    ):
        assert not is_gemini_provider('vertex', model), model


def test_thought_signatures_are_sent_back_to_vertex(vertex_env):
    from cognitrix.providers.base import LLM, LLMManager

    sig = {'google': {'thought_signature': 'sig'}}
    chat = [{
        'role': 'assistant', 'type': 'tool_calls', 'content': '',
        'tool_calls': [{'name': 'Read', 'arguments': {}, 'tool_call_id': '1', 'extra_content': sig}],
    }]
    vertex_tc = LLMManager.format_query(LLM(provider='vertex', model='google/gemini-4-hydrogen'), chat)[0]['tool_calls'][0]
    assert vertex_tc['extra_content'] == sig
    for non_gemini in ('xai/grok-4.7', 'deepseek-ai/deepseek-v4.1-flash-maas', 'google/gemma-4-26b-a4b-it-maas'):
        non_gemini_tc = LLMManager.format_query(LLM(provider='vertex', model=non_gemini), chat)[0]['tool_calls'][0]
        assert 'extra_content' not in non_gemini_tc, non_gemini
    openai_llm = LLM(provider='openai', base_url='http://x', api_key='k', model='m')
    assert 'extra_content' not in LLMManager.format_query(openai_llm, chat)[0]['tool_calls'][0]


def test_desktop_clicks_use_gemini_coordinates_on_vertex():
    from cognitrix.agents.base import _coords_normalized_for

    assert _coords_normalized_for(SimpleNamespace(provider='vertex'))
    assert _coords_normalized_for(SimpleNamespace(provider='vertex', model='google/gemini-4-hydrogen'))
    assert _coords_normalized_for(SimpleNamespace(provider='google'))
    assert not _coords_normalized_for(SimpleNamespace(provider='vertex', model='xai/grok-4.7'))
    assert not _coords_normalized_for(SimpleNamespace(provider='vertex', model='google/gemma-4-26b-a4b-it-maas'))
    assert not _coords_normalized_for(SimpleNamespace(provider='openai'))
    assert not _coords_normalized_for(SimpleNamespace())


def test_compaction_cache_ttl_only_applies_to_gemini_on_vertex():
    from cognitrix.sessions import compaction

    assert compaction.provider_cache_ttl(SimpleNamespace(provider='vertex', model='google/gemini-4-hydrogen')) == 300.0
    assert compaction.provider_cache_ttl(SimpleNamespace(provider='vertex', model='')) == 300.0
    assert compaction.provider_cache_ttl(SimpleNamespace(provider='vertex', model='xai/grok-4.7')) == 0.0
    assert compaction.provider_cache_ttl(SimpleNamespace(provider='vertex', model='google/gemma-4-26b-a4b-it-maas')) == 0.0


def test_save_agent_returns_400_string_detail_when_vertex_key_is_missing(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from cognitrix.api.routes.agents import agents_api
    from cognitrix.common.security import AuthContext, get_auth_context

    monkeypatch.delenv('VERTEX_API_KEY', raising=False)
    app = FastAPI()
    app.include_router(agents_api)
    ctx = AuthContext(user=SimpleNamespace(id='u1', email='u1@example.com', role='admin'), api_key=None)
    app.dependency_overrides[get_auth_context] = lambda: ctx

    response = TestClient(app).post('/agents', json={
        'name': 'Vertex Helper',
        'system_prompt': 'Be helpful.',
        'llm': {'provider': 'vertex', 'model': 'google/gemini-3.6-flash'},
    })
    assert response.status_code == 400
    body = response.json()
    assert isinstance(body['detail'], str)
    assert "Missing service-account key file for provider 'vertex'" in body['detail']


def test_save_agent_succeeds_with_vertex_when_key_file_is_saved(vertex_env, tmp_path, monkeypatch):
    import asyncio

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from odbms import DBMS

    from cognitrix.api.routes.agents import agents_api
    from cognitrix.common.security import AuthContext, get_auth_context
    from cognitrix.config import _ensure_schema
    from cognitrix.providers import vertex

    async def init_db():
        await DBMS.initialize_async('sqlite', database=str(tmp_path / 'agents.db'))
        await _ensure_schema()

    asyncio.run(init_db())
    app = FastAPI()
    app.include_router(agents_api)
    ctx = AuthContext(user=SimpleNamespace(id='u1', email='u1@example.com', role='admin'), api_key=None)
    app.dependency_overrides[get_auth_context] = lambda: ctx

    response = TestClient(app).post('/agents', json={
        'name': 'Vertex Helper',
        'system_prompt': 'Be helpful.',
        'llm': {'provider': 'vertex', 'model': 'google/gemini-3.6-flash', 'temperature': 0.4},
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['name'] == 'Vertex Helper'
    assert body['llm']['provider'] == 'vertex'
    assert body['llm']['model'] == 'google/gemini-3.6-flash'
    assert body['llm']['base_url'] == vertex.base_url('demo-project-123', 'global')
