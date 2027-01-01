"""Wave 5 unit tests: Keyless Web Search, Local Offline TTS, Classic Live Voice,
Staged-Image CLI Vision (vision_loop & quick_ask /show)."""
from __future__ import annotations

import base64
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cognitrix.providers.side import HeadlessHarnessLLM
from cognitrix.tools.base import ToolManager, clear_tool_cache
from cognitrix.tools.utils import ToolOutcome
from cognitrix.utils.llm_response import LLMResponse


@pytest.fixture(autouse=True)
def _reset_tools():
    clear_tool_cache()
    yield
    clear_tool_cache()


# ---------------------------------------------------------------------------
# 1. Keyless Web Search (SearXNG + DuckDuckGo HTML/Lite + Brave/Tavily primary)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_falls_back_to_searxng_when_brave_key_missing(monkeypatch):
    monkeypatch.delenv('BRAVE_SEARCH_API_KEY', raising=False)
    monkeypatch.setenv('COGNITRIX_SEARXNG_URL', 'https://search.local.example/')
    captured = {}

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                'results': [
                    {
                        'title': 'Cognitrix <b>Docs</b>',
                        'content': 'Harness-only mode overview &amp; guide.',
                        'url': 'https://docs.cognitrix.dev/harness',
                    },
                    {
                        'title': 'SearXNG Result 2',
                        'snippet': 'Second item snippet.',
                        'url': 'https://example.org/two',
                    },
                ]
            }

    def fake_get(url, *, params, headers, timeout, **_kw):
        captured.update(url=url, params=params, headers=headers, timeout=timeout)
        return _Resp()

    monkeypatch.setattr(requests, 'get', fake_get)

    res = await ToolManager.get_by_name('Search').run(query='cognitrix harness', max_results=5)
    assert res.outcome is None
    assert captured['url'] == 'https://search.local.example/search'
    assert captured['params'] == {'q': 'cognitrix harness', 'format': 'json'}
    assert '1. Cognitrix Docs' in res.content
    assert 'Harness-only mode overview & guide.' in res.content
    assert 'URL: https://docs.cognitrix.dev/harness' in res.content
    assert '2. SearXNG Result 2' in res.content


@pytest.mark.asyncio
async def test_search_falls_back_to_duckduckgo_html_when_keyless(monkeypatch):
    monkeypatch.delenv('BRAVE_SEARCH_API_KEY', raising=False)
    monkeypatch.delenv('COGNITRIX_SEARXNG_URL', raising=False)
    captured = {}

    ddg_html = """
    <html><body>
      <div class="result results_links">
        <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Falpha&amp;rut=abc">
          Alpha <b>Title</b>
        </a>
        <a class="result__snippet">First snippet with &amp; unicode — ok.</a>
      </div>
      <div class="result results_links">
        <a class="result__a" href="https://duckduckgo.com/y.js?ad=1">Sponsored Ad</a>
        <a class="result__snippet">Should be skipped</a>
      </div>
      <div class="result results_links">
        <a class="result__a" href="https://example.com/beta">Beta Page</a>
        <div class="result__snippet">Second clean snippet.</div>
      </div>
    </body></html>
    """

    class _Resp:
        text = ddg_html

        def raise_for_status(self):
            return None

    def fake_get(url, *, params, headers, timeout, **_kw):
        captured.update(url=url, params=params, headers=headers, timeout=timeout)
        return _Resp()

    monkeypatch.setattr(requests, 'get', fake_get)

    res = await ToolManager.get_by_name('Search').run(query='alpha beta', max_results=5)
    assert res.outcome is None
    assert captured['url'] == 'https://html.duckduckgo.com/html/'
    assert captured['params'] == {'q': 'alpha beta'}
    assert '1. Alpha Title' in res.content
    assert 'First snippet with & unicode — ok.' in res.content
    assert 'URL: https://example.com/alpha' in res.content
    assert '2. Beta Page' in res.content
    assert 'URL: https://example.com/beta' in res.content
    assert 'Sponsored Ad' not in res.content


