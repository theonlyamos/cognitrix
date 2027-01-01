"""Speech-to-text for the chat box's voice input.

The browser records a short clip (16 kHz mono WAV) and the engine sends it to
one of these providers. OpenAI and Groq share the OpenAI ``/audio/
transcriptions`` endpoint; Gemini gets the audio inline through Google's
OpenAI-compatible chat endpoint; Deepgram and Fish Audio (``/v1/asr``) have
their own REST APIs; Local (Whisper) runs offline on this machine via the
optional ``faster-whisper`` package or a configured ``whisper.cpp`` binary.

Audio is only held in memory (or a short-lived temp file for local Whisper)
for the length of the request.

``hints`` are words the audio may contain (people's names, product names):
OpenAI, Groq and Local (Whisper) get them as the transcription prompt, Gemini
in its instructions, Deepgram as key terms (Fish Audio takes none).
``transcribe_speakers`` also tells the speakers apart, where the provider can
(Deepgram, Gemini, Fish Audio).
"""
from __future__ import annotations

import asyncio
import base64
import importlib
import importlib.util
import logging
import os
import re
import shutil
import struct
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from cognitrix.app_settings import get as app_setting
from cognitrix.common.encoding import strip_pyinstaller_env

from .base import _DEFAULT_BASE_URLS, _get_or_create_client, assert_key_destination_allowed

logger = logging.getLogger('cognitrix.log')

MAX_AUDIO_BYTES = 25 * 1024 * 1024
MAX_AUDIO_SECONDS = 10 * 60
MAX_COMPRESSED_AUDIO_BYTES = 10 * 1024 * 1024
"""Compressed (non-WAV) voice recordings: their length can't be read here, so
size stands in for it. 10 minutes of browser Opus/AAC is well under this;
hours of low-bitrate audio aren't."""
# Gemini caps an inline request at about 20 MB and base64 adds a third, so
# longer clips go up in pieces.
GEMINI_CHUNK_SECONDS = 4 * 60

LOCAL_WHISPER_MODELS = ('tiny', 'base', 'small')
LOCAL_WHISPER_DEFAULT_MODEL = 'base'
WHISPER_CPP_TIMEOUT_SECONDS = 300
WHISPER_CPP_MAX_MODEL_BYTES = 1024 * 1024 * 1024
WHISPER_CPP_MODEL_URLS: dict[str, str] = {
    size: f'https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-{size}.bin'
    for size in LOCAL_WHISPER_MODELS
}
_SAFE_LANGUAGE_RE = re.compile(r'^[a-z]{2,3}(?:-[a-z0-9]{2,8})?$')
_LOCAL_MODEL_LOCK = threading.Lock()
_LOCAL_MODELS: dict[tuple[str, str], Any] = {}
_LOCAL_MODEL_LOAD_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_CPP_DOWNLOAD_LOCKS: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}

DEEPGRAM_URL = 'https://api.deepgram.com/v1/listen'
FISH_ASR_URL = 'https://api.fish.audio/v1/asr'

GEMINI_PROMPT = (
    'Transcribe this audio verbatim. Reply with only the words spoken, in the '
    'language they were spoken in, with normal punctuation. Do not summarise, '
    'translate, answer questions in it or add any notes. If nobody speaks, '
    'reply with nothing.'
)
GEMINI_SPEAKERS_PROMPT = (
    'Transcribe this recording of a meeting verbatim, in the language spoken, with normal punctuation. '
    'Start a new line each time the speaker changes, beginning with "Speaker 1:", "Speaker 2:" and so on, '
    'numbered in the order people first speak, and use the same number for the same voice throughout. '
    'Do not summarise, translate, answer questions in it or add any notes. If nobody speaks, reply with nothing.'
)
MAX_HINTS = 60
MAX_HINT_CHARS = 600


def hint_text(hints: list[str] | None) -> str:
    """The hints as one short line, or ''."""
    return ', '.join(hint_list(hints))


def hint_list(hints: list[str] | None) -> list[str]:
    """The hints, tidied, without repeats and within the limits."""
    seen: list[str] = []
    total = 0
    for hint in hints or []:
        word = ' '.join(str(hint or '').split())[:60]
        if not word or word.lower() in (w.lower() for w in seen):
            continue
        if len(seen) >= MAX_HINTS or total + len(word) > MAX_HINT_CHARS:
            break
        seen.append(word)
        total += len(word) + 2
    return seen


@dataclass(frozen=True)
class VoiceProvider:
    id: str
    label: str
    models: tuple[str, ...]
    key_env: str
    key_url: str
    needs_key: bool = True
    default: str = ''

    @property
    def default_model(self) -> str:
        return self.default or self.models[0]


