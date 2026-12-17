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


def test_local_whisper_registered_and_installable_as_an_extra():
    spec = transcription.VOICE_PROVIDERS['local']
    assert spec.label == 'Local (Whisper)'
    assert spec.needs_key is False
    assert spec.models == ('tiny', 'base', 'small')
    assert spec.default_model == 'base'
    assert transcription.server_key('local') == ''

    # `pip install "cognitrix[local-voice]"` installs it; a plain install doesn't
    # (faster-whisper is imported by name, only when Local (Whisper) is used).
    root = Path(__file__).resolve().parent.parent
    data = tomllib.loads((root / 'pyproject.toml').read_text(encoding='utf-8'))
    deps = data['tool']['poetry']['dependencies']
    extras = data['tool']['poetry']['extras']
    assert set(extras['local-voice']) == {'faster-whisper', 'av'}
    for name in extras['local-voice']:
        assert deps[name]['optional'] is True
    # faster-whisper 1.2 passes av.open(metadata_errors=...), which PyAV 19 removed.
    assert '<19' in deps['av']['version']
    # poetry.lock was regenerated with the extra (CI runs `poetry install`).
    lock = tomllib.loads((root / 'poetry.lock').read_text(encoding='utf-8'))
    assert set(lock['extras']['local-voice']) == {'faster-whisper', 'av'}
    locked = {pkg['name']: pkg['version'] for pkg in lock['package']}
    assert 'faster-whisper' in locked and int(locked['av'].split('.')[0]) < 19


async def test_missing_faster_whisper_raises_clear_error(monkeypatch):
    monkeypatch.setitem(sys.modules, 'faster_whisper', None)
    assert transcription.local_whisper_available() is False
    with pytest.raises(transcription.TranscriptionError) as exc:
        await transcription.transcribe(
            _wav(1), mime='audio/wav', provider='local', model='base', api_key='',
        )
    assert exc.value.status_code == 400
    msg = str(exc.value)
    assert 'pip install "cognitrix[local-voice]"' in msg
    assert 'cognitrix[local-whisper]' not in msg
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


def test_is_local_missing_error_is_narrow_to_cache_misses():
    class LocalEntryNotFoundError(OSError):
        pass

    assert transcription._is_local_missing_error(FileNotFoundError('missing')) is True
    assert transcription._is_local_missing_error(LocalEntryNotFoundError('nope')) is True
    assert transcription._is_local_missing_error(
        RuntimeError('Cannot find the requested files in the local cache and local_files_only=True')
    ) is True
    # Chained LocalEntryNotFoundError is also recognized.
    try:
        try:
            raise LocalEntryNotFoundError('cache miss')
        except OSError as cause:
            raise RuntimeError('load failed') from cause
    except RuntimeError as wrapper:
        assert transcription._is_local_missing_error(wrapper) is True

    # Arbitrary OSError / ValueError / RuntimeError must NOT trigger network retries.
    assert transcription._is_local_missing_error(PermissionError('permission denied')) is False
    assert transcription._is_local_missing_error(OSError(28, 'No space left on device')) is False
    assert transcription._is_local_missing_error(ValueError('invalid compute_type')) is False
    assert transcription._is_local_missing_error(RuntimeError('CUDA out of memory')) is False


async def test_downloading_one_model_does_not_block_other_model_transcriptions(tmp_path, monkeypatch):
    models_dir = tmp_path / 'whisper-models'
    local_base = models_dir / 'base'
    local_base.mkdir(parents=True)
    (local_base / 'model.bin').write_bytes(b'base-weights')

    download_started = threading.Event()
    release_download = threading.Event()

    def slow_download_model(size, output_dir=None):
        download_started.set()
        assert release_download.wait(timeout=5)
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / 'model.bin').write_bytes(f'ct2-{size}'.encode())
        return str(out)

    class FakeWhisperModel:
        def __init__(self, source, **kwargs):
            self.source = source

        def transcribe(self, audio_path, **kwargs):
            return [SimpleNamespace(text='base while small downloads')], None

    monkeypatch.setitem(
        sys.modules,
        'faster_whisper',
        SimpleNamespace(WhisperModel=FakeWhisperModel, download_model=slow_download_model),
    )

    download_task = asyncio.create_task(transcription.download_local_whisper_model('small'))
    await asyncio.to_thread(download_started.wait, 5)
    assert download_started.is_set()

    try:
        # While 'small' download is blocked in progress, 'base' transcription must complete promptly.
        text = await asyncio.wait_for(
            transcription.transcribe(_wav(1), mime='audio/wav', provider='local', model='base', api_key=''),
            timeout=2.0,
        )
        assert text == 'base while small downloads'
    finally:
        release_download.set()

    dl_result = await download_task
    assert dl_result['model'] == 'small'
    assert dl_result['downloaded'] is True


