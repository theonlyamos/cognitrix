"""Providers' live model lists (providers/live_models.py)."""
import time

import httpx
import pytest

from cognitrix.providers import catalog, live_models

# conftest turns catalog._usable off for every test; this one checks the real one.
_real_usable = catalog._usable


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(live_models, '_cache_file', lambda: tmp_path / 'model-lists.json')
    monkeypatch.setattr(live_models, '_memory', {})
    monkeypatch.setattr(live_models, '_config', config_for)
    KEYS.clear()


ADDRESSES = {'google': 'https://generativelanguage.googleapis.com/v1beta/openai/v1'}
KEYS: dict[str, str] = {}


def config_for(provider):
    from cognitrix.providers.base import MissingApiKey

    key = KEYS.get(provider, 'sk-test')
    if not key:
        raise MissingApiKey(f'Missing api_key for {provider}')
    return {'api_key': key, 'base_url': ADDRESSES.get(provider, f'https://{provider}.test/v1')}


def serve(monkeypatch, pages):
    """pages: url -> json (or a list of jsons, one per call)."""
    seen = []

    def fake_get(url, headers=None, params=None, timeout=None):
        seen.append((url, headers, params))
        body = pages[url]
        if isinstance(body, list):
            body = body.pop(0)
        if isinstance(body, Exception):
            raise body
        return httpx.Response(200, json=body, request=httpx.Request('GET', url))

    monkeypatch.setattr(live_models.httpx, 'get', fake_get)
    return seen


def test_openai_hides_shutting_down_and_non_chat(monkeypatch):
    serve(monkeypatch, {'https://openai.test/v1/models': {'data': [
        {'id': 'gpt-6.2-sol', 'created': 30, 'shutdown_date': None},
        {'id': 'gpt-6.3-astra', 'created': 40, 'shutdown_date': None},
        {'id': 'gpt-4o', 'created': 10, 'shutdown_date': '2027-01-14'},
        {'id': 'whisper-1', 'created': 50, 'shutdown_date': '2027-02-26'},
        {'id': 'text-embedding-3-small', 'created': 60, 'shutdown_date': None},
        {'id': 'gpt-5.5', 'created': 20, 'shutdown_date': None},
        {'id': 'gpt-5.5-2026-04-23', 'created': 21, 'shutdown_date': None},
        {'id': 'gpt-5.2-2025-12-11', 'created': 5, 'shutdown_date': None},
    ]}})
    found = live_models.fetch('openai')
    # Newest first; a dated copy goes when its plain name is there.
    assert found.models == ['gpt-6.3-astra', 'gpt-6.2-sol', 'gpt-5.5', 'gpt-5.2-2025-12-11']
    assert found.retired == {'gpt-4o': '2027-01-14'}
    assert found.complete


def test_anthropic_reads_lifecycle_and_pages(monkeypatch):
    seen = serve(monkeypatch, {'https://anthropic.test/v1/models': [
        {'data': [
            {'id': 'claude-fable-5-2', 'display_name': 'Claude Fable 5.2', 'created_at': '2026-11-09T18:30:00Z',
             'lifecycle': 'active', 'deprecated_at': None, 'retires_at': None},
        ], 'has_more': True, 'last_id': 'claude-fable-5-2'},
        {'data': [
            {'id': 'claude-opus-4-5-20251101', 'display_name': 'Claude Opus 4.5', 'created_at': '2025-11-24T00:00:00Z',
             'lifecycle': 'deprecated', 'deprecated_at': '2026-11-23T18:30:00Z', 'retires_at': '2027-01-22T20:00:00Z'},
            {'id': 'claude-sonnet-5-5', 'display_name': 'Claude Sonnet 5.5', 'created_at': '2026-09-28T00:00:00Z'},
        ], 'has_more': False},
    ]})
    found = live_models.fetch('anthropic')
    assert found.models == ['claude-fable-5-2', 'claude-sonnet-5-5']
    assert found.names['claude-sonnet-5-5'] == 'Claude Sonnet 5.5'
    assert found.retired == {'claude-opus-4-5-20251101': '2027-01-22'}
    assert seen[0][1]['x-api-key'] == 'sk-test'
    assert seen[1][2]['after_id'] == 'claude-fable-5-2'