# Order is the "Auto" preference when the user hasn't picked one.
VOICE_PROVIDERS: dict[str, VoiceProvider] = {
    p.id: p
    for p in (
        VoiceProvider(
            'openai', 'OpenAI',
            ('gpt-transcribe',),
            'OPENAI_API_KEY', 'https://platform.openai.com/api-keys',
        ),
        VoiceProvider(
            'groq', 'Groq',
            ('whisper-large-v3-turbo', 'whisper-large-v3'),
            'GROQ_API_KEY', 'https://console.groq.com/keys',
        ),
        VoiceProvider(
            'google', 'Google Gemini',
            ('gemini-4-hydrogen', 'gemini-3.5-transcribe', 'gemini-3.5-flash-lite'),
            'GOOGLE_API_KEY', 'https://aistudio.google.com/apikey',
        ),
        VoiceProvider(
            'deepgram', 'Deepgram',
            ('nova-3', 'nova-2'),
            'DEEPGRAM_API_KEY', 'https://console.deepgram.com/',
        ),
        VoiceProvider(
            'fish', 'Fish Audio',
            # transcribe-2-pro (Dec 2 2026) is cheaper and more accurate than 1-pro;
            # transcribe-1 retires Dec 31 2026 (see FISH_RETIRED). transcribe-stream-2
            # is live: calls keep one session open (providers/fish_live.py), and
            # anything else is sent to transcribe-2-pro.
            ('transcribe-2-pro', 'transcribe-stream-2', 'transcribe-1-pro'),
            'FISH_API_KEY', 'https://fish.audio/app/api-keys',
        ),
        VoiceProvider(
            'local', 'Local (Whisper)',
            LOCAL_WHISPER_MODELS,
            '', '',
            needs_key=False,
            default=LOCAL_WHISPER_DEFAULT_MODEL,
        ),
    )
}


class TranscriptionError(Exception):
    """A failure worth showing the user as is."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


def server_key(provider: str) -> str:
    """The engine's own key for ``provider`` (environment or settings)."""

    spec = VOICE_PROVIDERS.get(provider)
    if spec is None or not spec.needs_key:
        return ''
    from cognitrix.providers.saved_keys import get_saved_key

    return (get_saved_key(provider) or '').strip()


def _base_url(provider: str) -> str:
    return (app_setting(f'{provider.upper()}_BASE_URL') or _DEFAULT_BASE_URLS.get(provider, '')).rstrip('/')


# ---------------------------------------------------------------- WAV helpers