@pytest.mark.asyncio
async def test_tavily_search_falls_back_to_searxng_and_duckduckgo(monkeypatch):
    monkeypatch.delenv('TAVILY_API_KEY', raising=False)
    monkeypatch.setenv('COGNITRIX_SEARXNG_URL', 'http://localhost:8888')

    class _SearxResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {'results': [{'title': 'Local SearX', 'content': 'From SearXNG', 'url': 'https://searx.example/1'}]}

    monkeypatch.setattr(requests, 'get', lambda *a, **kw: _SearxResp())
    res1 = await ToolManager.get_by_name('Tavily Search').run(query='local searx', max_results=3)
    assert res1.outcome is None
    assert 'Local SearX' in res1.content
    assert 'URL: https://searx.example/1' in res1.content

    # Without SearXNG, falls back to DuckDuckGo Lite markup too.
    monkeypatch.delenv('COGNITRIX_SEARXNG_URL', raising=False)
    lite_html = """
    <table>
      <tr><td><a class="result-link" href="https://lite.example/item">Lite Result</a></td></tr>
      <tr><td class="result-snippet">Lite snippet text.</td></tr>
    </table>
    """

    class _DdgLiteResp:
        text = lite_html

        def raise_for_status(self):
            return None

    monkeypatch.setattr(requests, 'get', lambda *a, **kw: _DdgLiteResp())
    res2 = await ToolManager.get_by_name('Tavily Search').run(query='ddg lite test', max_results=3)
    assert res2.outcome is None
    assert 'Lite Result' in res2.content
    assert 'Lite snippet text.' in res2.content
    assert 'URL: https://lite.example/item' in res2.content


@pytest.mark.asyncio
async def test_search_keeps_brave_primary_when_key_present(monkeypatch):
    monkeypatch.setenv('BRAVE_SEARCH_API_KEY', 'brave-primary-key')
    monkeypatch.setenv('COGNITRIX_SEARXNG_URL', 'https://should-not-be-used.local')
    called_url = []

    class _BraveResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {'web': {'results': [{'title': 'Brave Hit', 'description': 'Primary', 'url': 'https://brave.test'}]}}

    def fake_get(url, **kw):
        called_url.append(url)
        return _BraveResp()

    monkeypatch.setattr(requests, 'get', fake_get)
    res = await ToolManager.get_by_name('Search').run(query='primary test', max_results=2)
    assert res.outcome is None
    assert called_url == ['https://api.search.brave.com/res/v1/web/search']
    assert 'Brave Hit' in res.content


@pytest.mark.asyncio
async def test_keyless_search_reports_http_errors_as_tool_failure(monkeypatch):
    monkeypatch.delenv('BRAVE_SEARCH_API_KEY', raising=False)
    monkeypatch.delenv('COGNITRIX_SEARXNG_URL', raising=False)
    resp = requests.Response()
    resp.status_code = 503
    resp.url = 'https://html.duckduckgo.com/html/'
    monkeypatch.setattr(requests, 'get', lambda *a, **kw: resp)

    res = await ToolManager.get_by_name('Search').run(query='ddg down', max_results=3)
    assert res.outcome is not None
    assert res.outcome.status == 'error'
    assert res.outcome.error.code == 'duckduckgo_search_http_error'
    assert '503' in res.outcome.text


# ---------------------------------------------------------------------------
# 2. Local Offline TTS (kokoro_onnx, piper, espeak, audio.py, meetings/voice.py)
# ---------------------------------------------------------------------------


def _sample_wav(samples: int = 800, rate: int = 24000) -> bytes:
    from cognitrix.providers.speech import pcm_to_wav

    return pcm_to_wav(b'\x00\x00' * samples, sample_rate=rate)


def test_local_tts_provider_registered_with_needs_key_false():
    from cognitrix.providers import speech

    assert 'local' in speech.SPEECH_PROVIDERS
    assert speech.SPEECH_PROVIDERS['local'].needs_key is False
    assert speech.SPEECH_PROVIDERS['openai'].needs_key is True


