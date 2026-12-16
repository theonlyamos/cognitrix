"""Tests for Local (Whisper) transcription: faster-whisper, whisper.cpp sidecar, settings and routes."""
from __future__ import annotations

import asyncio
import stat
import struct
import sys
import threading
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from cognitrix import app_settings
from cognitrix.providers import transcription


def _wav(seconds: float = 1.0, rate: int = 16000) -> bytes:
    pcm = b'\x00\x00' * int(rate * seconds)
    header = b'RIFF' + struct.pack('<I', 36 + len(pcm)) + b'WAVE'
    header += b'fmt ' + struct.pack('<IHHIIHH', 16, 1, 1, rate, rate * 2, 2, 16)
    header += b'data' + struct.pack('<I', len(pcm))
    return header + pcm


@pytest.fixture(autouse=True)
def clean_local_whisper(tmp_path, monkeypatch):
    transcription.clear_local_model_cache()
    monkeypatch.setattr(app_settings, 'settings_file', lambda: tmp_path / 'app_settings.json')
    monkeypatch.setattr(app_settings, '_cache', None)
    monkeypatch.setattr(app_settings, '_overrides', {})
    monkeypatch.setenv('COGNITRIX_WHISPER_MODEL_DIR', str(tmp_path / 'whisper-models'))
    monkeypatch.delenv('COGNITRIX_WHISPER_CPP_PATH', raising=False)
    monkeypatch.delenv('COGNITRIX_WHISPER_CPP_MODEL_PATH', raising=False)
    yield
    transcription.clear_local_model_cache()


