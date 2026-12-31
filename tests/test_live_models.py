"""Providers' and coding agent CLIs' live model lists (providers/live_models.py, cli_models.py)."""
import json
import sys
import textwrap
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from cognitrix.providers import catalog, cli_models, live_models

# conftest turns catalog._usable off for every test; these check the real one.
_real_usable = catalog._usable


ADDRESSES = {'google': 'https://generativelanguage.googleapis.com/v1beta/openai/v1',
             'anthropic': 'https://api.anthropic.com/v1'}
KEYS: dict[str, str] = {}
CHANGED: list = []


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(live_models, '_cache_dir', lambda: tmp_path / 'model-lists')
    monkeypatch.setattr(live_models, '_memory', {})
    monkeypatch.setattr(live_models, '_failed', {})
    monkeypatch.setattr(live_models, '_inflight', {})
    monkeypatch.setattr(live_models, '_config', config_for)
    KEYS.clear()
    CHANGED.clear()


def config_for(provider):
    from cognitrix.providers.base import MissingApiKey

    if CHANGED:
        CHANGED.pop(0)()
    key = KEYS.get(provider, 'sk-test')
    if not key:
        raise MissingApiKey(f'Missing api_key for {provider}')
    return {'api_key': key, 'base_url': ADDRESSES.get(provider, f'https://{provider}.test/v1')}


def serve(monkeypatch, pages):
    """pages: url -> json, an httpx.Response, or a list of those (one per call)."""
    seen = []

    def fake_get(url, headers=None, params=None, timeout=None, follow_redirects=None):
        seen.append((url, headers, params))
        body = pages[url]
        if isinstance(body, list):
            body = body.pop(0)
        if isinstance(body, Exception):
            raise body
        if isinstance(body, httpx.Response):
            return body
        return httpx.Response(200, json=body, request=httpx.Request('GET', url))

    monkeypatch.setattr(live_models.httpx, 'get', fake_get)
    return seen


def fetch(provider):
    return live_models.fetch(live_models.target(provider))


# ── API providers ────────────────────────────────────────────────────────


def test_openai_hides_shutting_down_and_non_chat(monkeypatch):
    serve(monkeypatch, {'https://openai.test/v1/models': {'data': [
        {'id': 'gpt-6.2-sol', 'created': 30, 'shutdown_date': None},
        {'id': 'gpt-6.3-astra', 'created': 40, 'shutdown_date': None},
        {'id': 'gpt-4o', 'created': 10, 'shutdown_date': '2027-01-14'},
        {'id': 'whisper-1', 'created': 50, 'shutdown_date': '2027-02-26'},
        {'id': 'text-embedding-3-small', 'created': 60, 'shutdown_date': None},
        {'id': 'gpt-realtime-2', 'created': 61, 'shutdown_date': None},
        {'id': 'gpt-5.5', 'created': 20, 'shutdown_date': None},
        {'id': 'gpt-5.5-2026-04-23', 'created': 21, 'shutdown_date': None},
        {'id': 'gpt-5.2-2025-12-11', 'created': 5, 'shutdown_date': None},
    ]}})
    found = fetch('openai')
    # Newest first; a dated copy goes when its plain name is there.
    assert found.models == ['gpt-6.3-astra', 'gpt-6.2-sol', 'gpt-5.5', 'gpt-5.2-2025-12-11']
    assert found.retired == {'gpt-4o': '2027-01-14'}
    assert found.complete


def test_ids_stay_opaque_and_whole_words_filter(monkeypatch):
    serve(monkeypatch, {'https://ollama.test/v1/models': {'data': [
        {'id': 'models/assistant:latest', 'created': 3},
        {'id': 'assistant:latest', 'created': 2},
        {'id': 'delivery-assistant:latest', 'created': 1},
        {'id': 'whisper-large:latest', 'created': 0},
    ]}})
    found = fetch('ollama')
    # Only Google's ids are resource names; "delivery" isn't "live".
    assert found.models == ['models/assistant:latest', 'assistant:latest', 'delivery-assistant:latest']


def test_anthropic_reads_lifecycle_and_pages(monkeypatch):
    seen = serve(monkeypatch, {'https://api.anthropic.com/v1/models': [
        {'data': [
            {'id': 'claude-fable-5-2', 'display_name': 'Claude Fable 5.2', 'created_at': '2026-11-09T18:30:00Z',
             'lifecycle': 'active', 'deprecated_at': None, 'retires_at': None},
        ], 'has_more': True, 'last_id': 'claude-fable-5-2'},
        {'data': [
            {'id': 'claude-opus-4-5-20251101', 'display_name': 'Claude Opus 4.5', 'created_at': '2025-11-24T00:00:00Z',
             'lifecycle': 'deprecated', 'deprecated_at': '2026-11-23T18:30:00Z', 'retires_at': '2027-01-22T20:00:00Z'},
            {'id': 'claude-sonnet-4-5', 'created_at': '2025-09-01T00:00:00Z',
             'lifecycle': 'deprecated', 'deprecated_at': '2026-11-01T00:00:00Z', 'retires_at': None},
            {'id': 'claude-sonnet-5-5', 'display_name': 'Claude Sonnet 5.5', 'created_at': '2026-09-28T00:00:00Z'},
        ], 'has_more': False},
    ]})
    found = fetch('anthropic')
    assert found.models == ['claude-fable-5-2', 'claude-sonnet-5-5']
    assert found.names['claude-sonnet-5-5'] == 'Claude Sonnet 5.5'
    # The stop date is retires_at only: deprecated without one is hidden, undated.
    assert found.retired == {'claude-opus-4-5-20251101': '2027-01-22', 'claude-sonnet-4-5': ''}
    assert seen[0][1]['x-api-key'] == 'sk-test'
    assert seen[1][2]['after_id'] == 'claude-fable-5-2'