async def test_non_admin_cannot_trigger_local_whisper_downloads_in_multi_user_mode(db, tmp_path, monkeypatch):
    from cognitrix.api.routes import audio
    from cognitrix.models import User

    models_dir = tmp_path / 'whisper-models'
    download_calls: list[str] = []

    def fake_download_model(size, output_dir=None):
        download_calls.append(size)
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / 'model.bin').write_bytes(b'ct2-bytes')
        return str(out)

    class FakeWhisperModel:
        def __init__(self, source, **kwargs):
            if kwargs.get('local_files_only') and not Path(str(source)).is_dir():
                raise FileNotFoundError(f'missing local model {source}')
            self.source = source

        def transcribe(self, audio_path, **kwargs):
            return [SimpleNamespace(text='member ok')], None

    monkeypatch.setitem(
        sys.modules,
        'faster_whisper',
        SimpleNamespace(WhisperModel=FakeWhisperModel, download_model=fake_download_model),
    )

    admin = User(name='Admin', email='admin@example.com', password='x' * 20, role='admin')
    await admin.save()
    admin = await User.find_one({'email': 'admin@example.com'})

    member = User(name='Member', email='member@example.com', password='x' * 20, role='member')
    await member.save()
    member = await User.find_one({'email': 'member@example.com'})

    admin_ctx = _ctx(admin)
    member_ctx = _ctx(member)

    admin_settings = await audio.get_voice_settings(admin_ctx)
    admin_local = next(p for p in admin_settings['providers'] if p['id'] == 'local')
    assert admin_local['local']['can_download'] is True

    member_settings = await audio.get_voice_settings(member_ctx)
    member_local = next(p for p in member_settings['providers'] if p['id'] == 'local')
    assert member_local['local']['can_download'] is False

    # Non-admin cannot call POST /audio/local/download.
    with pytest.raises(HTTPException) as forbidden:
        await audio.download_local_model(audio.LocalWhisperDownloadRequest(model='small'), member_ctx)
    assert forbidden.value.status_code == 403
    assert download_calls == []

    # Non-admin selecting an undownloaded model cannot trigger an implicit download via /transcriptions.
    await audio.update_voice_settings(audio.VoiceSettingsUpdate(provider='local', model='small'), member_ctx)
    with pytest.raises(HTTPException) as not_downloaded:
        await audio.create_transcription(_Request(_wav(1)), 'en', member_ctx)
    assert not_downloaded.value.status_code == 400
    assert 'not downloaded' in not_downloaded.value.detail.lower()
    assert download_calls == []

    # Admin can download 'small', and once present on disk, member can transcribe offline with it.
    dl = await audio.download_local_model(audio.LocalWhisperDownloadRequest(model='small'), admin_ctx)
    assert dl['downloaded'] is True
    assert (models_dir / 'small' / 'model.bin').is_file()
    res = await audio.create_transcription(_Request(_wav(1)), 'en', member_ctx)
    assert res == {'text': 'member ok', 'provider': 'local', 'model': 'small'}


async def test_default_transcribe_blocks_uncached_local_whisper_download(monkeypatch):
    init_calls: list[dict] = []

    class FakeWhisperModel:
        def __init__(self, source, **kwargs):
            init_calls.append({'source': source, **kwargs})
            if kwargs.get('local_files_only') and not Path(str(source)).is_dir():
                raise FileNotFoundError(f'missing local model {source}')

        def transcribe(self, audio_path, **kwargs):
            return [SimpleNamespace(text='explicit opt-in ok')], None

    monkeypatch.setitem(sys.modules, 'faster_whisper', SimpleNamespace(WhisperModel=FakeWhisperModel))

    # Default transcribe() must NOT attempt a network download when the model is uncached.
    with pytest.raises(transcription.TranscriptionError) as exc:
        await transcription.transcribe(_wav(1), mime='audio/wav', provider='local', model='base', api_key='')
    assert exc.value.status_code == 400
    assert 'not downloaded' in str(exc.value).lower()
    assert len(init_calls) == 1
    assert init_calls[0]['local_files_only'] is True

    # Health check uses the safe default and must also not trigger downloads.
    from cognitrix import health

    health_result = await health._speech_to_text('local')
    assert health_result.status == health.FAIL
    assert 'not downloaded' in health_result.detail.lower()
    assert all(call['local_files_only'] is True for call in init_calls)

    # Explicit allow_local_download=True opts in to downloading an uncached model.
    text = await transcription.transcribe(
        _wav(1), mime='audio/wav', provider='local', model='base', api_key='', allow_local_download=True,
    )
    assert text == 'explicit opt-in ok'
    assert any(call['local_files_only'] is False for call in init_calls)