@pytest.mark.asyncio
async def test_local_tts_kokoro_onnx_synthesizes_wav(monkeypatch):
    from cognitrix.providers import speech
    from cognitrix.providers.transcription import parse_wav

    seen = {}

    class _FakeKokoro:
        def __init__(self, model_path, voices_path):
            seen['init'] = (model_path, voices_path)

        def create(self, text, *, voice, speed, lang):
            seen['create'] = (text, voice, speed, lang)
            return ([0.0, 0.25, -0.25, 0.5] * 200, 24000)

    fake_mod = types.ModuleType('kokoro_onnx')
    fake_mod.Kokoro = _FakeKokoro  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, 'kokoro_onnx', fake_mod)
    monkeypatch.setattr(speech, '_piper_binary', lambda: None)
    monkeypatch.setattr(speech, '_espeak_binary', lambda: None)

    assert speech.local_tts_backend() == 'kokoro'
    assert speech.speech_provider_ready('local') is True
    assert 'af_heart' in speech.voices_for('local')

    audio, mime = await speech.speak('Hello offline world.', provider='local', voice='af_bella', api_key='')
    assert mime == 'audio/wav'
    info = parse_wav(audio)
    assert info is not None and info.sample_rate == 24000
    assert seen['create'][0] == 'Hello offline world.'
    assert seen['create'][1] == 'af_bella'


@pytest.mark.asyncio
async def test_local_tts_piper_cli_synthesizes_wav(monkeypatch):
    from cognitrix.providers import speech
    from cognitrix.providers.transcription import parse_wav

    monkeypatch.setattr(speech, '_kokoro_available', lambda: False)
    monkeypatch.setattr(speech, '_piper_binary', lambda: '/usr/local/bin/piper')
    monkeypatch.setattr(speech, '_espeak_binary', lambda: None)

    captured = {}

    def fake_run(argv, *, input, capture_output, timeout, env=None, **_kw):
        captured['argv'] = list(argv)
        captured['input'] = input
        out_idx = argv.index('--output_file') + 1
        Path(argv[out_idx]).write_bytes(_sample_wav(400, 22050))
        return SimpleNamespace(returncode=0, stdout=b'', stderr=b'')

    monkeypatch.setattr(speech.subprocess, 'run', fake_run)
    assert speech.local_tts_backend() == 'piper'

    audio, mime = await speech.speak('Piper speaks clearly.', provider='local', api_key='')
    assert mime == 'audio/wav'
    info = parse_wav(audio)
    assert info is not None and info.sample_rate == 22050
    assert captured['argv'][0] == '/usr/local/bin/piper'
    assert captured['input'] == b'Piper speaks clearly.'


@pytest.mark.asyncio
async def test_local_tts_espeak_cli_synthesizes_wav(monkeypatch):
    from cognitrix.providers import speech
    from cognitrix.providers.transcription import parse_wav

    monkeypatch.setattr(speech, '_kokoro_available', lambda: False)
    monkeypatch.setattr(speech, '_piper_binary', lambda: None)
    monkeypatch.setattr(speech, '_espeak_binary', lambda: '/usr/bin/espeak-ng')

    captured = {}

    def fake_run(argv, *, input, capture_output, timeout, env=None, **_kw):
        captured['argv'] = list(argv)
        captured['input'] = input
        out_idx = argv.index('-w') + 1
        Path(argv[out_idx]).write_bytes(_sample_wav(300, 16000))
        return SimpleNamespace(returncode=0, stdout=b'', stderr=b'')

    monkeypatch.setattr(speech.subprocess, 'run', fake_run)
    assert speech.local_tts_backend() == 'espeak'

    audio, mime = await speech.speak('Espeak fallback.', provider='local', voice='en-us', api_key='')
    assert mime == 'audio/wav'
    info = parse_wav(audio)
    assert info is not None and info.sample_rate == 16000
    assert captured['argv'][0] == '/usr/bin/espeak-ng'
    assert '-v' in captured['argv'] and 'en-us' in captured['argv']
    assert '--stdin' in captured['argv']
    assert captured['input'] == b'Espeak fallback.'