def test_anthropic_gateway_gets_bearer_like_the_key_test(monkeypatch):
    monkeypatch.setitem(ADDRESSES, 'anthropic', 'https://gateway.example/v1')
    seen = serve(monkeypatch, {'https://gateway.example/v1/models': {'data': [{'id': 'claude-custom', 'created': 1}]}})
    found = fetch('anthropic')
    assert found.models == ['claude-custom'] and not found.complete
    assert seen[0][1]['Authorization'] == 'Bearer sk-test' and seen[0][1]['x-api-key'] == 'sk-test'


def test_same_origin_redirect_followed_other_origin_refused(monkeypatch):
    def moved(url, to):
        return httpx.Response(307, headers={'location': to}, request=httpx.Request('GET', url))

    seen = serve(monkeypatch, {
        'https://openai.test/v1/models': moved('https://openai.test/v1/models', '/v1/models/'),
        'https://openai.test/v1/models/': {'data': [{'id': 'gpt-x', 'created': 1}]},
    })
    assert fetch('openai').models == ['gpt-x']
    assert seen[1][1]['Authorization'] == 'Bearer sk-test'

    serve(monkeypatch, {'https://groq.test/v1/models': moved('https://groq.test/v1/models', 'https://evil.example/models')})
    with pytest.raises(live_models.BadList):
        fetch('groq')


def test_google_keeps_generate_content_chat_models(monkeypatch):
    seen = serve(monkeypatch, {'https://generativelanguage.googleapis.com/v1beta/models': {'models': [
        {'name': 'models/gemini-2.5-flash', 'displayName': 'Gemini 2.5 Flash', 'supportedGenerationMethods': ['generateContent']},
        {'name': 'models/gemini-embedding-2', 'supportedGenerationMethods': ['embedContent']},
        {'name': 'models/gemini-3.8-flash-tts', 'supportedGenerationMethods': ['generateContent']},
        {'name': 'models/gemini-4-live', 'supportedGenerationMethods': ['bidiGenerateContent']},
        {'name': 'models/gemini-4-neon', 'displayName': 'Gemini 4 Neon', 'supportedGenerationMethods': ['generateContent']},
    ]}})
    found = fetch('google')
    assert found.models == ['gemini-4-neon', 'gemini-2.5-flash']
    assert found.complete
    # The key goes in a header, never the address (addresses end up in logs).
    assert seen[0][1] == {'x-goog-api-key': 'sk-test'} and 'key' not in (seen[0][2] or {})


def test_google_through_a_proxy_asks_the_proxy(monkeypatch):
    monkeypatch.setitem(ADDRESSES, 'google', 'https://proxy.example/v1')
    seen = serve(monkeypatch, {'https://proxy.example/v1/models': {'data': [
        {'id': 'models/gemini-4-neon', 'created': 2}, {'id': 'gemini-3.8-flash', 'created': 1}]}})
    found = fetch('google')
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
    found = fetch('openrouter')
    assert found.models == ['openai/gpt-6.3-astra']
    assert found.names == {'openai/gpt-6.3-astra': 'OpenAI: GPT-6.3 Astra'}
    assert found.retired == {'z-ai/glm-4.5': '2026-12-31'}
    assert not found.complete
    assert seen[0][1] is None


def test_an_answer_that_is_not_a_list_is_not_saved_as_empty(monkeypatch):
    serve(monkeypatch, {'https://openai.test/v1/models': {'error': 'busy'}})
    with pytest.raises(live_models.BadList):
        live_models.get('openai')
    assert live_models._memory == {}


# ── the cache ────────────────────────────────────────────────────────────


def test_get_caches_saves_and_falls_back(monkeypatch):
    calls = []

    def fake_fetch(t):
        calls.append(t.provider)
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
    def down(t):
        calls.append(t.provider)
        raise httpx.ConnectError('down')

    monkeypatch.setattr(live_models, 'fetch', down)
    stale, live = live_models.get('openai', refresh=True)
    assert not live and stale.models == ['a', 'b'] and calls == ['openai', 'openai']
    out = stale.public(live=live, reason='x')
    assert out['live'] is False and out['complete'] is True and out['retired'] == {'old': '2027-01-01'}
    assert out['fetched_at'] and 'source' not in out

    # A list from another key is never used, saved or not, even after a restart.
    KEYS['openai'] = 'sk-new'
    live_models._memory.clear()
    with pytest.raises(httpx.ConnectError):
        live_models.get('openai')
    assert live_models.retired_ids('openai') == set()