async def test_meeting_notes_process_gates_local_whisper_download_by_admin_role(db, tmp_path, monkeypatch):
    from cognitrix.api.routes import audio
    from cognitrix.meetings import notes as meeting_notes
    from cognitrix.models import User

    network_loads: list[str] = []

    class FakeWhisperModel:
        def __init__(self, source, **kwargs):
            if kwargs.get('local_files_only'):
                if not Path(str(source)).is_dir():
                    raise FileNotFoundError(f'missing local model {source}')
            else:
                network_loads.append(str(source))
                out = Path(kwargs['download_root']) / str(source)
                out.mkdir(parents=True, exist_ok=True)
                (out / 'model.bin').write_bytes(b'ct2-bytes')

        def transcribe(self, audio_path, **kwargs):
            return [SimpleNamespace(text='We decided to ship local Whisper support on Friday with full test coverage.')], None

    monkeypatch.setitem(sys.modules, 'faster_whisper', SimpleNamespace(WhisperModel=FakeWhisperModel))
    monkeypatch.setattr(meeting_notes, 'ffmpeg_path', lambda: '')

    async def fake_llm(messages, stream=False):
        return SimpleNamespace(
            error=None,
            llm_response='## Summary\nShipped local Whisper.\n\n## Decisions\n- Ship on Friday.\n\n## Action items\nNone recorded.\n\n## Discussion\nLocal Whisper rollout.',
        )

    async def fake_agent_llm(_user_key, _agent_id):
        return SimpleNamespace(id='agent-1', name='Ada', llm=fake_llm)

    monkeypatch.setattr(meeting_notes, '_agent_llm', fake_agent_llm)

    admin = User(name='Admin', email='admin@example.com', password='x' * 20, role='admin')
    await admin.save()
    admin = await User.find_one({'email': 'admin@example.com'})

    member = User(name='Member', email='member@example.com', password='x' * 20, role='member')
    await member.save()
    member = await User.find_one({'email': 'member@example.com'})

    await audio.update_voice_settings(audio.VoiceSettingsUpdate(provider='local', model='small'), _ctx(member))
    await audio.update_voice_settings(audio.VoiceSettingsUpdate(provider='local', model='small'), _ctx(admin))

    # Non-admin meeting upload cannot trigger an uncached local Whisper download.
    member_row = meeting_notes.MeetingNote(user_id=str(member.id), title='Member Sync', filename='member.wav')
    await member_row.save()
    member_src = tmp_path / 'member.wav'
    member_src.write_bytes(_wav(1))
    await meeting_notes.process(str(member_row.id), member_src)
    member_done = await meeting_notes.MeetingNote.get(member_row.id)
    assert member_done.status == meeting_notes.FAILED
    assert 'not downloaded' in member_done.error.lower()
    assert network_loads == []

    # Admin meeting upload IS allowed to trigger the download and completes cleanly.
    admin_row = meeting_notes.MeetingNote(user_id=str(admin.id), title='Admin Sync', filename='admin.wav')
    await admin_row.save()
    admin_src = tmp_path / 'admin.wav'
    admin_src.write_bytes(_wav(1))
    await meeting_notes.process(str(admin_row.id), admin_src)
    admin_done = await meeting_notes.MeetingNote.get(admin_row.id)
    assert admin_done.status == meeting_notes.DONE
    assert admin_done.error == ''
    assert network_loads == ['small']


async def test_live_call_transcribe_gates_local_whisper_download_by_admin_role(db, tmp_path, monkeypatch):
    from cognitrix.meetings import extras, live
    from cognitrix.meetings import notes as meeting_notes
    from cognitrix.models import User

    network_loads: list[str] = []

    class FakeWhisperModel:
        def __init__(self, source, **kwargs):
            if kwargs.get('local_files_only'):
                if not Path(str(source)).is_dir():
                    raise FileNotFoundError(f'missing local model {source}')
            else:
                network_loads.append(str(source))

        def transcribe(self, audio_path, **kwargs):
            return [SimpleNamespace(text='live local words')], None

    monkeypatch.setitem(sys.modules, 'faster_whisper', SimpleNamespace(WhisperModel=FakeWhisperModel))
    monkeypatch.setattr(live, 'TRANSCRIBE_TRIES', 1)
    monkeypatch.setattr(live, 'TRANSCRIBE_BACKOFF_S', ())
    monkeypatch.setattr(meeting_notes, 'storage_dir', lambda: tmp_path)

    admin = User(name='Admin', email='admin@example.com', password='x' * 20, role='admin')
    await admin.save()
    admin = await User.find_one({'email': 'admin@example.com'})

    member = User(name='Member', email='member@example.com', password='x' * 20, role='member')
    await member.save()
    member = await User.find_one({'email': 'member@example.com'})

    async def make_call(user_id: str, *, use_owner_gate: bool):
        row = meeting_notes.MeetingNote(
            user_id=user_id, kind='live', platform='meet', bot_name='Ada', status='live',
            url='https://meet.google.com/abc-defg-hij',
        )
        await row.save()
        row = await meeting_notes.MeetingNote.get(row.id)
        item = live.Live(str(row.id))
        agent = SimpleNamespace(id='a1', name='Ada', llm=None, knowledge=[])
        settings = await extras.settings_for(user_id)
        if use_owner_gate:
            allow = await meeting_notes._allow_local_download(row.user_id)
            return live._Call(item, row, SimpleNamespace(), agent, 'Sam', ('local', 'small', ''), settings, [], allow_local_download=allow)
        return live._Call(item, row, SimpleNamespace(), agent, 'Sam', ('local', 'small', ''), settings, [])

    # Direct _Call construction without allow_local_download defaults safely to False.
    direct_call = await make_call(str(admin.id), use_owner_gate=False)
    assert direct_call.allow_local_download is False
    assert await direct_call._transcribe(_wav(1)) is None
    assert network_loads == []

    # Multi-user non-admin cannot trigger download via live._Call._transcribe.
    member_call = await make_call(str(member.id), use_owner_gate=True)
    assert member_call.allow_local_download is False
    assert await member_call._transcribe(_wav(1)) is None
    assert network_loads == []

    # Multi-user admin CAN trigger download via live._Call._transcribe.
    admin_call = await make_call(str(admin.id), use_owner_gate=True)
    assert admin_call.allow_local_download is True
    assert await admin_call._transcribe(_wav(1)) == 'live local words'
    assert network_loads == ['small']