@pytest.mark.asyncio
async def test_audio_routes_and_meetings_voice_use_local_tts_without_api_keys(monkeypatch):
    from cognitrix.api.routes import audio
    from cognitrix.meetings import voice
    from cognitrix.providers import speech

    async def no_row(_user_key):
        return None

    monkeypatch.setattr(audio, '_load', no_row)
    monkeypatch.setattr(audio, 'server_key', lambda _p: '')
    monkeypatch.setattr(speech, '_kokoro_available', lambda: False)
    monkeypatch.setattr(speech, '_piper_binary', lambda: '/usr/bin/piper')
    monkeypatch.setattr(speech, '_espeak_binary', lambda: None)

    ctx = SimpleNamespace(user=SimpleNamespace(id='u-local', name='Local User'))
    options = await audio.speech_options(ctx)
    by_id = {p['id']: p for p in options['providers']}
    assert by_id['local']['ready'] is True
    assert by_id['local']['needs_key'] is False
    assert by_id['local']['local']['backend'] == 'piper'
    assert by_id['openai']['ready'] is False

    # POST /audio/speech auto-selects 'local' when no cloud key is present.
    called = {}

    async def fake_speak(text, *, provider, voice='', api_key=''):
        called.update(text=text, provider=provider, voice=voice, api_key=api_key)
        return _sample_wav(200), 'audio/wav'

    monkeypatch.setattr(audio, 'speak', fake_speak)
    audio._recent_speech.clear()
    resp = await audio.create_speech(audio.SpeechRequest(text='Hello local'), ctx)
    assert resp.media_type == 'audio/wav'
    assert resp.body.startswith(b'RIFF')
    assert called == {'text': 'Hello local', 'provider': 'local', 'voice': '', 'api_key': ''}

    # meetings/voice.py: voices_for() resolves local reader without API keys, and Mouth.say() speaks.
    settings = SimpleNamespace(
        speech_provider='', speech_voice='', realtime_provider='', realtime_voice='', realtime_model='',
    )
    reader, talker = await voice.voices_for('u-local', settings)
    assert bool(reader) is True
    assert reader.provider == 'local'
    assert reader.api_key == ''
    assert not talker

    played_payloads = []

    class _FakeDesk:
        screen = SimpleNamespace()

        async def do(self, fn, *args):
            return 'on'

        async def audio(self, method, action, body=None):
            played_payloads.append((method, action, body))
            return {'ok': True}

    monkeypatch.setattr(speech, 'speak', fake_speak)
    mouth = voice.Mouth(_FakeDesk(), SimpleNamespace(mic='manual', stop_on_talk=True), reader, talker)
    spoken = await mouth.say('Meeting update ready.')
    assert spoken.how == 'voice'
    assert spoken.text == 'Meeting update ready.'
    assert len(played_payloads) == 1
    assert played_payloads[0][1] == 'say'
    assert played_payloads[0][2]['suffix'] == '.wav'


# ---------------------------------------------------------------------------
# 3. Classic Live Voice Fallback (sessions/live_voice.py & api/routes/live_voice.py)
# ---------------------------------------------------------------------------


def _live_voice_client(monkeypatch, *, reader_provider='', talker_provider='', talker_key='',
                       stt_provider='local', stt_model='base', stt_ready=True):
    from cognitrix.api.routes import audio
    from cognitrix.api.routes import live_voice as routes
    from cognitrix.common.security import AuthContext, get_auth_context, jwt_only
    from cognitrix.meetings import voice
    from cognitrix.providers import speech, transcription

    async def fake_voices_for(_user_id, _settings):
        reader = voice.Voice(reader_provider, '' if reader_provider == 'local' else 'k', 'default') if reader_provider else voice.Voice()
        talker = voice.Voice(talker_provider, talker_key, 'Kore', 'gemini-4-live') if talker_key else voice.Voice()
        return reader, talker

    async def fake_load(_user_key):
        return None

    monkeypatch.setattr(speech, 'local_tts_backend', lambda: 'piper' if reader_provider == 'local' else '')
    monkeypatch.setattr(voice, 'voices_for', fake_voices_for)
    monkeypatch.setattr(audio, '_load', fake_load)
    monkeypatch.setattr(audio, '_effective', lambda _row: (stt_provider, stt_model, ''))
    monkeypatch.setattr(transcription, 'provider_ready', lambda p, k: bool(stt_ready and p))
    routes._starts.clear()

    app = FastAPI()
    app.include_router(routes.live_voice_api)
    ctx = AuthContext(user=SimpleNamespace(id='u-live', name='Amos'))
    app.dependency_overrides[jwt_only] = lambda: ctx
    app.dependency_overrides[get_auth_context] = lambda: ctx
    return TestClient(app)