def test_empty_complete_list_and_its_retirements_survive_an_outage(monkeypatch):
    monkeypatch.setattr(live_models, 'fetch', lambda t: live_models.ModelList(
        retired={'gpt-only': '2027-01-01'}, complete=True))
    live_models.get('openai')
    monkeypatch.setattr(live_models, 'fetch', lambda t: (_ for _ in ()).throw(httpx.ConnectError('down')))
    stale, live = live_models.get('openai', refresh=True)
    assert not live and stale.models == [] and stale.complete and stale.retired == {'gpt-only': '2027-01-01'}


def test_settings_changing_mid_fetch_never_saves_under_the_old_key(monkeypatch):
    asked = []

    def fake_fetch(t):
        asked.append(t.key)
        return live_models.ModelList(models=[t.key])

    monkeypatch.setattr(live_models, 'fetch', fake_fetch)
    # The key changes between the look-up and the check after the fetch.
    CHANGED.append(lambda: None)
    CHANGED.append(lambda: KEYS.__setitem__('openai', 'sk-b'))
    found, _ = live_models.get('openai')
    assert found.models == ['sk-test'] and asked == ['sk-test']
    # Nothing kept: back on the first key it asks again, and B's list is never A's.
    KEYS.pop('openai')
    found, _ = live_models.get('openai')
    assert asked == ['sk-test', 'sk-test'] and found.models == ['sk-test']
    KEYS['openai'] = 'sk-b'
    found, _ = live_models.get('openai')
    assert found.models == ['sk-b']


def test_get_without_key_drops_old_list(monkeypatch):
    from cognitrix.providers.base import MissingApiKey

    monkeypatch.setattr(live_models, 'fetch', lambda t: live_models.ModelList(models=['a']))
    live_models.get('groq')
    KEYS['groq'] = ''
    with pytest.raises(MissingApiKey):
        live_models.get('groq')
    assert live_models.retired_ids('groq') == set()


def test_two_engines_sharing_the_folder_keep_both_lists(monkeypatch, tmp_path):
    lists = {'openai': ['gpt-x'], 'google': ['gemini-x']}
    monkeypatch.setattr(live_models, 'fetch', lambda t: live_models.ModelList(models=lists[t.provider]))
    barrier = threading.Barrier(2)
    real_write = live_models._write_disk

    def write(provider, found):
        barrier.wait(timeout=5)
        real_write(provider, found)

    monkeypatch.setattr(live_models, '_write_disk', write)
    threads = [threading.Thread(target=live_models.get, args=(p,)) for p in lists]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    live_models._memory.clear()
    monkeypatch.setattr(live_models, 'fetch', lambda t: (_ for _ in ()).throw(httpx.ConnectError('down')))
    assert live_models.get('openai', refresh=True)[0].models == ['gpt-x']
    assert live_models.get('google', refresh=True)[0].models == ['gemini-x']


def test_agent_with_its_own_key_gets_its_own_list(monkeypatch):
    monkeypatch.setattr('cognitrix.providers.base.assert_key_destination_allowed', lambda url, key: None)
    monkeypatch.setattr(live_models, 'fetch', lambda t: live_models.ModelList(models=[f'{t.base_url}|{t.key}']))
    engine, _ = live_models.get('openai')
    agent = SimpleNamespace(provider='openai', base_url='https://proxy.example/v1', api_key='sk-agent')
    own, _ = live_models.get('openai', llm=agent)
    assert engine.models == ['https://openai.test/v1|sk-test']
    assert own.models == ['https://proxy.example/v1|sk-agent']
    # On another provider the agent's key plays no part.
    other, _ = live_models.get('groq', llm=agent)
    assert other.models == ['https://groq.test/v1|sk-test']


def test_public_cuts_long_open_lists():
    many = live_models.ModelList(models=[f'm{i}' for i in range(500)], names={'m0': 'Zero', 'm499': 'Last'},
                                 fetched_at=time.time())
    out = many.public(live=True)
    assert len(out['models']) == live_models.MAX_SHOWN and out['names'] == {'m0': 'Zero'}
    assert out['complete'] is False


# ── the swarm worker menu ────────────────────────────────────────────────


def test_swarm_catalog_skips_retired_and_missing_from_complete(monkeypatch):
    from cognitrix.providers import backup

    monkeypatch.setattr(backup, '_usable', lambda p: True)
    monkeypatch.setattr(backup, 'known_down', lambda llm: False)
    lists = {'openai': live_models.ModelList(models=['gpt-6.2-sol'], retired={'gpt-5.4-mini': '2027-04-01'}, complete=True),
             'google': live_models.ModelList(models=['gemini-4-carbon'], complete=True),
             'openrouter': live_models.ModelList(models=['google/gemini-4-neon'])}
    monkeypatch.setattr(live_models, 'fetch', lambda t: lists[t.provider])
    for p in lists:
        live_models.get(p)
    assert not _real_usable('openai', 'gpt-5.4-mini')
    assert _real_usable('openai', 'gpt-6.2-sol')
    # Google no longer lists Neon: the direct route goes, OpenRouter's copy stays.
    assert not _real_usable('google', 'gemini-4-neon')
    assert _real_usable('google', 'gemini-4-carbon')
    assert _real_usable('openrouter', 'google/gemini-4-neon')
    # A partial list never rules a model out by its absence.
    assert _real_usable('openrouter', 'x-ai/grok-4.7')