def test_google_keeps_generate_content_chat_models(monkeypatch):
    seen = serve(monkeypatch, {'https://generativelanguage.googleapis.com/v1beta/models': {'models': [
        {'name': 'models/gemini-2.5-flash', 'displayName': 'Gemini 2.5 Flash', 'supportedGenerationMethods': ['generateContent']},
        {'name': 'models/gemini-embedding-2', 'supportedGenerationMethods': ['embedContent']},
        {'name': 'models/gemini-3.8-flash-tts', 'supportedGenerationMethods': ['generateContent']},
        {'name': 'models/gemini-4-live', 'supportedGenerationMethods': ['bidiGenerateContent']},
        {'name': 'models/gemini-4-neon', 'displayName': 'Gemini 4 Neon', 'supportedGenerationMethods': ['generateContent']},
    ]}})
    found = live_models.fetch('google')
    assert found.models == ['gemini-4-neon', 'gemini-2.5-flash']
    assert found.complete
    # The key goes in a header, never the address (addresses end up in logs).
    assert seen[0][1] == {'x-goog-api-key': 'sk-test'} and 'key' not in (seen[0][2] or {})


def test_google_through_a_proxy_asks_the_proxy(monkeypatch):
    monkeypatch.setitem(ADDRESSES, 'google', 'https://proxy.example/v1')
    seen = serve(monkeypatch, {'https://proxy.example/v1/models': {'data': [
        {'id': 'models/gemini-4-neon', 'created': 2}, {'id': 'gemini-3.8-flash', 'created': 1}]}})
    found = live_models.fetch('google')
    assert found.models == ['gemini-4-neon', 'gemini-3.8-flash']
    # Another address may list less than Google: never treat it as everything.
    assert not found.complete
    assert seen[0][1] == {'Authorization': 'Bearer sk-test'}


def test_openrouter_needs_no_key_and_reads_expiry(monkeypatch):
    KEYS['openrouter'] = ''
    seen = serve(monkeypatch, {'https://openrouter.ai/api/v1/models': {'data': [
        {'id': 'openai/gpt-6.3-astra', 'name': 'OpenAI: GPT-6.3 Astra', 'created': 9,
         'architecture': {'output_modalities': ['text']}},
        {'id': 'openai/gpt-6.3-astra:batch', 'created': 9, 'architecture': {'output_modalities': ['text']}},
        {'id': '~google/gemini-latest', 'created': 8},
        {'id': 'google/gemini-image', 'created': 7, 'architecture': {'output_modalities': ['image']}},
        {'id': 'z-ai/glm-4.5', 'created': 1, 'expiration_date': '2026-12-31'},
    ]}})
    found = live_models.fetch('openrouter')
    assert found.models == ['openai/gpt-6.3-astra']
    assert found.names == {'openai/gpt-6.3-astra': 'OpenAI: GPT-6.3 Astra'}
    assert found.retired == {'z-ai/glm-4.5': '2026-12-31'}
    assert not found.complete
    assert seen[0][1] is None


def test_get_caches_saves_and_falls_back(monkeypatch):
    calls = []

    def fake_fetch(provider):
        calls.append(provider)
        return live_models.ModelList(models=['a', 'b'], retired={'old': '2027-01-01'}, complete=True)

    monkeypatch.setattr(live_models, 'fetch', fake_fetch)
    first, live = live_models.get('openai')
    again, _ = live_models.get('openai')
    assert live and first.models == again.models == ['a', 'b'] and calls == ['openai']

    # A restart reads the saved copy instead of asking again.
    live_models._memory.clear()
    live_models.get('openai')
    assert calls == ['openai']
    assert live_models.retired_ids('openai') == {'old'}

    # When the provider can't be reached the last list stands.
    def down(provider):
        calls.append(provider)
        raise httpx.ConnectError('down')

    monkeypatch.setattr(live_models, 'fetch', down)
    stale, live = live_models.get('openai', refresh=True)
    assert not live and stale.models == ['a', 'b'] and calls == ['openai', 'openai']
    out = stale.public(live=live)
    assert out['live'] is False and out['complete'] is True and out['retired'] == {'old': '2027-01-01'}

    # A list from another key is never used, saved or not, even after a restart.
    KEYS['openai'] = 'sk-new'
    live_models._memory.clear()
    with pytest.raises(httpx.ConnectError):
        live_models.get('openai')
    assert live_models.retired_ids('openai') == set()
    monkeypatch.setattr(live_models, 'fetch', fake_fetch)
    live_models.get('openai')
    assert calls[-1] == 'openai' and len(calls) == 4


