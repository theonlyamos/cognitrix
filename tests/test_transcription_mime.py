"""Tests for MIME normalization in audio transcription."""
from types import SimpleNamespace

import pytest

from cognitrix.providers import transcription


def test_extension_normalizes_mime_parameters():
    assert transcription._extension('audio/webm;codecs=opus') == 'webm'
    assert transcription._extension('audio/ogg;codecs=opus') == 'ogg'
    assert transcription._extension('audio/mp4') == 'm4a'
    assert transcription._extension('AUDIO/WEBM; codecs=opus') == 'webm'
    assert transcription._extension('audio/wav; charset=binary') == 'wav'
    assert transcription._extension('') == 'wav'


@pytest.mark.asyncio
async def test_transcribe_strips_codec_params_for_openai_style(monkeypatch):
    calls: list[dict] = []

    async def fake_create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(text='hello opus')

    fake_client = SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=fake_create)))
    monkeypatch.setattr('cognitrix.providers.transcription._get_or_create_client', lambda base_url, api_key: fake_client)

    text = await transcription.transcribe(
        b'\x1a\x45\xdf\xa3fake-webm',
        mime='audio/webm;codecs=opus',
        provider='openai',
        model='gpt-transcribe',
        api_key='sk-test',
    )

    assert text == 'hello opus'
    assert len(calls) == 1
    filename, payload, content_type = calls[0]['file']
    assert filename == 'recording.webm'
    assert payload == b'\x1a\x45\xdf\xa3fake-webm'
    assert content_type == 'audio/webm'


@pytest.mark.asyncio
async def test_transcribe_strips_codec_params_for_deepgram(monkeypatch):
    captured: dict = {}

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {'results': {'channels': [{'alternatives': [{'transcript': 'hello deepgram'}]}]}}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            captured['url'] = url
            captured['headers'] = kwargs.get('headers')
            return FakeResponse()

    monkeypatch.setattr('cognitrix.providers.transcription.httpx.AsyncClient', FakeAsyncClient)

    text = await transcription.transcribe(
        b'OggSfake-ogg',
        mime='audio/ogg;codecs=opus',
        provider='deepgram',
        model='nova-3',
        api_key='dg-test',
    )

    assert text == 'hello deepgram'
    assert captured['headers']['Content-Type'] == 'audio/ogg'


@pytest.mark.asyncio
async def test_transcribe_strips_codec_params_for_fish(monkeypatch):
    captured: dict = {}

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {'text': 'hello fish'}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            captured['files'] = kwargs.get('files')
            return FakeResponse()

    monkeypatch.setattr('cognitrix.providers.transcription.httpx.AsyncClient', FakeAsyncClient)

    text = await transcription.transcribe(
        b'fake-mp4',
        mime='audio/mp4;codecs=mp4a.40.2',
        provider='fish',
        model='transcribe-2-pro',
        api_key='fish-test',
    )

    assert text == 'hello fish'
    filename, payload, content_type = captured['files']['audio']
    assert filename == 'recording.m4a'
    assert payload == b'fake-mp4'
    assert content_type == 'audio/mp4'


@pytest.mark.asyncio
async def test_transcribe_speakers_strips_codec_params(monkeypatch):
    captured: dict = {}

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {'results': {'utterances': [{'speaker': 0, 'transcript': 'hi there'}]}}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            captured['headers'] = kwargs.get('headers')
            return FakeResponse()

    monkeypatch.setattr('cognitrix.providers.transcription.httpx.AsyncClient', FakeAsyncClient)

    text = await transcription.transcribe_speakers(
        b'fake-webm',
        mime='audio/webm;codecs=opus',
        provider='deepgram',
        model='nova-3',
        api_key='dg-test',
    )

    assert text == 'Speaker 1: hi there'
    assert captured['headers']['Content-Type'] == 'audio/webm'


def test_extension_covers_common_compressed_subtypes():
    expected = {
        'audio/mp3': 'mp3', 'audio/flac': 'flac', 'audio/x-flac': 'flac', 'audio/aac': 'aac',
        'audio/opus': 'ogg', 'video/webm': 'webm', 'video/mp4': 'm4a', 'video/webm;codecs=opus': 'webm',
    }
    for mime, ext in expected.items():
        assert transcription._extension(mime) == ext, mime


def test_compressed_audio_has_a_tighter_byte_cap():
    cap = transcription.MAX_COMPRESSED_AUDIO_BYTES
    assert cap < transcription.MAX_AUDIO_BYTES
    assert transcription.check_audio(b'\x1a\x45\xdf\xa3' + b'0' * (cap - 4)) is None  # at the cap: fine
    with pytest.raises(transcription.TranscriptionError) as exc_info:
        transcription.check_audio(b'\x1a\x45\xdf\xa3' + b'0' * cap)
    assert exc_info.value.status_code == 413
    # Meeting files (split by length elsewhere) may pass the full upload cap.
    assert transcription.check_audio(b'0' * (cap + 1), compressed_cap=transcription.MAX_AUDIO_BYTES) is None