# ── coding agent CLIs ────────────────────────────────────────────────────


def test_cli_lines_parse_plain_listings():
    text = ('Fetching available models...\nAvailable models:\n  - gemini-3.8-flash-medium (default)\n'
            '  * gemini-4-carbon-high\nopencode/big-pickle\nnot a model line here\nError: nothing\n')
    assert [m for m, _n in cli_models._lines(text)] == [
        'gemini-3.8-flash-medium', 'gemini-4-carbon-high', 'opencode/big-pickle']


def fake_cli(tmp_path, name, body):
    """A stand-in CLI: a Python script run as a program."""
    script = tmp_path / f'{name}.py'
    script.write_text(textwrap.dedent(body))
    launcher = tmp_path / name
    launcher.write_text(f'#!/bin/sh\nexec {sys.executable} {script} "$@"\n')
    launcher.chmod(0o755)
    return str(launcher)


@pytest.mark.skipif(sys.platform == 'win32', reason='shell launcher')
def test_codex_waits_for_initialize_then_lists(tmp_path, monkeypatch):
    path = fake_cli(tmp_path, 'codex', '''
        import json, sys, time
        ready = False
        for line in sys.stdin:
            m = json.loads(line)
            if m.get('method') == 'initialize':
                time.sleep(0.3)  # answers late
                ready = True
                print(json.dumps({'id': m['id'], 'result': {}}), flush=True)
            elif m.get('method') == 'initialized':
                pass
            elif m.get('method') == 'model/list':
                if not ready:
                    print(json.dumps({'id': m['id'], 'error': {'message': 'not initialized'}}), flush=True)
                    continue
                print(json.dumps({'method': 'note', 'params': {}}), flush=True)
                print(json.dumps({'id': m['id'], 'result': {'data': [
                    {'model': 'gpt-6.3-astra', 'displayName': 'GPT-6.3-Astra'},
                    {'model': 'gpt-hidden', 'hidden': True},
                    {'model': 'gpt-6.2-sol'}]}}), flush=True)
    ''')
    monkeypatch.setattr(cli_models, 'program', lambda key: path)
    found = cli_models.fetch('codex')
    assert found.models == ['gpt-6.3-astra', 'gpt-6.2-sol'] and found.complete
    assert found.names == {'gpt-6.3-astra': 'GPT-6.3-Astra'}


@pytest.mark.skipif(sys.platform == 'win32', reason='shell launcher')
def test_copilot_acp_waits_lists_and_closes_its_session(tmp_path, monkeypatch):
    log = tmp_path / 'calls.txt'
    path = fake_cli(tmp_path, 'copilot', f'''
        import json, sys, time
        ready = False
        for line in sys.stdin:
            m = json.loads(line)
            open({str(log)!r}, 'a').write(m['method'] + '\\n')
            if m['method'] == 'initialize':
                time.sleep(0.3)
                ready = True
                print(json.dumps({{'jsonrpc': '2.0', 'id': m['id'], 'result': {{
                    'agentCapabilities': {{'sessionCapabilities': {{'close': {{}}}}}}}}}}), flush=True)
            elif m['method'] == 'session/new':
                if not ready:
                    print(json.dumps({{'jsonrpc': '2.0', 'id': m['id'], 'error': {{'message': 'too early'}}}}), flush=True)
                    continue
                print(json.dumps({{'jsonrpc': '2.0', 'id': m['id'], 'result': {{'sessionId': 's1', 'models': {{
                    'availableModels': [{{'modelId': 'auto', 'name': 'Auto'}},
                                        {{'modelId': 'claude-sonnet-5-5', 'name': 'Claude Sonnet 5.5'}}]}}}}}}), flush=True)
            elif m['method'] == 'session/close':
                print(json.dumps({{'jsonrpc': '2.0', 'id': m['id'], 'result': {{}}}}), flush=True)
    ''')
    monkeypatch.setattr(cli_models, 'program', lambda key: path)
    found = cli_models.fetch('copilot-cli')
    assert found.models == ['auto', 'claude-sonnet-5-5'] and found.complete
    assert log.read_text().split() == ['initialize', 'session/new', 'session/close']


@pytest.mark.skipif(sys.platform == 'win32', reason='process groups')
def test_cli_lookup_stops_children_holding_stdout(tmp_path, monkeypatch):
    pid_file = tmp_path / 'worker.pid'
    path = fake_cli(tmp_path, 'opencode', f'''
        import subprocess, sys
        worker = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        open({str(pid_file)!r}, 'w').write(str(worker.pid))
        print('opencode/model-1', flush=True)
        print('openai/gpt-6.2-sol', flush=True)
        sys.stdout.close()
        worker.wait()
    ''')
    monkeypatch.setattr(cli_models, 'program', lambda key: path)
    monkeypatch.setattr(cli_models, 'TIMEOUT', 3)
    with pytest.raises(cli_models.NotListed):
        cli_models.fetch('opencode')  # its main process never ends: out of time
    pid = int(pid_file.read_text())
    import os
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail('the worker the CLI started is still running')
    assert not [t for t in threading.enumerate() if t.name.startswith('Thread') and t.is_alive()
                and 'read' in str(getattr(t, '_target', ''))]