def test_live_voice_route_returns_classic_mode_when_realtime_keys_absent(monkeypatch):
    client = _live_voice_client(
        monkeypatch,
        reader_provider='local',
        talker_provider='',
        talker_key='',
        stt_provider='local',
        stt_model='base',
        stt_ready=True,
    )
    res = client.post('/audio/live', json={'desktop_mode': False})
    assert res.status_code == 200
    body = res.json()
    assert body['mode'] == 'classic'
    assert body['path'] == ''
    assert body['provider'] == 'classic'
    assert body['stt_provider'] == 'local'
    assert body['stt_model'] == 'base'
    assert body['stt_ready'] is True
    assert body['tts_provider'] == 'local'
    assert 'classic' in body['reason'].lower()


def test_live_voice_route_classic_mode_falls_back_to_browser_tts_and_unready_stt(monkeypatch):
    client = _live_voice_client(
        monkeypatch,
        reader_provider='',
        talker_provider='',
        talker_key='',
        stt_provider='',
        stt_model='',
        stt_ready=False,
    )
    res = client.post('/audio/live', json={})
    assert res.status_code == 200
    body = res.json()
    assert body['mode'] == 'classic'
    assert body['stt_ready'] is False
    assert body['tts_provider'] == 'browser'


def test_live_voice_route_still_returns_realtime_when_key_present(monkeypatch):
    client = _live_voice_client(
        monkeypatch,
        reader_provider='local',
        talker_provider='google',
        talker_key='g-key',
    )
    res = client.post('/audio/live', json={})
    assert res.status_code == 200
    body = res.json()
    assert body['mode'] == 'realtime'
    assert body['provider'] == 'google'
    assert body['path'].startswith('audio/live/socket?ticket=')


# ---------------------------------------------------------------------------
# 4. Vision Loop: HeadlessHarnessLLM fallback + staged image passing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vision_loop_resolves_headless_cli_and_stages_screenshot_images(monkeypatch):
    from cognitrix.computer import vision_loop
    from cognitrix.providers import harness, side

    headless = HeadlessHarnessLLM('claude-code', 'claude-haiku-5-5', tier='fast')
    monkeypatch.setattr(side, 'background_llm', lambda llm: (headless, ''))

    cli_parent = SimpleNamespace(provider='claude-code', model='claude-sonnet-5-6')
    resolved = vision_loop.resolve_fast_hands_llm(cli_parent)
    assert resolved is headless
    assert resolved.is_headless_harness is True
    assert resolved.tier == 'fast'

    # Now verify _default_vision_call stages the screenshot via complete_headless(images=[...])
    # rather than dumping raw base64 into prompt text.
    captured = {}

    async def fake_complete_headless(provider, model, prompt, *, system='', json_mode=False, images=None, **kw):
        captured.update(
            provider=provider,
            model=model,
            prompt=prompt,
            system=system,
            json_mode=json_mode,
            images=images,
        )
        return LLMResponse(chunks=[json.dumps({'action': 'done', 'summary': 'Clicked Save'})])

    monkeypatch.setattr(harness, 'complete_headless', fake_complete_headless)

    runner = vision_loop.FastHandsRunner(llm=cli_parent)
    png_b64 = base64.b64encode(b'\x89PNG\r\n\x1a\nfake').decode('ascii')
    obs = {
        'goal': 'Click Save',
        'window_title': 'Editor',
        'window_id': 7,
        'step': 1,
        'max_steps': 5,
        'pacing': 'balanced',
        'max_batch_steps': 3,
        'controls_text': '[0] Button "Save" at (100, 40)',
        'image_b64': png_b64,
        'image_mime': 'image/png',
        'image_size': (800, 600),
        'history': [],
    }
    resp = await runner._default_vision_call(obs)
    action = vision_loop.parse_vision_action(resp)
    assert action.action == 'done'
    assert action.summary == 'Clicked Save'
    assert captured['provider'] == 'claude-code'
    assert captured['model'] == 'claude-haiku-5-5'
    assert captured['json_mode'] is True
    assert captured['images'] == [f'data:image/png;base64,{png_b64}']
    assert png_b64 not in captured['prompt']
    assert '[an image]' not in captured['prompt']