def test_get_without_key_drops_old_list(monkeypatch):
    from cognitrix.providers.base import MissingApiKey

    monkeypatch.setattr(live_models, 'fetch', lambda p: live_models.ModelList(models=['a']))
    live_models.get('groq')
    KEYS['groq'] = ''
    with pytest.raises(MissingApiKey):
        live_models.get('groq')
    assert live_models.retired_ids('groq') == set()


def test_public_cuts_long_open_lists():
    many = live_models.ModelList(models=[f'm{i}' for i in range(500)], names={'m0': 'Zero', 'm499': 'Last'},
                                 fetched_at=time.time())
    out = many.public(live=True)
    assert len(out['models']) == live_models.MAX_SHOWN and out['names'] == {'m0': 'Zero'}
    assert out['complete'] is False


def test_swarm_catalog_skips_retired(monkeypatch):
    from cognitrix.providers import backup

    monkeypatch.setattr(backup, '_usable', lambda p: True)
    monkeypatch.setattr(backup, 'known_down', lambda llm: False)
    monkeypatch.setattr(live_models, 'fetch', lambda p: live_models.ModelList(
        models=['gpt-6.2-sol'], retired={'gpt-5.4-mini': '2027-04-01'}, complete=True))
    live_models.get('openai')
    assert not _real_usable('openai', 'gpt-5.4-mini')
    assert _real_usable('openai', 'gpt-6.2-sol')


# ── coding agent CLIs ────────────────────────────────────────────────────


def test_cli_lines_parse_plain_listings():
    from cognitrix.providers import cli_models

    text = ('Fetching available models...\nAvailable models:\n  - gemini-3.8-flash-medium (default)\n'
            '  * gemini-4-carbon-high\nopencode/big-pickle\nnot a model line here\nError: nothing\n')
    assert [m for m, _n in cli_models._lines(text)] == [
        'gemini-3.8-flash-medium', 'gemini-4-carbon-high', 'opencode/big-pickle']


def test_codex_list_keeps_its_order_and_hides_hidden(monkeypatch):
    from cognitrix.providers import cli_models

    monkeypatch.setattr(cli_models, 'program', lambda key: '/bin/codex')
    sent = []

    def fake_rpc(argv, requests, want, **kw):
        sent.append((argv, [r.get('method') for r in requests], want))
        return {'data': [{'model': 'gpt-6.3-astra', 'displayName': 'GPT-6.3-Astra'},
                         {'model': 'gpt-old', 'hidden': True},
                         {'model': 'gpt-6.2-sol', 'displayName': 'GPT-6.2-Sol'}]}

    monkeypatch.setattr(cli_models, '_rpc', fake_rpc)
    found = cli_models.fetch('codex')
    assert found.models == ['gpt-6.3-astra', 'gpt-6.2-sol'] and found.complete
    assert found.names['gpt-6.2-sol'] == 'GPT-6.2-Sol'
    assert sent == [(['/bin/codex', 'app-server'], ['initialize', 'initialized', 'model/list'], 2)]


def test_copilot_reads_acp_session_models(monkeypatch):
    from cognitrix.providers import cli_models

    monkeypatch.setattr(cli_models, 'program', lambda key: '/bin/copilot')
    seen = {}

    def fake_rpc(argv, requests, want, **kw):
        seen.update(kw, argv=argv)
        return {'sessionId': 's1', 'models': {'availableModels': [
            {'modelId': 'auto', 'name': 'Auto'}, {'modelId': 'claude-sonnet-5-5', 'name': 'Claude Sonnet 5.5'}]}}

    monkeypatch.setattr(cli_models, '_rpc', fake_rpc)
    found = cli_models.fetch('copilot-cli')
    assert found.models == ['auto', 'claude-sonnet-5-5'] and found.complete
    # The look-up session is closed again, so Copilot's own session list stays clean.
    assert seen['close_session'] is True and '--acp' in seen['argv']


def test_cli_not_installed_or_signed_out_falls_back(monkeypatch):
    from cognitrix.providers import cli_models, harness

    monkeypatch.setattr(harness, 'find_program', lambda key: None)
    with pytest.raises(cli_models.NotListed):
        live_models.get('codex')


async def test_route_lists_cli_models(monkeypatch):
    from cognitrix.api.routes import providers as routes

    monkeypatch.setattr(routes, '_list_models', lambda p, refresh=False: {'models': [p], 'live': True})
    assert (await routes.provider_models('codex', _ctx=None))['models'] == ['codex']