def test_cli_identity_follows_the_sign_in(tmp_path, monkeypatch):
    home = tmp_path / 'codex-home'
    home.mkdir()
    monkeypatch.setenv('CODEX_HOME', str(home))
    monkeypatch.setattr(cli_models, 'program', lambda key: str(tmp_path / 'codex'))
    (tmp_path / 'codex').write_text('x')
    calls = []

    def fake_fetch(key):
        calls.append(key)
        return live_models.ModelList(models=[f'm{len(calls)}'], complete=True)

    monkeypatch.setattr(cli_models, 'fetch', fake_fetch)
    (home / 'auth.json').write_text('{"account": "a"}')
    assert live_models.get('codex')[0].models == ['m1']
    live_models._memory.clear()
    assert live_models.get('codex')[0].models == ['m1']  # saved, same sign-in
    # Another account (or the CLI rewriting its sign-in on a token refresh):
    # the last list is shown, marked as updating, while the new one comes.
    (home / 'auth.json').write_text('{"account": "bb"}')
    shown, live = live_models.get('codex')
    assert shown.models == ['m1'] and shown.updating and live
    assert settle(lambda: live_models.get('codex')[0]).models == ['m2']
    assert live_models.get('codex')[0].updating is False
    (home / 'auth.json').unlink()
    monkeypatch.setattr(cli_models, 'fetch', lambda key: (_ for _ in ()).throw(cli_models.NotListed('signed out')))
    with pytest.raises(cli_models.NotListed):
        live_models.get('codex', refresh=True)


def test_cli_with_unknown_sign_in_is_saved_too(tmp_path, monkeypatch):
    (tmp_path / 'agy').write_text('x')
    monkeypatch.setattr(cli_models, 'program', lambda key: str(tmp_path / 'agy'))
    monkeypatch.setattr(cli_models, 'fetch', lambda key: live_models.ModelList(models=['gemini-x-high']))
    live_models.get('antigravity-cli')
    live_models._memory.clear()
    monkeypatch.setattr(cli_models, 'fetch', lambda key: (_ for _ in ()).throw(cli_models.NotListed('slow')))
    # A restart still has it, even when the CLI can't answer, but as a
    # stand-in: whose sign-in it was can't be told.
    found, live = live_models.get('antigravity-cli', refresh=True)
    assert found.models == ['gemini-x-high'] and not live and found.provisional
    out = found.public(live=live)
    assert out['provisional'] is True and out['complete'] is False and out['retired'] == {}


def test_antigravity_restart_checks_its_saved_list_again(tmp_path, monkeypatch):
    (tmp_path / 'agy').write_text('x')
    monkeypatch.setattr(cli_models, 'program', lambda key: str(tmp_path / 'agy'))
    monkeypatch.setattr(cli_models, 'fetch', lambda key: live_models.ModelList(models=['old-login']))
    live_models.get('antigravity-cli')
    live_models._memory.clear()  # a restart, within ten minutes
    calls = []
    monkeypatch.setattr(cli_models, 'fetch', lambda key: calls.append(key) or live_models.ModelList(models=['new']))
    shown, live = live_models.get('antigravity-cli')
    assert shown.models == ['old-login'] and shown.updating and shown.provisional
    assert settle(lambda: live_models.get('antigravity-cli')[0]).models == ['new']
    assert calls == ['antigravity-cli']
    # Asked again in this run, it's its own list.
    assert not live_models.get('antigravity-cli')[0].provisional


def codex_home(tmp_path, monkeypatch):
    home = tmp_path / 'codex-home'
    home.mkdir()
    monkeypatch.setenv('CODEX_HOME', str(home))
    (tmp_path / 'codex').write_text('x')
    monkeypatch.setattr(cli_models, 'program', lambda key: str(tmp_path / 'codex'))
    return home


def jwt(**claims):
    import base64

    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')
    return f'eyJhbGciOiJub25lIn0.{body}.c2lnbmF0dXJlLWJ5dGVz'


def auth(home, sub, n):
    (home / 'auth.json').write_text(json.dumps({'OPENAI_API_KEY': None, 'last_refresh': f'2026-12-13T0{n}:00:00Z',
        'tokens': {'id_token': jwt(sub=sub, iss='https://auth.openai.com', exp=n),
                   'access_token': jwt(sub=sub, iss='https://auth.openai.com', exp=n + 1),
                   'refresh_token': f'rt_{n}', 'account_id': f'acct-{sub}'}}))


def test_cli_source_follows_the_account_not_a_token_renewal(tmp_path, monkeypatch):
    home = codex_home(tmp_path, monkeypatch)
    auth(home, 'user-a', 1)
    first = live_models.target('codex').source
    auth(home, 'user-a', 2)  # renewed tokens, same account
    (home / 'config.toml').write_text('[projects."/x"]\ntrust_level = "trusted"\n')  # Codex bookkeeping
    assert live_models.target('codex').source == first
    auth(home, 'user-b', 3)
    assert live_models.target('codex').source != first
    auth(home, 'user-a', 4)
    (home / 'config.toml').write_text('model_provider = "oss"\n')  # another setup
    assert live_models.target('codex').source != first