@pytest.mark.asyncio
async def test_vision_loop_no_vision_model_includes_actionable_fallback_guidance(monkeypatch):
    from cognitrix.computer import vision_loop
    from cognitrix.providers import side
    from cognitrix.tools import vision_loop as vision_loop_tool

    monkeypatch.setattr(side, 'background_llm', lambda llm: (None, 'no cli or api'))
    cli_parent = SimpleNamespace(provider='claude-code', model='claude-sonnet-5-6')
    assert vision_loop.resolve_fast_hands_llm(cli_parent) is None

    runner = vision_loop.FastHandsRunner(llm=cli_parent)
    decision = await runner._default_vision_call({
        'goal': 'Click Save',
        'window_title': 'Editor',
        'window_id': 7,
        'step': 1,
        'max_steps': 5,
        'pacing': 'balanced',
        'max_batch_steps': 3,
        'controls_text': '',
    })
    assert decision['action'] == 'escalate'
    assert 'look_at_window' in decision['reason']
    assert 'run_action_plan' in decision['reason']

    outcome = vision_loop_tool._build_outcome(
        vision_loop.VisionLoopResult(status='escalated', escalation_reason=decision['reason']),
        secrets=[],
    )
    assert outcome.status == 'error'
    assert 'look_at_window' in outcome.text
    assert 'run_action_plan' in outcome.text


# ---------------------------------------------------------------------------
# 5. Quick Ask: resolve_quick_ask_llm & _run_direct_show HeadlessHarnessLLM staging
# ---------------------------------------------------------------------------


def test_resolve_quick_ask_llm_uses_headless_harness_for_cli_only_setup(monkeypatch):
    from cognitrix.providers import backup, catalog, side
    from cognitrix.sessions import quick_ask as qa

    monkeypatch.setattr(qa, 'fast_model_enabled', lambda: True)
    monkeypatch.setattr(qa, 'quick_ask_model_override', lambda: '')
    monkeypatch.setattr(backup, '_usable', lambda _p: False)
    monkeypatch.setattr(catalog, '_signed_in', lambda _p: False)
    monkeypatch.setattr(catalog, 'allowed', lambda _p, _r=None: True)

    headless = HeadlessHarnessLLM('codex', 'gpt-5.4-mini', tier='fast')
    monkeypatch.setattr(
        side,
        '_resolve_headless_cli_llm',
        lambda llm, **kw: (headless, ''),
    )

    cli_agent = SimpleNamespace(llm=SimpleNamespace(provider='codex', model='gpt-6.3-astra', reasoning_effort='high'))
    resolved, used_fast = qa.resolve_quick_ask_llm(cli_agent, mode='auto', is_main=True)
    assert used_fast is True
    assert resolved is headless
    assert resolved.is_headless_harness is True
    assert resolved.tier == 'fast'


@pytest.mark.asyncio
async def test_quick_ask_direct_show_stages_screenshot_with_headless_harness(monkeypatch):
    from cognitrix.computer import vision_loop
    from cognitrix.providers import harness
    from cognitrix.sessions import quick_ask as qa
    from cognitrix.tools import computer as computer_tools
    from cognitrix.tools import misc as misc_tools

    fake_png_bytes = b'\x89PNG\r\n\x1a\nshow'
    fake_img_uri = 'data:image/png;base64,' + base64.b64encode(fake_png_bytes).decode('ascii')

    async def fake_look_at_window(*, window_id, computer, parent):
        misc_tools.queue_image(fake_img_uri)
        return ToolOutcome.success('Window: Settings\n[0] Button "Voice" at (240, 120)')

    shown_args = {}

    async def fake_show_on_screen(*, parent, **kwargs):
        shown_args.update(kwargs)
        return ToolOutcome.success('Highlighted Voice.')

    captured = {}

    async def fake_complete_headless(provider, model, prompt, *, system='', json_mode=False, images=None, **kw):
        captured.update(provider=provider, model=model, prompt=prompt, json_mode=json_mode, images=images)
        return LLMResponse(chunks=[json.dumps({
            'kind': 'highlight',
            'x': 200,
            'y': 100,
            'width': 90,
            'height': 36,
            'label': 'Voice',
            'summary': 'Voice settings button is highlighted.',
        })])

    headless = HeadlessHarnessLLM('claude-code', 'claude-haiku-5-5', tier='fast')
    monkeypatch.setattr(qa, '_lookup_driver_window', lambda wid: (None, False))
    monkeypatch.setattr(computer_tools, 'look_at_window', fake_look_at_window)
    monkeypatch.setattr(qa, '_run_show_on_screen', fake_show_on_screen)
    monkeypatch.setattr(vision_loop, 'resolve_fast_hands_llm', lambda llm: headless)
    monkeypatch.setattr(harness, 'complete_headless', fake_complete_headless)

    cli_agent = SimpleNamespace(
        name='Assistant',
        llm=SimpleNamespace(provider='claude-code', model='claude-sonnet-5-6'),
    )
    outcome = await qa._run_direct_show(cli_agent, 42, 'Show me the Voice button', fast_llm=None)
    assert outcome.status == 'success'
    assert captured['provider'] == 'claude-code'
    assert captured['json_mode'] is True
    assert captured['images'] == [fake_img_uri]
    assert fake_img_uri not in captured['prompt']
    assert '[an image]' not in captured['prompt']
    assert shown_args['kind'] == 'highlight'
    assert shown_args['x'] == 200.0
    assert shown_args['y'] == 100.0
    assert shown_args['window_id'] == 42