@pytest.fixture
async def db(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.api.routes import audio
    from cognitrix.config import _ensure_schema

    db_file = str(tmp_path / 'local_voice.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()

    for name in ('OPENAI', 'GOOGLE', 'GROQ', 'DEEPGRAM', 'FISH'):
        monkeypatch.delenv(f'{name}_API_KEY', raising=False)
        monkeypatch.delenv(f'{name}_BASE_URL', raising=False)
    audio._recent.clear()
    yield


async def _user(name: str = 'Ada', email: str = 'ada@example.com'):
    from cognitrix.models import User

    user = User(name=name, email=email, password='x' * 20)
    await user.save()
    return await User.find_one({'email': email})


def _ctx(user):
    from cognitrix.common.security import AuthContext

    return AuthContext(user=user)


class _Request:
    def __init__(self, body: bytes, content_type: str = 'audio/wav'):
        self._body = body
        self.headers = {'content-type': content_type, 'content-length': str(len(body))}

    async def stream(self):
        for i in range(0, len(self._body), 65536):
            yield self._body[i:i + 65536]


def test_local_whisper_registered_and_optional_extra_declared():
    spec = transcription.VOICE_PROVIDERS['local']
    assert spec.label == 'Local (Whisper)'
    assert spec.needs_key is False
    assert spec.models == ('tiny', 'base', 'small')
    assert spec.default_model == 'base'
    assert transcription.server_key('local') == ''

    pyproject_path = Path(__file__).resolve().parent.parent / 'pyproject.toml'
    data = tomllib.loads(pyproject_path.read_text(encoding='utf-8'))
    deps = data['tool']['poetry']['dependencies']
    extras = data['tool']['poetry']['extras']
    assert deps['faster-whisper']['optional'] is True
    assert 'faster-whisper' in extras['local-whisper']


async def test_missing_faster_whisper_raises_clear_error(monkeypatch):
    monkeypatch.setitem(sys.modules, 'faster_whisper', None)
    assert transcription.local_whisper_available() is False
    with pytest.raises(transcription.TranscriptionError) as exc:
        await transcription.transcribe(
            _wav(1), mime='audio/wav', provider='local', model='base', api_key='',
        )
    assert exc.value.status_code == 400
    msg = str(exc.value)
    assert 'faster-whisper' in msg
    assert 'whisper.cpp' in msg


async def test_faster_whisper_runs_off_event_loop_and_offline_once_present(tmp_path, monkeypatch):
    models_dir = tmp_path / 'whisper-models'
    local_base = models_dir / 'base'
    local_base.mkdir(parents=True)
    (local_base / 'model.bin').write_bytes(b'fake-ct2-weights')

    init_calls: list[dict] = []
    transcribe_calls: list[dict] = []
    worker_threads: list[int] = []

    class FakeWhisperModel:
        def __init__(self, model_size_or_path, **kwargs):
            init_calls.append({'source': model_size_or_path, **kwargs})

        def transcribe(self, audio_path, **kwargs):
            worker_threads.append(threading.get_ident())
            assert Path(audio_path).is_file()
            transcribe_calls.append({'audio_path': audio_path, **kwargs})
            segments = [SimpleNamespace(text='  hello '), SimpleNamespace(text=' local world ')]
            return iter(segments), SimpleNamespace(language='en')

    fake_mod = SimpleNamespace(WhisperModel=FakeWhisperModel)
    monkeypatch.setitem(sys.modules, 'faster_whisper', fake_mod)

    loop_thread = threading.get_ident()
    text = await transcription.transcribe(
        _wav(1),
        mime='audio/wav',
        provider='local',
        model='base',
        api_key='',
        language='en',
        hints=['Cognitrix'],
    )
    assert text == 'hello local world'
    assert worker_threads == [worker_threads[0]]
    assert worker_threads[0] != loop_thread
    # Loaded strictly from local directory with local_files_only=True (zero network calls).
    assert len(init_calls) == 1
    assert init_calls[0]['source'] == str(local_base)
    assert init_calls[0]['local_files_only'] is True
    assert transcribe_calls[0]['language'] == 'en'
    assert 'Cognitrix' in transcribe_calls[0]['initial_prompt']
    # Temp audio file was deleted after transcription.
    assert not Path(transcribe_calls[0]['audio_path']).exists()

    # Second call reuses cached model instance (still zero network calls, no reload).
    text2 = await transcription.transcribe(
        _wav(1), mime='audio/wav', provider='local', model='base', api_key='',
    )
    assert text2 == 'hello local world'
    assert len(init_calls) == 1


async def test_faster_whisper_downloads_once_then_uses_local_files_only(tmp_path, monkeypatch):
    models_dir = tmp_path / 'whisper-models'
    download_calls: list[tuple[str, str]] = []
    init_calls: list[dict] = []

    def fake_download_model(size, output_dir=None):
        download_calls.append((size, output_dir))
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / 'model.bin').write_bytes(b'ct2-tiny')
        return str(out)

    class FakeWhisperModel:
        def __init__(self, model_size_or_path, **kwargs):
            init_calls.append({'source': model_size_or_path, **kwargs})

        def transcribe(self, audio_path, **kwargs):
            return [SimpleNamespace(text='offline tiny')], None

    fake_mod = SimpleNamespace(WhisperModel=FakeWhisperModel, download_model=fake_download_model)
    monkeypatch.setitem(sys.modules, 'faster_whisper', fake_mod)

    assert transcription.local_whisper_model_downloaded('tiny') is False
    first = await transcription.download_local_whisper_model('tiny')
    assert first == {'model': 'tiny', 'backend': 'faster-whisper', 'downloaded': True, 'already_present': False}
    assert len(download_calls) == 1
    assert transcription.local_whisper_model_downloaded('tiny') is True

    # Calling download again makes zero network calls.
    second = await transcription.download_local_whisper_model('tiny')
    assert second['already_present'] is True
    assert len(download_calls) == 1

    # Transcribing uses local_files_only=True.
    text = await transcription.transcribe(
        _wav(1), mime='audio/wav', provider='local', model='tiny', api_key='',
    )
    assert text == 'offline tiny'
    assert init_calls == [{
        'source': str(models_dir / 'tiny'),
        'device': 'auto',
        'compute_type': 'int8',
        'local_files_only': True,
    }]


async def test_faster_whisper_hf_snapshot_layout_detected_without_network(tmp_path, monkeypatch):
    models_dir = tmp_path / 'whisper-models'
    snap = models_dir / 'models--Systran--faster-whisper-small' / 'snapshots' / 'abc123'
    snap.mkdir(parents=True)
    (snap / 'model.bin').write_bytes(b'weights')
    refs = models_dir / 'models--Systran--faster-whisper-small' / 'refs'
    refs.mkdir(parents=True)
    (refs / 'main').write_text('abc123\n', encoding='utf-8')

    seen: list[dict] = []

    class FakeWhisperModel:
        def __init__(self, source, **kwargs):
            seen.append({'source': source, **kwargs})

        def transcribe(self, audio_path, **kwargs):
            return [SimpleNamespace(text='from hf cache')], None

    monkeypatch.setitem(sys.modules, 'faster_whisper', SimpleNamespace(WhisperModel=FakeWhisperModel))
    assert transcription.local_whisper_model_downloaded('small') is True
    text = await transcription.transcribe(_wav(1), mime='audio/wav', provider='local', model='small', api_key='')
    assert text == 'from hf cache'
    assert seen[0]['source'] == str(snap)
    assert seen[0]['local_files_only'] is True


async def test_local_whisper_rejects_invalid_model_size(monkeypatch):
    monkeypatch.setitem(sys.modules, 'faster_whisper', SimpleNamespace(WhisperModel=object))
    with pytest.raises(transcription.TranscriptionError) as exc:
        await transcription.transcribe(_wav(1), mime='audio/wav', provider='local', model='large-v3', api_key='')
    assert exc.value.status_code == 400
    assert 'tiny, base, small' in str(exc.value)


async def test_whisper_cpp_sidecar_runs_when_binary_configured(tmp_path, monkeypatch):
    # Ensure faster_whisper is NOT imported when whisper.cpp is configured.
    monkeypatch.setitem(sys.modules, 'faster_whisper', None)
    models_dir = tmp_path / 'whisper-models'
    models_dir.mkdir(parents=True)
    model_file = models_dir / 'ggml-tiny.bin'
    model_file.write_bytes(b'ggml-weights')

    args_log = tmp_path / 'args.txt'
    sidecar = tmp_path / 'fake-whisper-cli'
    sidecar.write_text(
        f'#!{sys.executable}\n'
        'import pathlib, sys\n'
        f'pathlib.Path({str(args_log)!r}).write_text("\\n".join(sys.argv[1:]), encoding="utf-8")\n'
        'out_prefix = sys.argv[sys.argv.index("-of") + 1]\n'
        'pathlib.Path(out_prefix + ".txt").write_text("  sidecar transcript\\n", encoding="utf-8")\n',
        encoding='utf-8',
    )
    sidecar.chmod(sidecar.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv('COGNITRIX_WHISPER_CPP_PATH', str(sidecar))

    status = transcription.local_whisper_status('tiny')
    assert status['available'] is True
    assert status['backend'] == 'whisper.cpp'
    assert status['models']['tiny']['downloaded'] is True
    assert status['models']['base']['downloaded'] is False

    text = await transcription.transcribe(
        _wav(1),
        mime='audio/wav',
        provider='local',
        model='tiny',
        api_key='',
        language='fr',
        hints=['Amos'],
    )
    assert text == 'sidecar transcript'
    recorded_args = args_log.read_text(encoding='utf-8').splitlines()
    assert '-m' in recorded_args and str(model_file) in recorded_args
    assert '-nt' in recorded_args
    assert '-l' in recorded_args and 'fr' in recorded_args
    assert '--prompt' in recorded_args


async def test_whisper_cpp_missing_binary_and_missing_model_errors(tmp_path, monkeypatch):
    monkeypatch.setenv('COGNITRIX_WHISPER_CPP_PATH', str(tmp_path / 'does-not-exist'))
    assert transcription.local_whisper_available() is False
    with pytest.raises(transcription.TranscriptionError) as exc:
        await transcription.transcribe(_wav(1), mime='audio/wav', provider='local', model='base', api_key='')
    assert exc.value.status_code == 400
    assert 'whisper.cpp' in str(exc.value)

    sidecar = tmp_path / 'ok-bin'
    sidecar.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    sidecar.chmod(0o755)
    monkeypatch.setenv('COGNITRIX_WHISPER_CPP_PATH', str(sidecar))
    with pytest.raises(transcription.TranscriptionError) as exc2:
        await transcription.transcribe(_wav(1), mime='audio/wav', provider='local', model='base', api_key='')
    assert exc2.value.status_code == 400
    assert 'ggml-base.bin' in str(exc2.value)


async def test_audio_routes_support_local_whisper_settings_download_and_transcription(db, tmp_path, monkeypatch):
    from cognitrix.api.routes import audio

    models_dir = tmp_path / 'whisper-models'

    def fake_download_model(size, output_dir=None):
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / 'model.bin').write_bytes(b'ct2-bytes')
        return str(out)

    class FakeWhisperModel:
        def __init__(self, source, **kwargs):
            self.source = source
            self.kwargs = kwargs

        def transcribe(self, audio_path, **kwargs):
            return [SimpleNamespace(text='dictated locally')], None

    monkeypatch.setitem(
        sys.modules,
        'faster_whisper',
        SimpleNamespace(WhisperModel=FakeWhisperModel, download_model=fake_download_model),
    )

    ada = await _user()
    ctx = _ctx(ada)

    # Auto mode picks local when no cloud keys exist and local Whisper is installed.
    initial = await audio.get_voice_settings(ctx)
    assert initial['effective'] == {'provider': 'local', 'model': 'base', 'ready': True}
    local_opt = next(p for p in initial['providers'] if p['id'] == 'local')
    assert local_opt['label'] == 'Local (Whisper)'
    assert local_opt['needs_key'] is False
    assert local_opt['local']['available'] is True
    assert local_opt['local']['selected_downloaded'] is False

    # Selecting local + small model works without an API key.
    updated = await audio.update_voice_settings(
        audio.VoiceSettingsUpdate(provider='local', model='small'), ctx,
    )
    assert updated['provider'] == 'local'
    assert updated['model'] == 'small'
    assert updated['effective'] == {'provider': 'local', 'model': 'small', 'ready': True}

    # Invalid local model size and API key for local are rejected.
    with pytest.raises(HTTPException) as bad_model:
        await audio.update_voice_settings(audio.VoiceSettingsUpdate(provider='local', model='medium'), ctx)
    assert bad_model.value.status_code == 400
    with pytest.raises(HTTPException) as bad_key:
        await audio.update_voice_settings(audio.VoiceSettingsUpdate(provider='local', api_key='sk-nope'), ctx)
    assert bad_key.value.status_code == 400

    # Download endpoint downloads the selected model off the event loop and updates settings.
    dl = await audio.download_local_model(audio.LocalWhisperDownloadRequest(model='small'), ctx)
    assert dl['model'] == 'small'
    assert dl['downloaded'] is True
    assert (models_dir / 'small' / 'model.bin').is_file()
    local_after = next(p for p in dl['settings']['providers'] if p['id'] == 'local')
    assert local_after['local']['models']['small']['downloaded'] is True

    # One-click transcription via POST /audio/transcriptions works with no API key.
    res = await audio.create_transcription(_Request(_wav(1)), 'en', ctx)
    assert res == {'text': 'dictated locally', 'provider': 'local', 'model': 'small'}


async def test_audio_event_loop_stays_responsive_during_local_transcription(tmp_path, monkeypatch):
    models_dir = tmp_path / 'whisper-models'
    local_base = models_dir / 'base'
    local_base.mkdir(parents=True)
    (local_base / 'model.bin').write_bytes(b'weights')

    ticks = 0
    done = asyncio.Event()

    class SlowWhisperModel:
        def __init__(self, source, **kwargs):
            pass

        def transcribe(self, audio_path, **kwargs):
            import time
            time.sleep(0.08)
            return [SimpleNamespace(text='non blocking')], None

    monkeypatch.setitem(sys.modules, 'faster_whisper', SimpleNamespace(WhisperModel=SlowWhisperModel))

    async def ticker():
        nonlocal ticks
        while not done.is_set():
            ticks += 1
            await asyncio.sleep(0.01)

    task = asyncio.create_task(ticker())
    try:
        text = await transcription.transcribe(_wav(1), mime='audio/wav', provider='local', model='base', api_key='')
    finally:
        done.set()
        await task
    assert text == 'non blocking'
    assert ticks >= 2