def test_late_result_never_lands_on_a_newer_account(tmp_path, monkeypatch):
    home = codex_home(tmp_path, monkeypatch)
    auth(home, 'user-a', 1)
    gate, started = threading.Event(), threading.Event()

    def fake_fetch(key):
        account = json.loads((home / 'auth.json').read_text())['tokens']['account_id']
        if account == 'acct-user-a':
            started.set()
            gate.wait(5)
        return live_models.ModelList(models=[f'from-{account}'])

    monkeypatch.setattr(cli_models, 'fetch', fake_fetch)
    slow = threading.Thread(target=lambda: live_models.get('codex', refresh=True))
    slow.start()
    assert started.wait(5)
    auth(home, 'user-b', 2)
    assert live_models.get('codex', refresh=True)[0].models == ['from-acct-user-b']
    gate.set()
    slow.join(5)
    live_models._memory.clear()
    found, live = live_models.get('codex')
    assert found.models == ['from-acct-user-b'] and live and not found.updating and not found.provisional


def test_a_token_renewal_mid_listing_still_shares_one_cli_run(tmp_path, monkeypatch):
    home = codex_home(tmp_path, monkeypatch)
    auth(home, 'user-a', 1)
    gate, started = threading.Event(), threading.Event()
    calls = []

    def fake_fetch(key):
        calls.append(key)
        auth(home, 'user-a', 2)  # Codex renews while listing
        started.set()
        gate.wait(5)
        return live_models.ModelList(models=['m1'])

    monkeypatch.setattr(cli_models, 'fetch', fake_fetch)
    first = threading.Thread(target=lambda: live_models.get('codex'))
    first.start()
    assert started.wait(5)
    second = threading.Thread(target=lambda: live_models.get('codex', refresh=True))
    second.start()
    time.sleep(0.05)
    gate.set()
    first.join(5)
    second.join(5)
    assert calls == ['codex']
    assert live_models.get('codex')[0].models == ['m1']


def test_failed_lookup_after_an_account_switch_waits_before_trying_again(tmp_path, monkeypatch):
    home = codex_home(tmp_path, monkeypatch)
    auth(home, 'user-a', 1)
    monkeypatch.setattr(cli_models, 'fetch', lambda key: live_models.ModelList(models=['a']))
    live_models.get('codex')
    auth(home, 'user-b', 2)
    calls = []

    def down(key):
        calls.append(key)
        raise cli_models.NotListed('signed out')

    monkeypatch.setattr(cli_models, 'fetch', down)
    assert live_models.get('codex')[0].provisional
    for _ in range(100):
        if calls and not live_models._inflight:
            break
        time.sleep(0.01)
    for _ in range(3):
        with pytest.raises(live_models.CoolingDown):
            live_models.get('codex')
    assert calls == ['codex']
    # Refresh always tries.
    with pytest.raises(cli_models.NotListed):
        live_models.get('codex', refresh=True)
    assert calls == ['codex', 'codex']


def test_a_worker_that_cannot_start_does_not_block_later_asks(monkeypatch):
    real_start = threading.Thread.start
    failing = [True]

    def start(self):
        if failing and self.name.startswith('model-list-'):
            failing.clear()
            raise RuntimeError("can't start new thread")
        return real_start(self)

    monkeypatch.setattr(threading.Thread, 'start', start)
    monkeypatch.setattr(live_models, 'fetch', lambda t: live_models.ModelList(models=['a']))
    with pytest.raises(RuntimeError):
        live_models.get('openai')
    assert live_models._inflight == {}
    assert live_models.get('openai', refresh=True)[0].models == ['a']


def settle(ask, tries=100):
    """Ask until the answer is no longer an older list being updated."""
    for _ in range(tries):
        found = ask()
        if not found.updating:
            return found
        time.sleep(0.02)
    raise AssertionError('still updating')


def test_an_old_list_comes_back_at_once_while_a_new_one_is_fetched(monkeypatch):
    gate = threading.Event()
    calls = []

    started = threading.Event()

    def fake_fetch(t):
        calls.append(t.provider)
        if len(calls) > 1:
            started.set()
            gate.wait(5)
        return live_models.ModelList(models=[f'm{len(calls)}'])

    monkeypatch.setattr(live_models, 'fetch', fake_fetch)
    assert live_models.get('openai')[0].models == ['m1']
    # Ten minutes on: the picker gets the old list straight away, not an empty wait.
    monkeypatch.setattr(live_models, 'TTL', 0)
    for _ in range(3):
        shown, live = live_models.get('openai')
        assert shown.models == ['m1'] and shown.updating and live
        assert shown.public(live=live)['updating'] is True
    assert started.wait(5)
    assert calls == ['openai', 'openai']  # one background fetch, shared
    # A Refresh while it's still running joins that same fetch.
    joined = []
    refresher = threading.Thread(target=lambda: joined.append(live_models.get('openai', refresh=True)[0].models))
    refresher.start()
    for _ in range(100):
        if any(w for w in live_models._inflight.values()):
            break
        time.sleep(0.01)
    time.sleep(0.05)
    gate.set()
    refresher.join(5)
    assert joined == [['m2']] and calls == ['openai', 'openai']
    # The kept list is not marked as updating.
    assert not live_models._memory[next(iter(live_models._memory))][1].updating