# ---------------------------------------------------------------------------
# Audit regression tests: Findings 2, 6, 7
# ---------------------------------------------------------------------------


def test_piper_and_local_voice_reject_path_traversal_and_flags(tmp_path, monkeypatch):
    from cognitrix.config import settings
    from cognitrix.providers import speech

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(speech, '_piper_binary', lambda: '/usr/local/bin/piper')

    for bad in ('/tmp/evil.onnx', '../evil.onnx', '-flag', '--model=x', 'sub/dir.onnx'):
        assert speech.voice_allowed('local', bad) is False
        assert speech._ESPEAK_VOICE_RE.match(bad) is None
        with pytest.raises(speech.SpeechError):
            speech._speak_piper_sync('hello', bad, '')
        with pytest.raises(speech.SpeechError):
            speech._speak_piper_sync('hello', 'default', bad)

    # Symlink escaping tts_dir is also rejected.
    tts_dir = tmp_path / 'tts'
    tts_dir.mkdir()
    outside = tmp_path / 'outside.onnx'
    outside.write_bytes(b'fake')
    escaped = tts_dir / 'link.onnx'
    escaped.symlink_to(outside)
    with pytest.raises(speech.SpeechError):
        speech._speak_piper_sync('hello', 'link.onnx', '')

    # Legitimate .onnx inside tts_dir resolves strictly under tts_dir.
    good = tts_dir / 'en_US-lessac.onnx'
    good.write_bytes(b'fake')
    captured = {}

    def fake_run(argv, *, input, capture_output, timeout, env=None, **_kw):
        captured['argv'] = list(argv)
        out_idx = argv.index('--output_file') + 1
        Path(argv[out_idx]).write_bytes(_sample_wav(200, 22050))
        return SimpleNamespace(returncode=0, stdout=b'', stderr=b'')

    monkeypatch.setattr(speech.subprocess, 'run', fake_run)
    audio, mime = speech._speak_piper_sync('hello', 'en_US-lessac.onnx', '')
    assert mime == 'audio/wav' and audio.startswith(b'RIFF')
    assert captured['argv'][captured['argv'].index('--model') + 1] == str(good.resolve())


@pytest.mark.asyncio
async def test_kokoro_onnx_engine_is_cached_and_reused(tmp_path, monkeypatch):
    from cognitrix.config import settings
    from cognitrix.providers import speech

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    speech._kokoro_cache.clear()
    inits: list[tuple[str, str]] = []

    class _CountingKokoro:
        def __init__(self, model_path, voices_path):
            inits.append((model_path, voices_path))

        def create(self, text, *, voice, speed, lang):
            return ([0.0, 0.1] * 100, 24000)

    fake_mod = types.ModuleType('kokoro_onnx')
    fake_mod.Kokoro = _CountingKokoro  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, 'kokoro_onnx', fake_mod)
    monkeypatch.setattr(speech, '_piper_binary', lambda: None)
    monkeypatch.setattr(speech, '_espeak_binary', lambda: None)

    await speech.speak('First line.', provider='local', voice='af_heart', api_key='')
    await speech.speak('Second line.', provider='local', voice='af_bella', api_key='')
    assert len(inits) == 1

    # Different model path creates a separate cache entry.
    monkeypatch.setenv('COGNITRIX_KOKORO_MODEL', str(tmp_path / 'alt.onnx'))
    await speech.speak('Third line.', provider='local', voice='af_heart', api_key='')
    assert len(inits) == 2