@dataclass
class WavInfo:
    sample_rate: int
    channels: int
    bits: int
    data_offset: int
    data_size: int

    @property
    def seconds(self) -> float:
        frame = self.channels * (self.bits // 8)
        return self.data_size / (self.sample_rate * frame) if frame and self.sample_rate else 0.0


WAVE_PCM = 0x0001
WAVE_EXTENSIBLE = 0xFFFE


def parse_wav(audio: bytes) -> WavInfo | None:
    """Read a PCM WAV header; None when ``audio`` isn't one."""
    if len(audio) < 12 or audio[:4] != b'RIFF' or audio[8:12] != b'WAVE':
        return None
    pos = 12
    fmt = None
    while pos + 8 <= len(audio):
        chunk_id = audio[pos:pos + 4]
        size = struct.unpack('<I', audio[pos + 4:pos + 8])[0]
        body = pos + 8
        if chunk_id == b'fmt ' and size >= 16:
            tag, channels, rate, _, _, bits = struct.unpack('<HHIIHH', audio[body:body + 16])
            if tag == WAVE_EXTENSIBLE and size >= 26:
                tag = struct.unpack('<H', audio[body + 24:body + 26])[0]  # the sub-format's first two bytes
            if tag != WAVE_PCM or bits % 8 or not bits:
                return None  # compressed (ADPCM, MP3 in WAV...): its size says nothing about its length
            fmt = (rate, channels, bits)
        elif chunk_id == b'data' and fmt:
            data_size = min(size, len(audio) - body)
            return WavInfo(fmt[0], fmt[1], fmt[2], body, data_size)
        pos = body + size + (size & 1)
    return None


def _wav_bytes(pcm: bytes, info: WavInfo) -> bytes:
    block = info.channels * (info.bits // 8)
    header = b'RIFF' + struct.pack('<I', 36 + len(pcm)) + b'WAVE'
    header += b'fmt ' + struct.pack(
        '<IHHIIHH', 16, 1, info.channels, info.sample_rate, info.sample_rate * block, block, info.bits
    )
    header += b'data' + struct.pack('<I', len(pcm))
    return header + pcm


def split_wav(audio: bytes, info: WavInfo, seconds: int) -> list[bytes]:
    """Cut a PCM WAV into pieces of at most ``seconds`` each."""
    block = info.channels * (info.bits // 8)
    step = max(block, info.sample_rate * block * seconds)
    pcm = audio[info.data_offset:info.data_offset + info.data_size]
    return [_wav_bytes(pcm[i:i + step], info) for i in range(0, len(pcm), step)] or [audio]


def check_audio(audio: bytes, *, compressed_cap: int = MAX_COMPRESSED_AUDIO_BYTES) -> WavInfo | None:
    """``compressed_cap``: byte limit for non-WAV audio (meeting files pass ``MAX_AUDIO_BYTES``)."""
    if not audio:
        raise TranscriptionError('The recording was empty.', 400)
    if len(audio) > MAX_AUDIO_BYTES:
        raise TranscriptionError('The recording is too large (25 MB at most).', 413)
    info = parse_wav(audio)
    if info is None and len(audio) > compressed_cap:
        raise TranscriptionError(f'The recording is too large ({compressed_cap // (1024 * 1024)} MB at most).', 413)
    # A little slack over the cap for the recorder's own stop latency.
    if info and info.seconds > MAX_AUDIO_SECONDS + 5:
        raise TranscriptionError('Recordings can be 10 minutes at most.', 413)
    return info


# ------------------------------------------------------------------ providers

def _normalize_mime(mime: str | None) -> str:
    return (mime or '').split(';', 1)[0].strip().lower() or 'audio/wav'


def _extension(mime: str) -> str:
    mime = (mime or '').split(';', 1)[0].strip().lower()
    return {
        'audio/wav': 'wav', 'audio/x-wav': 'wav', 'audio/wave': 'wav',
        'audio/webm': 'webm', 'audio/ogg': 'ogg', 'audio/mpeg': 'mp3',
        'audio/mp4': 'm4a', 'audio/m4a': 'm4a', 'audio/x-m4a': 'm4a',
        'audio/mp3': 'mp3', 'audio/flac': 'flac', 'audio/x-flac': 'flac', 'audio/aac': 'aac',
        'audio/opus': 'ogg', 'video/webm': 'webm', 'video/mp4': 'm4a',
    }.get(mime, 'wav')


def _friendly(provider: str, exc: Exception) -> TranscriptionError:
    status = getattr(exc, 'status_code', None) or getattr(getattr(exc, 'response', None), 'status_code', None)
    label = VOICE_PROVIDERS[provider].label
    if status in (401, 403):
        return TranscriptionError(f'{label} rejected the API key. Check it under Settings, Voice input.', 400)
    if status == 402:
        return TranscriptionError(f'Your {label} account is out of credit.', 400)
    if status == 404:
        return TranscriptionError(f'{label} doesn\'t know that model. Pick another under Settings, Voice input.', 400)
    if status == 429:
        return TranscriptionError(f'{label} is rate limiting requests. Try again in a moment.', 429)
    if status == 413:
        return TranscriptionError(f'{label} says the recording is too large.', 413)
    logger.warning('Transcription with %s failed: %s', provider, exc)
    return TranscriptionError(f'{label} couldn\'t transcribe the recording. Try again.')


async def _openai_style(provider: str, audio: bytes, mime: str, model: str, api_key: str, language: str | None,
                        hints: str = '') -> str:
    base_url = _base_url(provider)
    assert_key_destination_allowed(base_url, api_key)
    client = _get_or_create_client(base_url, api_key)
    kwargs: dict = {'model': model, 'file': (f'recording.{_extension(mime)}', audio, mime or 'audio/wav')}
    if language:
        kwargs['language'] = language
    if hints:
        kwargs['prompt'] = f'Names and words that may come up: {hints}.'
    result = await client.audio.transcriptions.create(**kwargs)
    return str(getattr(result, 'text', result) or '')


async def _gemini(audio: bytes, info: WavInfo | None, model: str, api_key: str, language: str | None,
                  hints: str = '', speakers: bool = False) -> str:
    if info is None:
        raise TranscriptionError('Gemini needs the recording as WAV audio.', 400)
    base_url = _base_url('google')
    assert_key_destination_allowed(base_url, api_key)
    client = _get_or_create_client(base_url, api_key)
    prompt = (GEMINI_SPEAKERS_PROMPT if speakers else GEMINI_PROMPT) + (
        f' The speaker uses the language with code "{language}".' if language else '')
    if hints:
        prompt += f' Names and words that may come up (spell them like this): {hints}.'
    parts: list[str] = []
    pieces = split_wav(audio, info, GEMINI_CHUNK_SECONDS)
    for index, piece in enumerate(pieces, 1):
        result = await client.chat.completions.create(
            model=model,
            messages=[{
                'role': 'user',
                'content': [
                    {'type': 'text', 'text': prompt},
                    {'type': 'input_audio', 'input_audio': {
                        'data': base64.b64encode(piece).decode('ascii'), 'format': 'wav',
                    }},
                ],
            }],
        )
        text = (result.choices[0].message.content or '').strip() if result.choices else ''
        if text and speakers and len(pieces) > 1:
            # Each request numbers its speakers from 1: "Speaker 1" in one
            # part need not be the same person in the next.
            text = f'(part {index}; speakers numbered afresh)\n{text}'
        if text:
            parts.append(text)
    return ('\n' if speakers else ' ').join(parts)


def _deepgram_params(model: str, language: str | None, hints: str, speakers: bool) -> list[tuple[str, str]]:
    params = [('model', model), ('smart_format', 'true'), ('punctuate', 'true')]
    params.append(('language', language) if language else ('detect_language', 'true'))
    if hints:
        # Nova-3 takes key terms; older models take keywords.
        name = 'keyterm' if model.startswith('nova-3') else 'keywords'
        params += [(name, word.strip()) for word in hints.split(',') if word.strip()]
    if speakers:
        params += [('diarize', 'true'), ('utterances', 'true')]
    return params


def _deepgram_speakers(data: dict) -> str:
    """'Speaker 1: …' lines from Deepgram's utterances (its speakers count from 0)."""
    lines: list[str] = []
    for turn in (data.get('results') or {}).get('utterances') or []:
        text = ' '.join(str(turn.get('transcript') or '').split())
        if not text:
            continue
        label = f'Speaker {int(turn.get("speaker") or 0) + 1}'
        if lines and lines[-1].startswith(label + ':'):
            lines[-1] += ' ' + text
        else:
            lines.append(f'{label}: {text}')
    return '\n'.join(lines)


async def _deepgram(audio: bytes, mime: str, model: str, api_key: str, language: str | None,
                    hints: str = '', speakers: bool = False) -> str:
    params = _deepgram_params(model, language, hints, speakers)
    async with httpx.AsyncClient(timeout=120) as client:
        response = await client.post(
            DEEPGRAM_URL,
            params=params,
            content=audio,
            headers={'Authorization': f'Token {api_key}', 'Content-Type': mime or 'audio/wav'},
        )
        response.raise_for_status()
        data = response.json()
    if speakers:
        return _deepgram_speakers(data)
    try:
        return data['results']['channels'][0]['alternatives'][0]['transcript'] or ''
    except (KeyError, IndexError, TypeError):
        return ''


def _fish_speakers(data: dict) -> str:
    """'Speaker N:' lines from Fish Audio's speaker turns, numbered in the
    order people first speak."""
    numbers: dict[str, int] = {}
    lines: list[str] = []
    for turn in data.get('speaker_turns') or []:
        text = ' '.join(str(turn.get('text') or '').split())
        if not text:
            continue
        who = str(turn.get('speaker') or '')
        number = numbers.setdefault(who, len(numbers) + 1)
        label = f'Speaker {number}'
        if lines and lines[-1].startswith(label + ':'):
            lines[-1] += ' ' + text
        else:
            lines.append(f'{label}: {text}')
    return '\n'.join(lines)


# Fish marks speaker turns in the plain text; nothing else is taken out, so
# words someone said in brackets stay.
FISH_MARKS = re.compile(r'<\|speaker:\d+\|>')
FISH_PRO = 'transcribe-2-pro'
"""Fish's best file model; it tells speakers apart and takes key terms."""
FISH_PRO_MODELS = ('transcribe-2-pro', 'transcribe-1-pro')
"""Fish models that tell speakers apart (and take the Pro-only fields)."""
FISH_RETIRED = {'transcribe-1': FISH_PRO, 'transcribe-stream-2': FISH_PRO}
"""Retired Fish models and what Fish serves in their place (and the live
model, which only takes a stream, for a recording sent whole). Fish bills a
wrong or missing ``model`` header as transcribe-1 without saying so, so the
name sent is always one Fish knows."""
FISH_MAX_KEYTERMS = 128


async def _fish(audio: bytes, mime: str, model: str, api_key: str, language: str | None,
                speakers: bool = False, hints: list[str] | None = None) -> str:
    model = FISH_RETIRED.get(model, model)
    if speakers and model not in FISH_PRO_MODELS:
        model = FISH_PRO  # only the Pro models tell speakers apart
    form: dict = {'ignore_timestamps': 'false' if speakers else 'true'}
    if model in FISH_PRO_MODELS:
        form.update(diarize='true' if speakers else 'false', tag_audio_events='false')
        terms = hint_list(hints)[:FISH_MAX_KEYTERMS] if model == FISH_PRO else []
        if terms:
            form['keyterms'] = terms  # one form field per term
    if language:
        form['language'] = language
    async with httpx.AsyncClient(timeout=httpx.Timeout(900, connect=15)) as client:
        response = await client.post(
            FISH_ASR_URL, data=form,
            files={'audio': (f'recording.{_extension(mime)}', audio, mime or 'audio/wav')},
            headers={'Authorization': f'Bearer {api_key}', 'model': model},
        )
        response.raise_for_status()
        data = response.json()
    if speakers:
        lines = _fish_speakers(data)
        if not lines and ' '.join(FISH_MARKS.sub(' ', str(data.get('text') or '')).split()):
            raise TranscriptionError("Fish Audio didn't tell the speakers apart in that recording.")
        return lines
    return FISH_MARKS.sub(' ', str(data.get('text') or ''))


# ----------------------------------------------------------- Local (Whisper)

def local_whisper_models_dir() -> Path:
    """Directory where local Whisper models are cached."""
    configured = app_setting('COGNITRIX_WHISPER_MODEL_DIR', '').strip()
    if configured:
        return Path(configured).expanduser()
    from cognitrix.config import settings

    return settings.workdir / 'whisper-models'


def _whisper_cpp_configured_raw() -> str:
    return app_setting('COGNITRIX_WHISPER_CPP_PATH', '').strip()


def _whisper_cpp_binary() -> Path | None:
    raw = _whisper_cpp_configured_raw()
    if not raw:
        return None
    has_sep = os.sep in raw or (bool(os.altsep) and os.altsep in raw) or raw.startswith('~')
    if has_sep:
        candidate = Path(raw).expanduser()
    else:
        found = shutil.which(raw)
        candidate = Path(found) if found else None
    if candidate is None or not candidate.is_file():
        return None
    if os.name != 'nt' and not os.access(candidate, os.X_OK):
        return None
    return candidate


def _faster_whisper_installed() -> bool:
    if 'faster_whisper' in sys.modules:
        return sys.modules['faster_whisper'] is not None
    try:
        return importlib.util.find_spec('faster_whisper') is not None
    except (ImportError, ValueError):
        return False


def _import_faster_whisper():
    try:
        return importlib.import_module('faster_whisper')
    except ImportError as exc:
        raise TranscriptionError(
            "Local Whisper requires the optional 'faster-whisper' package "
            '(install with `pip install "cognitrix[local-voice]"`), '
            'or set a whisper.cpp binary path under Settings, Models and keys.',
            400,
        ) from exc


def _normalize_local_model(model: str | None) -> str:
    chosen = (model or '').strip().lower() or LOCAL_WHISPER_DEFAULT_MODEL
    if chosen not in LOCAL_WHISPER_MODELS:
        raise TranscriptionError(
            f"Local Whisper supports {', '.join(LOCAL_WHISPER_MODELS)} models (got '{model}').",
            400,
        )
    return chosen


def _find_local_ct2_model(size: str, root: Path) -> Path | None:
    """Locate an already-downloaded CTranslate2 model directory for ``size``."""
    direct = root / size
    if (direct / 'model.bin').is_file():
        return direct
    repo_dir = root / f'models--Systran--faster-whisper-{size}'
    snapshots = repo_dir / 'snapshots'
    if not snapshots.is_dir():
        return None
    ref_main = repo_dir / 'refs' / 'main'
    if ref_main.is_file():
        try:
            rev = ref_main.read_text(encoding='utf-8').strip()
        except OSError:
            rev = ''
        if rev and '/' not in rev and '\\' not in rev and '..' not in rev:
            candidate = snapshots / rev
            if (candidate / 'model.bin').is_file():
                return candidate
    try:
        children = sorted(snapshots.iterdir(), key=lambda p: p.name)
    except OSError:
        return None
    for child in children:
        if child.is_dir() and (child / 'model.bin').is_file():
            return child
    return None


def _whisper_cpp_model_file(size: str, root: Path) -> Path | None:
    explicit = app_setting('COGNITRIX_WHISPER_CPP_MODEL_PATH', '').strip()
    if explicit:
        candidate = Path(explicit).expanduser()
        return candidate if candidate.is_file() else None
    candidate = root / f'ggml-{size}.bin'
    return candidate if candidate.is_file() else None


def local_whisper_available() -> bool:
    """Whether local Whisper can run right now (whisper.cpp configured & executable, or faster-whisper installed)."""
    if _whisper_cpp_configured_raw():
        return _whisper_cpp_binary() is not None
    return _faster_whisper_installed()


def local_whisper_model_downloaded(model: str) -> bool:
    size = (model or '').strip().lower() or LOCAL_WHISPER_DEFAULT_MODEL
    if size not in LOCAL_WHISPER_MODELS:
        return False
    root = local_whisper_models_dir()
    if _whisper_cpp_configured_raw():
        return _whisper_cpp_model_file(size, root) is not None
    return _find_local_ct2_model(size, root) is not None


def local_whisper_status(selected_model: str = '') -> dict[str, Any]:
    """Status snapshot for Settings > Voice input (no network calls, no heavy imports)."""
    size = (selected_model or '').strip().lower()
    if size not in LOCAL_WHISPER_MODELS:
        size = LOCAL_WHISPER_DEFAULT_MODEL
    cpp_configured = bool(_whisper_cpp_configured_raw())
    cpp_found = _whisper_cpp_binary() is not None if cpp_configured else False
    fw_installed = _faster_whisper_installed()
    if cpp_configured:
        backend = 'whisper.cpp' if cpp_found else ''
        available = cpp_found
    else:
        backend = 'faster-whisper' if fw_installed else ''
        available = fw_installed
    root = local_whisper_models_dir()
    models_info = {
        m: {
            'downloaded': (
                _whisper_cpp_model_file(m, root) is not None
                if cpp_configured
                else _find_local_ct2_model(m, root) is not None
            )
        }
        for m in LOCAL_WHISPER_MODELS
    }
    return {
        'available': available,
        'backend': backend,
        'faster_whisper_installed': fw_installed,
        'whisper_cpp_configured': cpp_configured,
        'whisper_cpp_found': cpp_found,
        'models': models_info,
        'selected_downloaded': models_info[size]['downloaded'],
    }


def provider_ready(provider: str, api_key: str = '') -> bool:
    """Whether ``provider`` is ready to transcribe right now."""
    spec = VOICE_PROVIDERS.get(provider)
    if spec is None:
        return False
    if spec.needs_key:
        return bool(api_key)
    return local_whisper_available()


def clear_local_model_cache() -> None:
    """Drop cached in-memory local Whisper models."""
    with _LOCAL_MODEL_LOCK:
        _LOCAL_MODELS.clear()


def _local_model_lock(size: str, root: Path) -> threading.Lock:
    key = (size, str(root))
    with _LOCAL_MODEL_LOCK:
        lock = _LOCAL_MODEL_LOAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCAL_MODEL_LOAD_LOCKS[key] = lock
        return lock


def _is_local_missing_error(exc: BaseException) -> bool:
    """Return True only when ``exc`` indicates a missing local-cache model entry."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, FileNotFoundError):
            return True
        name = type(current).__name__.lower()
        if 'localentrynotfound' in name:
            return True
        text = str(current).lower()
        if any(
            marker in text
            for marker in (
                'local_files_only',
                'local cache',
                'cached snapshot',
                'cannot find the requested files in the disk cache',
                'cannot find an appropriate cached snapshot',
                'outgoing traffic has been disabled',
            )
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


def _load_faster_whisper_model(size: str, root: Path, *, allow_download: bool) -> Any:
    """Load (and cache) a faster-whisper model, never touching the network once present."""
    faster_whisper = _import_faster_whisper()
    cache_key = (size, str(root))
    with _LOCAL_MODEL_LOCK:
        cached = _LOCAL_MODELS.get(cache_key)
    if cached is not None:
        return cached

    with _local_model_lock(size, root):
        with _LOCAL_MODEL_LOCK:
            cached = _LOCAL_MODELS.get(cache_key)
        if cached is not None:
            return cached

        local_dir = _find_local_ct2_model(size, root)
        if local_dir is not None:
            instance = faster_whisper.WhisperModel(
                str(local_dir),
                device='auto',
                compute_type='int8',
                local_files_only=True,
            )
        else:
            try:
                instance = faster_whisper.WhisperModel(
                    size,
                    device='auto',
                    compute_type='int8',
                    download_root=str(root),
                    local_files_only=True,
                )
            except Exception as exc:
                if not _is_local_missing_error(exc):
                    raise
                if not allow_download:
                    raise TranscriptionError(
                        f"Local Whisper model '{size}' is not downloaded yet. "
                        'Ask an admin to download it under Settings, Voice input.',
                        400,
                    ) from exc
                root.mkdir(parents=True, exist_ok=True)
                instance = faster_whisper.WhisperModel(
                    size,
                    device='auto',
                    compute_type='int8',
                    download_root=str(root),
                    local_files_only=False,
                )
        with _LOCAL_MODEL_LOCK:
            _LOCAL_MODELS[cache_key] = instance
        return instance


def _download_faster_whisper_sync(size: str, root: Path) -> bool:
    """Ensure ``size`` is downloaded locally. Returns True if already present."""
    faster_whisper = _import_faster_whisper()
    cache_key = (size, str(root))
    with _local_model_lock(size, root):
        if _find_local_ct2_model(size, root) is not None:
            return True
        root.mkdir(parents=True, exist_ok=True)
        downloader = getattr(faster_whisper, 'download_model', None)
        if callable(downloader):
            target = root / size
            staging_dir = Path(tempfile.mkdtemp(dir=root, prefix=f'.{size}.'))
            try:
                downloader(size, output_dir=str(staging_dir))
                if target.exists():
                    shutil.rmtree(target)
                os.replace(staging_dir, target)
            except BaseException:
                shutil.rmtree(staging_dir, ignore_errors=True)
                raise
            with _LOCAL_MODEL_LOCK:
                _LOCAL_MODELS.pop(cache_key, None)
            return False
    _load_faster_whisper_model(size, root, allow_download=True)
    return False


def _cpp_download_lock(size: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    entry = _CPP_DOWNLOAD_LOCKS.get(size)
    if entry is None or entry[0] is not loop:
        lock = asyncio.Lock()
        _CPP_DOWNLOAD_LOCKS[size] = (loop, lock)
        return lock
    return entry[1]


async def _download_whisper_cpp_model(size: str, root: Path) -> bool:
    """Ensure ``ggml-{size}.bin`` exists locally. Returns True if already present."""
    async with _cpp_download_lock(size):
        if _whisper_cpp_model_file(size, root) is not None:
            return True
        explicit = app_setting('COGNITRIX_WHISPER_CPP_MODEL_PATH', '').strip()
        if explicit:
            raise TranscriptionError(
                f"Configured whisper.cpp model file '{explicit}' does not exist.",
                400,
            )
        url = WHISPER_CPP_MODEL_URLS[size]
        root.mkdir(parents=True, exist_ok=True)
        target = root / f'ggml-{size}.bin'
        fd, tmp_name = tempfile.mkstemp(dir=root, prefix=f'.ggml-{size}.', suffix='.tmp')
        tmp_path = Path(tmp_name)
        downloaded = 0
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=30), follow_redirects=True) as client:
                async with client.stream('GET', url) as response:
                    response.raise_for_status()
                    with os.fdopen(fd, 'wb') as out:
                        fd = -1
                        async for chunk in response.aiter_bytes(chunk_size=1024 * 1024):
                            downloaded += len(chunk)
                            if downloaded > WHISPER_CPP_MAX_MODEL_BYTES:
                                raise TranscriptionError('Downloaded Whisper model exceeded size limit.', 502)
                            await asyncio.to_thread(out.write, chunk)
            await asyncio.to_thread(os.replace, tmp_path, target)
        except TranscriptionError:
            if fd >= 0:
                os.close(fd)
            tmp_path.unlink(missing_ok=True)
            raise
        except Exception as exc:
            if fd >= 0:
                os.close(fd)
            tmp_path.unlink(missing_ok=True)
            logger.warning('Could not download whisper.cpp model %s: %s', size, exc)
            raise TranscriptionError(f"Could not download the '{size}' Whisper model. Check your connection and try again.") from exc
        return False


async def download_local_whisper_model(model: str) -> dict[str, Any]:
    """Pre-download a local Whisper model (tiny/base/small) off the event loop."""
    size = _normalize_local_model(model)
    root = local_whisper_models_dir()
    if _whisper_cpp_configured_raw():
        if _whisper_cpp_binary() is None:
            raise TranscriptionError(
                'The configured whisper.cpp binary was not found or is not executable. '
                'Check COGNITRIX_WHISPER_CPP_PATH under Settings, Models and keys.',
                400,
            )
        already = await _download_whisper_cpp_model(size, root)
        return {'model': size, 'backend': 'whisper.cpp', 'downloaded': True, 'already_present': already}
    already = await asyncio.to_thread(_download_faster_whisper_sync, size, root)
    return {'model': size, 'backend': 'faster-whisper', 'downloaded': True, 'already_present': already}


def _transcribe_faster_whisper_sync(
    audio: bytes,
    mime: str,
    size: str,
    language: str | None,
    hints: str,
    *,
    allow_download: bool = False,
) -> str:
    root = local_whisper_models_dir()
    model = _load_faster_whisper_model(size, root, allow_download=allow_download)
    kwargs: dict[str, Any] = {'vad_filter': True}
    if language:
        kwargs['language'] = language
    if hints:
        kwargs['initial_prompt'] = f'Names and words that may come up: {hints}.'
    with tempfile.TemporaryDirectory(prefix='cognitrix-whisper-') as tmpdir:
        audio_path = Path(tmpdir) / f'recording.{_extension(mime)}'
        audio_path.write_bytes(audio)
        segments, _info = model.transcribe(str(audio_path), **kwargs)
        parts = [str(getattr(seg, 'text', '') or '').strip() for seg in segments]
    return ' '.join(p for p in parts if p)


async def _run_subprocess(cmd: list[str], *, timeout: float) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=strip_pyinstaller_env(dict(os.environ)),
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except BaseException:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        raise
    return proc.returncode or 0, stdout, stderr


async def _transcribe_whisper_cpp(
    audio: bytes,
    info: WavInfo | None,
    mime: str,
    size: str,
    language: str | None,
    hints: str,
) -> str:
    binary = _whisper_cpp_binary()
    if binary is None:
        raise TranscriptionError(
            'The configured whisper.cpp binary was not found or is not executable. '
            'Check COGNITRIX_WHISPER_CPP_PATH under Settings, Models and keys.',
            400,
        )
    root = local_whisper_models_dir()
    model_path = _whisper_cpp_model_file(size, root)
    if model_path is None:
        explicit = app_setting('COGNITRIX_WHISPER_CPP_MODEL_PATH', '').strip()
        if explicit:
            raise TranscriptionError(f"Configured whisper.cpp model file '{explicit}' was not found.", 400)
        raise TranscriptionError(
            f"Local whisper.cpp model 'ggml-{size}.bin' is not downloaded yet. "
            'Download it under Settings, Voice input.',
            400,
        )
    if language and not _SAFE_LANGUAGE_RE.fullmatch(language):
        language = None

    with tempfile.TemporaryDirectory(prefix='cognitrix-whisper-cpp-') as tmpdir:
        tmp = Path(tmpdir)
        wav_path = tmp / 'input.wav'
        if info is not None:
            await asyncio.to_thread(wav_path.write_bytes, audio)
        else:
            ffmpeg = shutil.which('ffmpeg')
            if not ffmpeg:
                raise TranscriptionError(
                    'Local whisper.cpp requires WAV audio (or install ffmpeg to convert compressed recordings).',
                    400,
                )
            src_path = tmp / f'input.{_extension(mime)}'
            await asyncio.to_thread(src_path.write_bytes, audio)
            code, _out, err = await _run_subprocess(
                [ffmpeg, '-y', '-i', str(src_path), '-ar', '16000', '-ac', '1', '-c:a', 'pcm_s16le', str(wav_path)],
                timeout=60,
            )
            if code != 0 or not wav_path.is_file():
                detail = err.decode('utf-8', 'replace').strip()[-200:]
                raise TranscriptionError(f'Could not convert recording for whisper.cpp: {detail or "ffmpeg failed"}')

        out_prefix = tmp / 'transcript'
        cmd = [
            str(binary),
            '-m', str(model_path),
            '-f', str(wav_path),
            '-nt',
            '-otxt',
            '-of', str(out_prefix),
        ]
        if language:
            cmd += ['-l', language]
        if hints:
            cmd += ['--prompt', f'Names and words that may come up: {hints}.']
        try:
            code, stdout, stderr = await _run_subprocess(cmd, timeout=WHISPER_CPP_TIMEOUT_SECONDS)
        except TimeoutError as exc:
            raise TranscriptionError('Local whisper.cpp timed out while transcribing.', 504) from exc
        if code != 0:
            detail = stderr.decode('utf-8', 'replace').strip()[-240:]
            raise TranscriptionError(f'Local whisper.cpp failed: {detail or f"exit code {code}"}')
        txt_path = Path(f'{out_prefix}.txt')
        if txt_path.is_file():
            return await asyncio.to_thread(txt_path.read_text, 'utf-8', 'replace')
        return stdout.decode('utf-8', 'replace')


async def _local_whisper(
    audio: bytes,
    info: WavInfo | None,
    mime: str,
    model: str,
    language: str | None,
    hints: str = '',
    *,
    allow_download: bool = False,
) -> str:
    size = _normalize_local_model(model)
    if _whisper_cpp_configured_raw():
        return await _transcribe_whisper_cpp(audio, info, mime, size, language, hints)
    return await asyncio.to_thread(
        _transcribe_faster_whisper_sync,
        audio,
        mime,
        size,
        language,
        hints,
        allow_download=allow_download,
    )


async def transcribe(
    audio: bytes,
    *,
    mime: str,
    provider: str,
    model: str,
    api_key: str,
    language: str | None = None,
    hints: list[str] | None = None,
    compressed_cap: int = MAX_COMPRESSED_AUDIO_BYTES,
    allow_local_download: bool = False,
) -> str:
    """Turn a recording into text with ``provider``. Raises TranscriptionError."""
    mime = _normalize_mime(mime)
    return ' '.join((await _run(audio, mime=mime, provider=provider, model=model, api_key=api_key,
                                language=language, hints=hints, compressed_cap=compressed_cap,
                                allow_local_download=allow_local_download)).split())


SPEAKER_PROVIDERS = ('google', 'deepgram', 'fish')
"""Providers that can tell speakers apart (``transcribe_speakers``)."""


async def transcribe_speakers(audio: bytes, *, mime: str, provider: str, model: str, api_key: str,
                              language: str | None = None, hints: list[str] | None = None) -> str:
    """Text with a 'Speaker N:' line per turn. Raises TranscriptionError,
    also for a provider that can't tell speakers apart."""
    mime = _normalize_mime(mime)
    if provider not in SPEAKER_PROVIDERS:
        label = VOICE_PROVIDERS[provider].label if provider in VOICE_PROVIDERS else provider
        raise TranscriptionError(f"{label} can't tell speakers apart.", 400)
    text = await _run(audio, mime=mime, provider=provider, model=model, api_key=api_key, language=language,
                      hints=hints, speakers=True)
    return '\n'.join(' '.join(line.split()) for line in text.splitlines() if line.strip())


async def _run(audio: bytes, *, mime: str, provider: str, model: str, api_key: str, language: str | None,
               hints: list[str] | None, speakers: bool = False,
               compressed_cap: int = MAX_COMPRESSED_AUDIO_BYTES,
               allow_local_download: bool = False) -> str:
    mime = _normalize_mime(mime)
    if provider not in VOICE_PROVIDERS:
        raise TranscriptionError(f"Unknown voice provider '{provider}'.", 400)
    spec = VOICE_PROVIDERS[provider]
    if spec.needs_key and not api_key:
        raise TranscriptionError(f'No {spec.label} API key. Add one under Settings, Voice input.', 400)
    info = check_audio(audio, compressed_cap=compressed_cap)
    model = model or spec.default_model
    language = (language or '').strip().lower()[:12] or None
    words = hint_text(hints)
    try:
        if provider in ('openai', 'groq'):
            text = await _openai_style(provider, audio, mime, model, api_key, language, words)
        elif provider == 'google':
            from cognitrix.providers import google_models
            model = google_models.current(model)  # a retired model saved under Voice input
            text = await _gemini(audio, info, model, api_key, language, words, speakers)
        elif provider == 'fish':
            text = await _fish(audio, mime, model, api_key, language, speakers, hints)
        elif provider == 'local':
            text = await _local_whisper(
                audio, info, mime, model, language, words, allow_download=allow_local_download
            )
        else:
            text = await _deepgram(audio, mime, model, api_key, language, words, speakers)
    except TranscriptionError:
        raise
    except ValueError as exc:  # untrusted base URL for a server key
        raise TranscriptionError(str(exc), 400) from exc
    except Exception as exc:
        raise _friendly(provider, exc) from exc
    return text or ''


__all__ = [
    'LOCAL_WHISPER_DEFAULT_MODEL', 'LOCAL_WHISPER_MODELS', 'MAX_AUDIO_BYTES', 'MAX_AUDIO_SECONDS',
    'MAX_COMPRESSED_AUDIO_BYTES', 'SPEAKER_PROVIDERS', 'TranscriptionError', 'VOICE_PROVIDERS', 'VoiceProvider',
    'check_audio', 'clear_local_model_cache', 'download_local_whisper_model', 'hint_text', 'local_whisper_available',
    'local_whisper_model_downloaded', 'local_whisper_models_dir', 'local_whisper_status', 'parse_wav',
    'provider_ready', 'server_key', 'split_wav', 'transcribe', 'transcribe_speakers',
]