async def test_single_user_and_local_meeting_owner_can_download_local_whisper(db, tmp_path, monkeypatch):
    from cognitrix.meetings import extras, live
    from cognitrix.meetings import notes as meeting_notes

    network_loads: list[str] = []

    class FakeWhisperModel:
        def __init__(self, source, **kwargs):
            if kwargs.get('local_files_only'):
                if not Path(str(source)).is_dir():
                    raise FileNotFoundError(f'missing local model {source}')
            else:
                network_loads.append(str(source))

        def transcribe(self, audio_path, **kwargs):
            return [SimpleNamespace(text='single user local whisper works nicely for meetings.')], None

    monkeypatch.setitem(sys.modules, 'faster_whisper', SimpleNamespace(WhisperModel=FakeWhisperModel))
    monkeypatch.setattr(live, 'TRANSCRIBE_TRIES', 1)
    monkeypatch.setattr(live, 'TRANSCRIBE_BACKOFF_S', ())
    monkeypatch.setattr(meeting_notes, 'storage_dir', lambda: tmp_path)

    # With no user accounts in DB (local/unauthenticated install), 'local' and '' are permitted.
    assert await meeting_notes._allow_local_download('local') is True
    assert await meeting_notes._allow_local_download('') is True

    row = meeting_notes.MeetingNote(
        user_id='local', kind='live', platform='meet', bot_name='Ada', status='live',
        url='https://meet.google.com/abc-defg-hij',
    )
    await row.save()
    row = await meeting_notes.MeetingNote.get(row.id)
    local_call = live._Call(
        live.Live(str(row.id)), row, SimpleNamespace(), SimpleNamespace(id='a1', name='Ada', llm=None, knowledge=[]),
        'Sam', ('local', 'tiny', ''), await extras.settings_for('local'), [],
        allow_local_download=await meeting_notes._allow_local_download(row.user_id),
    )
    assert local_call.allow_local_download is True
    assert await local_call._transcribe(_wav(1)) == 'single user local whisper works nicely for meetings.'
    assert network_loads == ['tiny']

    # Single user account (first user, no explicit role) is admin and allowed; unknown/local keys fail closed once accounts exist.
    transcription.clear_local_model_cache()
    ada = await _user('Ada', 'ada@example.com')
    assert await meeting_notes._allow_local_download(str(ada.id)) is True
    assert await meeting_notes._allow_local_download('local') is False
    assert await meeting_notes._allow_local_download('deleted-user-id') is False

    ada_row = meeting_notes.MeetingNote(
        user_id=str(ada.id), kind='live', platform='meet', bot_name='Ada', status='live',
        url='https://meet.google.com/abc-defg-hij',
    )
    await ada_row.save()
    ada_row = await meeting_notes.MeetingNote.get(ada_row.id)
    ada_call = live._Call(
        live.Live(str(ada_row.id)), ada_row, SimpleNamespace(), SimpleNamespace(id='a1', name='Ada', llm=None, knowledge=[]),
        'Sam', ('local', 'base', ''), await extras.settings_for(str(ada.id)), [],
        allow_local_download=await meeting_notes._allow_local_download(ada_row.user_id),
    )
    assert ada_call.allow_local_download is True
    assert await ada_call._transcribe(_wav(1)) == 'single user local whisper works nicely for meetings.'
    assert network_loads == ['tiny', 'base']