def test_a_failed_background_fetch_shows_the_old_list_as_old(monkeypatch):
    monkeypatch.setattr(live_models, 'fetch', lambda t: live_models.ModelList(models=['a']))
    live_models.get('openai')
    monkeypatch.setattr(live_models, 'TTL', 0)
    calls = []

    def down(t):
        calls.append(1)
        raise httpx.ConnectError('down')

    monkeypatch.setattr(live_models, 'fetch', down)
    assert live_models.get('openai')[0].updating
    found = settle(lambda: live_models.get('openai')[0])
    shown, live = live_models.get('openai')
    assert found.models == shown.models == ['a'] and not live and not shown.updating
    assert calls == [1]  # no new try every time it's asked


def test_a_cli_that_fails_leaves_no_other_sign_ins_list(tmp_path, monkeypatch):
    home = tmp_path / 'codex-home'
    home.mkdir()
    monkeypatch.setenv('CODEX_HOME', str(home))
    (tmp_path / 'codex').write_text('x')
    monkeypatch.setattr(cli_models, 'program', lambda key: str(tmp_path / 'codex'))
    monkeypatch.setattr(cli_models, 'fetch', lambda key: live_models.ModelList(models=['m1']))
    (home / 'auth.json').write_text('{"account": "a"}')
    live_models.get('codex')
    (home / 'auth.json').write_text('{"account": "bb"}')
    monkeypatch.setattr(cli_models, 'fetch', lambda key: (_ for _ in ()).throw(cli_models.NotListed('signed out')))
    assert live_models.get('codex')[0].updating
    for _ in range(100):
        try:
            found = live_models.get('codex')[0]
        except (cli_models.NotListed, live_models.CoolingDown):
            break
        assert found.updating
        time.sleep(0.02)
    else:
        pytest.fail('the other sign-in\'s list stayed')


def test_a_cli_rewriting_its_sign_in_while_listing_keeps_the_list(tmp_path, monkeypatch):
    home = tmp_path / 'codex-home'
    home.mkdir()
    monkeypatch.setenv('CODEX_HOME', str(home))
    (tmp_path / 'codex').write_text('x')
    monkeypatch.setattr(cli_models, 'program', lambda key: str(tmp_path / 'codex'))
    (home / 'auth.json').write_text('{"token": "a"}')
    calls = []

    def fake_fetch(key):
        calls.append(key)
        (home / 'auth.json').write_text('{"token": "refreshed"}')  # as Codex does
        return live_models.ModelList(models=['m1'])

    monkeypatch.setattr(cli_models, 'fetch', fake_fetch)
    live_models.get('codex')
    found, live = live_models.get('codex')
    assert found.models == ['m1'] and live and not found.updating and calls == ['codex']
    # The same when a chat asks with its agent (whose LLM a CLI list ignores).
    agent = SimpleNamespace(provider='codex', base_url='', api_key='')
    live_models.get('codex', refresh=True, llm=agent)
    found, live = live_models.get('codex', llm=agent)
    assert found.models == ['m1'] and not found.updating and calls == ['codex', 'codex']


def test_cli_not_installed_falls_back(monkeypatch):
    from cognitrix.providers import harness

    monkeypatch.setattr(harness, 'find_program', lambda key: None)
    with pytest.raises(cli_models.NotListed):
        live_models.get('codex')


def test_claude_code_is_the_anthropic_list_as_is(monkeypatch):
    calls = []

    def fake_fetch(t):
        calls.append(t.provider)
        if len(calls) > 2:
            raise httpx.ConnectError('down')
        return live_models.ModelList(models=['claude-new', 'other'] if len(calls) == 2 else ['claude-a'],
                                     retired={'claude-old': '2027-01-22'}, complete=True)

    monkeypatch.setattr(live_models, 'fetch', fake_fetch)
    first, live = live_models.get('claude-code')
    assert live and first.models == ['claude-a'] and first.retired == {'claude-old': '2027-01-22'}
    assert not first.complete  # the CLI takes aliases too
    # Refresh goes through to Anthropic, and an outage stays an outage.
    second, live = live_models.get('claude-code', refresh=True)
    assert live and second.models == ['claude-new'] and calls == ['anthropic', 'anthropic']
    third, live = live_models.get('claude-code', refresh=True)
    assert not live and third.fetched_at == second.fetched_at and third.retired == {'claude-old': '2027-01-22'}
    assert live_models.retired_ids('claude-code') == {'claude-old'}


def test_claude_code_cached_preserves_claude_models_and_names(monkeypatch):
    assert live_models._claude_code_cached() is None

    monkeypatch.setattr(live_models, 'fetch', lambda t: live_models.ModelList(
        models=['claude-opus-5-6', 'other-vendor-1', 'claude-sonnet-5-6'],
        names={
            'claude-opus-5-6': 'Claude Opus 5.6',
            'other-vendor-1': 'Other Vendor',
            'claude-sonnet-5-6': 'Claude Sonnet 5.6',
        },
        retired={'claude-old-3': '2027-01-22', 'other-retired': '2027-02-01'},
        complete=True,
    ))
    anth, _ = live_models.get('anthropic')

    cached = live_models._current('claude-code')
    assert cached is not None
    assert cached.provider == 'claude-code'
    assert cached.models == ['claude-opus-5-6', 'claude-sonnet-5-6']
    assert cached.names == {
        'claude-opus-5-6': 'Claude Opus 5.6',
        'claude-sonnet-5-6': 'Claude Sonnet 5.6',
    }
    assert cached.retired == {'claude-old-3': '2027-01-22'}
    assert cached.complete is False
    assert cached.fetched_at == anth.fetched_at
    assert cached.source == anth.source

    # retired_ids and unavailable keep identical semantics (partial list: aliases stay allowed).
    assert live_models.retired_ids('claude-code') == {'claude-old-3'}
    assert live_models.unavailable('claude-code', 'claude-old-3') is True
    assert live_models.unavailable('claude-code', 'other-retired') is False
    assert live_models.unavailable('claude-code', 'sonnet') is False