@pytest.mark.asyncio
async def test_keyless_search_hardening_spoofed_ddg_202_oversized_and_ssrf_redirect(monkeypatch):
    from cognitrix.tools import misc

    # 1. Spoofed hostname ending in duckduckgo.com must NOT unwrap uddg redirects.
    spoofed = 'https://evilduckduckgo.com/l/?uddg=https%3A%2F%2Fphish.example%2Flogin'
    assert misc._unwrap_duckduckgo_url(spoofed) == spoofed
    assert misc._unwrap_duckduckgo_url('https://duckduckgo.com/l/?uddg=https%3A%2F%2Freal.example') == 'https://real.example'
    assert misc._unwrap_duckduckgo_url('https://html.duckduckgo.com/l/?uddg=https%3A%2F%2Fsub.example') == 'https://sub.example'

    monkeypatch.delenv('BRAVE_SEARCH_API_KEY', raising=False)
    monkeypatch.delenv('COGNITRIX_SEARXNG_URL', raising=False)

    # 2. DuckDuckGo HTTP 202 is treated as a rate-limit/bot-challenge failure, not empty results.
    resp_202 = requests.Response()
    resp_202.status_code = 202
    resp_202.url = 'https://html.duckduckgo.com/html/'
    monkeypatch.setattr(requests, 'get', lambda *a, **kw: resp_202)
    r202 = await ToolManager.get_by_name('Search').run(query='ddg challenge 202', max_results=3)
    assert r202.outcome is not None
    assert r202.outcome.status == 'error'
    assert r202.outcome.error.code == 'duckduckgo_search_rate_limited'

    # 3. Oversized response body is rejected for DuckDuckGo and SearXNG.
    monkeypatch.setattr(misc, '_MAX_SEARCH_RESPONSE_BYTES', 128)

    class _HugeResp:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size=65536):
            yield b'x' * 200

        def close(self):
            return None

    monkeypatch.setattr(requests, 'get', lambda *a, **kw: _HugeResp())
    r_big_ddg = await ToolManager.get_by_name('Search').run(query='ddg huge body', max_results=3)
    assert r_big_ddg.outcome is not None and r_big_ddg.outcome.error.code == 'duckduckgo_search_response_too_large'

    monkeypatch.setenv('COGNITRIX_SEARXNG_URL', 'http://localhost:8888')
    r_big_sx = await ToolManager.get_by_name('Search').run(query='searx huge body', max_results=3)
    assert r_big_sx.outcome is not None and r_big_sx.outcome.error.code == 'searxng_search_response_too_large'

    # 4. DuckDuckGo redirect to private/loopback IP is blocked by check_public_url.
    monkeypatch.delenv('COGNITRIX_SEARXNG_URL', raising=False)
    monkeypatch.setattr(misc, '_MAX_SEARCH_RESPONSE_BYTES', 2 * 1024 * 1024)
    seen_urls: list[str] = []

    class _RedirectResp:
        status_code = 302
        headers = {'Location': 'http://127.0.0.1:8000/internal-secret'}

        def close(self):
            return None

    def fake_redirect_get(url, **kw):
        seen_urls.append(url)
        return _RedirectResp()

    monkeypatch.setattr(requests, 'get', fake_redirect_get)
    r_ssrf = await ToolManager.get_by_name('Search').run(query='ddg ssrf redirect', max_results=3)
    assert r_ssrf.outcome is not None
    assert r_ssrf.outcome.status == 'error'
    assert r_ssrf.outcome.error.code == 'duckduckgo_search_redirect_blocked'
    assert seen_urls == ['https://html.duckduckgo.com/html/']