def test_current_marks_unverified_disk_only_cache_as_provisional(tmp_path, monkeypatch):
    (tmp_path / 'agy').write_text('x')
    monkeypatch.setattr(cli_models, 'program', lambda key: str(tmp_path / 'agy'))
    monkeypatch.setattr(
        cli_models,
        'fetch',
        lambda key: live_models.ModelList(
            models=['gemini-4-neon-high'],
            names={'gemini-4-neon-high': 'Gemini 4 Neon (High)'},
            retired={'gemini-3.8-flash-medium': '2026-12-01'},
            complete=True,
        ),
    )

    live_models.get('antigravity-cli')
    in_mem = live_models._current('antigravity-cli')
    assert in_mem is not None
    assert in_mem.provisional is False
    assert in_mem.public(live=True)['complete'] is True
    assert live_models.retired_ids('antigravity-cli') == {'gemini-3.8-flash-medium'}
    assert live_models.unavailable('antigravity-cli', 'gemini-3.8-flash-medium') is True

    # Simulate an engine restart (memory cleared, disk cache remains) for an
    # unverified CLI sign-in: _current must mark it provisional so callers
    # never trust it to hide built-in models or mark models retired.
    live_models._memory.clear()
    from_disk = live_models._current('antigravity-cli')
    assert from_disk is not None
    assert from_disk.provisional is True
    assert from_disk.models == ['gemini-4-neon-high']
    pub = from_disk.public(live=True)
    assert pub['provisional'] is True
    assert pub['complete'] is False
    assert pub['retired'] == {}
    assert live_models.retired_ids('antigravity-cli') == set()
    assert live_models.unavailable('antigravity-cli', 'gemini-3.8-flash-medium') is False


# ── the route ────────────────────────────────────────────────────────────


async def test_route_runs_no_host_cli_on_a_shared_server(monkeypatch):
    from cognitrix.api.routes import providers as routes
    from cognitrix.tools import utils

    ran = []
    monkeypatch.setattr(routes, '_list_models', lambda *a, **k: ran.append(a) or {'models': ['x'], 'live': True})
    monkeypatch.setattr(utils, 'signed_in_host_process_mode', lambda: utils.HostProcessMode.DENY)
    for provider in ('codex', 'claude-code', 'copilot-cli'):
        for refresh in (False, True):
            out = await routes.provider_models(provider, refresh=refresh, _ctx=None)
            assert out['models'] == [] and out['live'] is False
    assert ran == []
    # API providers still list there.
    assert (await routes.provider_models('openai', _ctx=None))['models'] == ['x']
    # The desktop app's own engine runs them.
    monkeypatch.setattr(utils, 'signed_in_host_process_mode', lambda: utils.HostProcessMode.TRUSTED_LOCAL)
    assert (await routes.provider_models('codex', _ctx=None))['models'] == ['x']


async def test_route_says_why_a_list_is_old(monkeypatch):
    from cognitrix.api.routes import providers as routes

    monkeypatch.setattr(live_models, 'get', lambda p, **k: (live_models.ModelList(models=['a'], fetched_at=1.0), False))
    out = await routes.provider_models('openai', _ctx=None)
    assert out['live'] is False and out['reason'] == "Couldn't update the OpenAI list" and out['fetched_at']
    json.dumps(out)


async def test_plan_list_falls_back_only_for_the_same_connected_plan(monkeypatch):
    from cognitrix.api.routes import providers as routes
    from cognitrix.providers import chatgpt_plan

    monkeypatch.setattr(routes, '_models_cache', {})
    plan = ['sub-a|owner|client']
    monkeypatch.setattr(chatgpt_plan, 'session_key', lambda: plan[0])
    up = [True]

    async def list_models():
        if not up[0]:
            raise RuntimeError('down')
        return [{'slug': 'gpt-plan-only'}]

    monkeypatch.setattr(chatgpt_plan, 'list_models', list_models)
    assert (await routes.provider_models('chatgpt', _ctx=None))['models'] == ['gpt-plan-only']
    monkeypatch.setattr(routes, '_MODELS_TTL', -1)
    up[0] = False
    # Same plan, not reachable now: its last list, dated (so it isn't called built-in).
    out = await routes.provider_models('chatgpt', _ctx=None)
    assert out['models'] == ['gpt-plan-only'] and out['live'] is False and out['fetched_at']
    # Expired session, or another account: nothing of the first plan's.
    for other in ('', 'sub-b|owner|client'):
        plan[0] = other
        out = await routes.provider_models('chatgpt', _ctx=None)
        assert out['models'] == [] and 'fetched_at' not in out
