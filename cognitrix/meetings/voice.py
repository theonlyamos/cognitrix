"""How an agent in a call speaks out loud (``reply_mode == 'voice'``).

Two ways, picked in the meeting settings (``MeetingSettings.voice_engine``)
or for one call when it is sent (``MeetingNote.voice_engine``):

- **speech**: its model writes the answer (``live.compose_answer``), then a
  voice reads it (``providers.speech``), one sentence at a time: the next
  sentence is made while the one before plays, so it starts talking sooner.
- **realtime**: a live voice model (OpenAI Realtime, Gemini Live) gets the
  same background and transcript, plus the sound of the question where the
  service takes it, and answers by voice directly. Its speech is played as
  it arrives. It can decide nobody asked it anything (``stay_quiet``) or
  that only the owner can answer (``ask_owner``).

Words the agent was told to say (Say in call, an owner's answer, the hello)
are always read by the speech voice, word for word.

Both play into the agent's desktop microphone in the sandbox
(``computer/sandbox/audio.py``), and both can stop when someone talks over
the agent (``stop_on_talk``). The microphone button in the call is pressed
according to ``MeetingSettings.mic``: unmuted only while speaking (it joins
muted), unmuted when joining, or never touched.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import re
import time
import uuid
from array import array
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger('cognitrix.log')

TALK_OVER_S = 0.8  # someone talking over the agent this long stops it
FOLLOW_UP_S = 20.0  # with follow-ups on: answers without its name this long after it spoke
MAX_SENTENCE = 240  # characters read in one go
STREAM_FIRST_BYTES = 2400  # 50 ms at 24 kHz: the first bit of a live answer goes out at once
STREAM_BATCH_BYTES = 12000  # then a quarter of a second at a time
REALTIME_TIMEOUT_S = 60
MIC_WAIT_S = 0.8  # for the call's page to show the new microphone state

OPENAI_REALTIME_MODEL_ENV = 'COGNITRIX_OPENAI_REALTIME_MODEL'
OPENAI_REALTIME_DEFAULT = 'gpt-realtime-2.1-mini'
GEMINI_LIVE_MODEL_ENV = 'COGNITRIX_GEMINI_LIVE_MODEL'
GEMINI_LIVE_DEFAULT = 'gemini-3.8-live'
GEMINI_LIVE_MODELS = ('gemini-4-live', 'gemini-3.8-live')
"""Gemini Live models offered by name. Gemini 4 Live (Dec 2 2026) is Google's
named replacement for 3.8 Live and takes the same setup: with no
``thinkingLevel`` it runs in its fast mode, where blocking tool calls such as
``stay_quiet`` still work."""
LIVE_PROVIDERS = ('openai', 'google')
"""Services with a live speech-to-speech model. Fish Audio has none: it reads
answers aloud, streaming them as they are made."""
GEMINI_LIVE_URL = ('wss://generativelanguage.googleapis.com/ws/'
                   'google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent')
REALTIME_LABELS = {'openai': 'OpenAI Realtime', 'google': 'Gemini Live'}

# ------------------------------------------------------------ the microphone

# The call's microphone button, by what pressing it does. A control named
# "Turn off microphone" means the microphone is on now.
MIC_IS_ON = ('turn off microphone', 'mute microphone', 'mute mic', 'mute my microphone', 'mute')
MIC_IS_OFF = ('turn on microphone', 'unmute microphone', 'unmute mic', 'unmute my microphone', 'unmute')
MIC_ROLES = ('push button', 'button', 'toggle button', 'check box')


def _mic_label(name: str, labels: tuple[str, ...]) -> bool:
    # Only the button itself ("Mute (Ctrl+Shift+M)"), never "Mute all" or "Mute Alex".
    return any(name == label or name.startswith(label + ' (') or name.startswith(label + ',') for label in labels)


def find_mic(view: Any) -> tuple[str, int | None]:
    """('on' | 'off' | '', index of the microphone button)."""
    from cognitrix.meetings.live import _norm

    for index, el in enumerate(view.elements):
        if not el.enabled or el.role.lower() not in MIC_ROLES:
            continue
        name = _norm(el.name)
        if _mic_label(name, MIC_IS_ON):
            return 'on', index
        if _mic_label(name, MIC_IS_OFF):
            return 'off', index
    return '', None


def mic_state(screen: Any) -> str:
    """'on', 'off', or '' when the call's page has no microphone button the agent can read."""
    return find_mic(screen.look())[0]


def set_mic(screen: Any, on: bool) -> str:
    """Press the call's microphone button until it is ``on`` (or off).
    Returns the state it ends in ('' when there is no button to press)."""
    want = 'on' if on else 'off'
    state = ''
    for _ in range(2):
        view = screen.look()
        state, index = find_mic(view)
        if state in ('', want) or index is None:
            return state
        screen.click(view, index)
        time.sleep(MIC_WAIT_S)
    return find_mic(screen.look())[0] or state


# --------------------------------------------------------------- sentences

def sentences(text: str, size: int = MAX_SENTENCE) -> list[str]:
    """``text`` in pieces to read one after another: the first sentence on
    its own (so the voice starts soon), then sentences put together up to
    ``size`` characters, long ones cut between words."""
    text = ' '.join((text or '').split())
    if not text:
        return []
    bits = [b.strip() for b in re.split(r'(?<=[.!?;:])\s+', text) if b.strip()]
    out: list[str] = []
    for bit in bits:
        while len(bit) > size:
            cut = bit.rfind(' ', 0, size)
            cut = cut if cut > size // 2 else size
            out.append(bit[:cut].rstrip())
            bit = bit[cut:].lstrip()
        if not bit:
            continue
        # The first sentence goes alone, so the voice starts as soon as it can.
        if len(out) >= 2 and len(out[-1]) + 1 + len(bit) <= size:
            out[-1] = f'{out[-1]} {bit}'
        else:
            out.append(bit)
    return out


def resample(pcm: bytes, src: int, dst: int) -> bytes:
    """16-bit mono PCM from ``src`` to ``dst`` Hz (straight lines between samples)."""
    if src == dst or not pcm:
        return pcm
    samples = array('h')
    samples.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    n = len(samples)
    if n == 0:
        return b''
    count = max(1, int(n * dst / src))
    out = array('h', bytes(2 * count))
    step = src / dst
    for i in range(count):
        pos = i * step
        j = int(pos)
        frac = pos - j
        a = samples[j] if j < n else samples[-1]
        b = samples[j + 1] if j + 1 < n else a
        out[i] = int(a + (b - a) * frac)
    return out.tobytes()


def wav_pcm(clip: bytes) -> tuple[bytes, int]:
    """(PCM, rate) of a 16-bit mono WAV, or (b'', 0)."""
    from cognitrix.providers.transcription import parse_wav

    info = parse_wav(clip) if clip else None
    if info is None or info.channels != 1 or info.bits != 16:
        return b'', 0
    return clip[info.data_offset:info.data_offset + info.data_size], info.sample_rate


# ------------------------------------------------------------ who speaks

@dataclass
class Voice:
    provider: str = ''
    api_key: str = ''
    voice: str = ''
    model: str = ''

    def __bool__(self) -> bool:
        if not self.provider:
            return False
        from cognitrix.providers.speech import SPEECH_PROVIDERS, speech_provider_ready

        if self.provider in SPEECH_PROVIDERS:
            return speech_provider_ready(self.provider, self.api_key)
        return bool(self.api_key)


def live_model_fits(provider: str, model: str) -> bool:
    """Whether a live model id belongs to this service: Gemini ids (or
    ``models/...`` resource names) to Google, everything else to OpenAI."""
    google = model.strip().lower().startswith(('gemini', 'models/'))
    return google if provider == 'google' else provider == 'openai' and not google


async def voices_for(user_id: str, settings: Any) -> tuple[Voice, Voice]:
    """(the read-aloud voice, the live voice model) this person can use: the
    service picked in the settings if ready (keyed or local offline TTS),
    else the first that is."""
    from cognitrix.api.routes.audio import _load, _speech_key, fish_voice_allowed
    from cognitrix.app_settings import get as app_setting
    from cognitrix.providers.speech import SPEECH_PROVIDERS, voice_allowed

    row = await _load(user_id)
    keys = {p: _speech_key(row, p) for p in SPEECH_PROVIDERS}

    def pick(wanted: str, among) -> str:
        if wanted in among and keys.get(wanted):
            return wanted
        return next((p for p in among if keys.get(p)), '')

    speech = pick(str(getattr(settings, 'speech_provider', '') or ''), tuple(SPEECH_PROVIDERS))
    live = pick(str(getattr(settings, 'realtime_provider', '') or ''), LIVE_PROVIDERS)
    speech_spec = SPEECH_PROVIDERS.get(speech)
    speech_api_key = keys.get(speech, '') if (speech_spec is None or speech_spec.needs_key) else ''
    reader = Voice(speech, speech_api_key, str(getattr(settings, 'speech_voice', '') or ''))
    if speech and not voice_allowed(speech, reader.voice):
        reader.voice = ''  # the service's own first voice
    if speech == 'fish' and not await fish_voice_allowed(user_id, row, reader.voice):
        reader.voice = ''  # someone else's private voice, or one that was deleted
    if live == 'openai':
        default = app_setting(OPENAI_REALTIME_MODEL_ENV, '').strip() or OPENAI_REALTIME_DEFAULT
    elif live == 'google':
        default = app_setting(GEMINI_LIVE_MODEL_ENV, '').strip() or GEMINI_LIVE_DEFAULT
    else:
        default = ''
    wanted_model = str(getattr(settings, 'realtime_model', '') or '').strip()
    if wanted_model and not live_model_fits(live, wanted_model):
        wanted_model = ''  # picked for the other service, which has no key now: use this one's default
    talker = Voice(live, keys.get(live, ''), str(getattr(settings, 'realtime_voice', '') or ''),
                   wanted_model or default)
    if talker.provider == 'google':
        from cognitrix.providers import google_models
        talker.model = google_models.current(talker.model)  # a retired Live model saved earlier
    if talker.provider and talker.voice not in SPEECH_PROVIDERS[talker.provider].voices:
        talker.voice = SPEECH_PROVIDERS[talker.provider].voices[0]
    return reader, talker


# ------------------------------------------------------------ live voice models

class RealtimeError(Exception):
    pass


QUIET_TOOL = 'stay_quiet'
ASK_TOOL = 'ask_owner'


def realtime_tools(owner: str, can_ask: bool) -> list[dict]:
    tools = [{'name': QUIET_TOOL, 'description': 'Call this instead of speaking when nobody in the call asked '
              'you anything or asked you to do anything.', 'parameters': {'type': 'object', 'properties': {}}}]
    if can_ask:
        tools.append({'name': ASK_TOOL, 'description': f'Call this instead of answering when only {owner} can '
                      'answer (a decision, an approval, whether they are free, a fact only they know).',
                      'parameters': {'type': 'object', 'properties': {
                          'question': {'type': 'string', 'description': f'The question to put to {owner}, in one sentence.'}},
                          'required': ['question']}})
    return tools


def openai_events(*, instructions: str, voice: str, text: str, audio24: bytes, tools: list[dict]) -> list[dict]:
    """Client events for one spoken answer: session settings, then one
    response whose input is the material (and the question's sound)."""
    audio_out = {'format': {'type': 'audio/pcm', 'rate': 24000}, 'voice': voice}
    functions = [{'type': 'function', **t} for t in tools]
    content: list[dict] = [{'type': 'input_text', 'text': text}]
    if audio24:
        content.append({'type': 'input_audio', 'audio': base64.b64encode(audio24).decode()})
    return [
        {'type': 'session.update', 'session': {
            'type': 'realtime', 'output_modalities': ['audio'], 'instructions': instructions,
            'audio': {'input': {'format': {'type': 'audio/pcm', 'rate': 24000}, 'turn_detection': None},
                      'output': audio_out},
            'tools': functions, 'tool_choice': 'auto',
        }},
        {'type': 'response.create', 'response': {
            'conversation': 'none', 'output_modalities': ['audio'], 'instructions': instructions,
            'audio': {'output': audio_out}, 'tools': functions, 'tool_choice': 'auto',
            'input': [{'type': 'message', 'role': 'user', 'content': content}],
        }},
    ]


def openai_event(event: dict) -> tuple[str, Any] | None:
    """One server event as ('audio', pcm) / ('text', words) / ('tool', (name, args)) /
    ('done', None); None for events that don't matter here."""
    kind = event.get('type')
    if kind == 'response.output_audio.delta':
        return 'audio', base64.b64decode(event.get('delta') or '')
    if kind == 'response.output_audio_transcript.delta':
        return 'text', str(event.get('delta') or '')
    if kind == 'response.output_item.done':
        item = event.get('item') or {}
        if item.get('type') == 'function_call':
            try:
                args = json.loads(item.get('arguments') or '{}')
            except ValueError:
                args = {}
            return 'tool', (str(item.get('name') or ''), args if isinstance(args, dict) else {})
        return None
    if kind == 'error':
        error = event.get('error') or {}
        raise RealtimeError(str(error.get('message') or error.get('code') or 'the live voice model failed'))
    if kind == 'response.done':
        response = event.get('response') or {}
        if response.get('status') == 'failed':
            details = response.get('status_details') or {}
            raise RealtimeError(str((details.get('error') or {}).get('message') or 'the answer failed'))
        return 'done', None
    return None


def gemini_setup(*, model: str, instructions: str, voice: str, tools: list[dict]) -> dict:
    return {'setup': {
        'model': model if model.startswith('models/') else f'models/{model}',
        'generationConfig': {'responseModalities': ['AUDIO'],
                             'speechConfig': {'voiceConfig': {'prebuiltVoiceConfig': {'voiceName': voice}}}},
        'systemInstruction': {'parts': [{'text': instructions}]},
        'tools': [{'functionDeclarations': tools}],
        'outputAudioTranscription': {},
    }}


def gemini_events(message: dict) -> list[tuple[str, Any]]:
    """What one Gemini Live server message holds, in order."""
    out: list[tuple[str, Any]] = []
    calls = (message.get('toolCall') or {}).get('functionCalls') or []
    for call in calls:
        args = call.get('args') or {}
        out.append(('tool', (str(call.get('name') or ''), args if isinstance(args, dict) else {})))
    content = message.get('serverContent') or {}
    for part in (content.get('modelTurn') or {}).get('parts') or []:
        data = (part.get('inlineData') or {}).get('data')
        if data:
            out.append(('audio', base64.b64decode(data)))
    words = (content.get('outputTranscription') or {}).get('text')
    if words:
        out.append(('text', str(words)))
    if content.get('turnComplete') or calls:
        out.append(('done', None))
    return out


async def realtime_answer(talker: Voice, *, instructions: str, text: str, audio16: bytes = b'',
                          tools: list[dict] | None = None) -> AsyncIterator[tuple[str, Any]]:
    """Ask the live voice model for a spoken answer. Yields ('audio', 24 kHz
    PCM), ('text', what it is saying) and ('tool', (name, args)) as they come.
    Stopping the iteration (someone talked over it) closes the connection,
    which ends the answer."""
    try:
        import websockets
    except ImportError as exc:  # pragma: no cover - installed with uvicorn[standard]
        raise RealtimeError('Live voice needs the websockets package.') from exc
    tools = tools or []
    if talker.provider == 'openai':
        from cognitrix.app_settings import get as app_setting
        from cognitrix.providers.base import _DEFAULT_BASE_URLS, assert_key_destination_allowed
        from cognitrix.providers.speech import realtime_url

        base_url = (app_setting('OPENAI_BASE_URL') or _DEFAULT_BASE_URLS.get('openai', '')).rstrip('/')
        assert_key_destination_allowed(base_url, talker.api_key)
        audio24 = resample(audio16, 16000, 24000) if audio16 else b''
        try:
            async with asyncio.timeout(REALTIME_TIMEOUT_S):
                async with websockets.connect(realtime_url(base_url, talker.model),
                                              additional_headers={'Authorization': f'Bearer {talker.api_key}'},
                                              max_size=None, open_timeout=15) as ws:
                    for event in openai_events(instructions=instructions, voice=talker.voice, text=text,
                                               audio24=audio24, tools=tools):
                        await ws.send(json.dumps(event))
                    async for raw in ws:
                        got = openai_event(json.loads(raw))
                        if got is None:
                            continue
                        if got[0] == 'done':
                            return
                        yield got
        except websockets.exceptions.InvalidStatus as exc:
            raise RealtimeError(_status_message('OpenAI', exc.response.status_code)) from exc
        except websockets.exceptions.ConnectionClosedError as exc:
            reason = getattr(getattr(exc, 'rcvd', None), 'reason', '') or str(exc)
            raise RealtimeError(f'OpenAI Realtime closed the connection: {reason[:200]}') from exc
        return
    if talker.provider == 'google':
        try:
            async with asyncio.timeout(REALTIME_TIMEOUT_S):
                async with websockets.connect(GEMINI_LIVE_URL, additional_headers={'x-goog-api-key': talker.api_key},
                                              max_size=None, open_timeout=15) as ws:
                    await ws.send(json.dumps(gemini_setup(model=talker.model, instructions=instructions,
                                                          voice=talker.voice, tools=tools)))
                    async for raw in ws:
                        if 'setupComplete' in json.loads(raw):
                            break
                    # Gemini Live takes the material as text: the transcript already has the question.
                    await ws.send(json.dumps({'clientContent': {
                        'turns': [{'role': 'user', 'parts': [{'text': text}]}], 'turnComplete': True}}))
                    async for raw in ws:
                        for got in gemini_events(json.loads(raw)):
                            if got[0] == 'done':
                                return
                            yield got
        except websockets.exceptions.InvalidStatus as exc:
            raise RealtimeError(_status_message('Google Gemini', exc.response.status_code)) from exc
        except websockets.exceptions.ConnectionClosedError as exc:
            reason = getattr(getattr(exc, 'rcvd', None), 'reason', '') or str(exc)
            raise RealtimeError(f'Gemini Live closed the connection: {reason[:200]}') from exc
        return
    raise RealtimeError('No live voice service has a key. Add an OpenAI or Gemini key under Settings, Voice.')


async def fish_source(reader: Voice, text: str) -> AsyncIterator[tuple[str, Any]]:
    """Fish Audio reading ``text``, in the shape ``Mouth.answer_live`` plays:
    a piece's words, then its 24 kHz PCM as it arrives, piece by piece, so
    the words given never run far ahead of the sound made (a cut-off keeps
    only what was heard). Fish makes speech faster than it plays, so the
    next piece is ready before the last one has played out."""
    from cognitrix.providers.speech import SpeechError, fish_stream

    for piece in sentences(text) or [text]:
        yield 'text', ' ' + piece
        try:
            async for chunk in fish_stream(piece, voice=reader.voice, api_key=reader.api_key):
                yield 'audio', chunk
        except SpeechError as exc:
            raise RealtimeError(str(exc)) from exc


def _status_message(label: str, status: int | None) -> str:
    if status in (401, 403):
        return f'{label} rejected the API key.'
    if status == 402:
        return f'Your {label} account is out of credit.'
    if status == 404:
        return f"{label} doesn't know that live voice model."
    if status == 429:
        return f'{label} is rate limiting requests.'
    return f'{label} live voice failed ({status}).'


def heard_pieces(pieces: list[tuple[int, str]], got: int, heard: float, made_all: bool) -> str:
    """What played of speech made piece by piece: ``pieces`` are (bytes of
    sound made before the piece's own, its words). Whole pieces that played,
    then the share of the one it was cut off in. A piece whose sound was
    still being made is measured by the pace of the ones before it."""
    kept: list[str] = []
    for i, (start, text) in enumerate(pieces):
        if heard <= start:
            break
        if i + 1 < len(pieces):
            end = pieces[i + 1][0]
        elif made_all:
            end = got
        else:
            before = sum(len(t) for _, t in pieces[:i])
            per_char = start / before if before and start else 48000 / 15  # about 15 characters a second
            end = max(got, start + int(len(text) * per_char))
        if heard >= end:
            kept.append(text.strip())
            continue
        part = heard_part(text.strip(), (heard - start) / max(end - start, 1))
        if part:
            kept.append(part)
        break
    return ' '.join(k for k in kept if k)


def heard_part(text: str, share: float) -> str:
    """The start of a live answer that played before it was cut off: its
    words in proportion to the sound that played, to the last whole word."""
    share = max(0.0, min(share, 1.0))
    if share >= 0.98:
        return text
    words = text.split()
    keep = int(len(words) * share)
    return ' '.join(words[:keep]) + ('…' if keep else '')


# ------------------------------------------------------------ speaking in the call

@dataclass
class Spoken:
    how: str = ''
    """'voice', or '' when nothing was said out loud."""
    text: str = ''
    """What was actually said (up to where it was cut off)."""
    interrupted: bool = False
    muted: bool = False
    """The call's microphone was off and the settings say not to touch it."""
    tool: tuple[str, dict] | None = None
    """The live voice model asked to stay quiet or to ask the owner instead."""
    error: str = ''


class Mouth:
    """One agent's voice in one call."""

    def __init__(self, desk: Any, settings: Any, reader: Voice, talker: Voice):
        self.desk = desk
        self.mic = str(getattr(settings, 'mic', 'speaking') or 'speaking')
        self.stop_on_talk = TALK_OVER_S if getattr(settings, 'stop_on_talk', True) else 0.0
        self.reader = reader
        self.talker = talker
        self.streams = True  # the computer can play speech as it arrives (newer images)
        self.mic_now = ''  # what the call's page last showed
        self.still_mine: Callable[[], bool] = lambda: True
        """False once another worker has taken the call over: its voice and
        microphone are then left alone."""

    async def _do(self, fn, *args) -> Any:
        from cognitrix.computer import HumanControl

        try:
            return await self.desk.do(fn, *args)
        except HumanControl:
            return ''  # the person has the computer: leave the button to them
        except Exception:
            logger.debug('Could not read or press the microphone button', exc_info=True)
            return ''

    async def set_mic(self, on: bool) -> str:
        state = await self._do(set_mic, self.desk.screen, on)
        self.mic_now = state or self.mic_now
        return state

    async def after_join(self) -> str:
        """The microphone as the settings want it once the agent is in."""
        if self.mic == 'join':
            return await self.set_mic(True)
        if self.mic == 'speaking':
            return await self.set_mic(False)
        state = await self._do(mic_state, self.desk.screen)
        self.mic_now = state or self.mic_now
        return state

    async def _ready_to_talk(self) -> bool:
        """Unmute if the settings allow it; False when the microphone is
        clearly off and stays off."""
        if self.mic == 'speaking':
            state = await self.set_mic(True)
        else:
            state = await self._do(mic_state, self.desk.screen)
            self.mic_now = state or self.mic_now
        return state != 'off'

    async def _done_talking(self) -> None:
        if self.mic == 'speaking':
            await self.set_mic(False)

    async def say(self, text: str) -> Spoken:
        """Read ``text`` aloud, one sentence at a time (Fish Audio: all of
        it in one stream, playing as it is made)."""
        from cognitrix.providers.speech import SpeechError, speak

        parts = sentences(text)
        if not parts or not self.reader:
            return Spoken(error='no voice' if parts else '')
        if self.reader.provider == 'fish' and self.streams:
            out = await self.answer_live(instructions='', text='', source=fish_source(self.reader, ' '.join(parts)))
            if out.how or out.muted or out.interrupted:
                return out
            # Nothing played: read it the usual way, a piece at a time.

        async def make(part: str) -> tuple[bytes, str]:
            audio, mime = await speak(part, provider=self.reader.provider, voice=self.reader.voice,
                                      api_key=self.reader.api_key)
            return audio, ('.mp3' if 'mpeg' in mime else '.wav')

        ready = asyncio.create_task(self._ready_to_talk())
        coming = asyncio.create_task(make(parts[0]))
        said: list[str] = []
        out = Spoken()
        try:
            for i, part in enumerate(parts):
                try:
                    audio, suffix = await coming
                except SpeechError as exc:
                    out.error = str(exc)
                    logger.warning('Meeting voice: %s', exc)
                    break
                coming = asyncio.create_task(make(parts[i + 1])) if i + 1 < len(parts) else None
                if i == 0 and not await ready:
                    out.muted = True
                    break
                clip_id = uuid.uuid4().hex[:12]
                try:
                    played = await self.desk.audio('POST', 'say', {
                        'audio': base64.b64encode(audio).decode(), 'suffix': suffix,
                        'stop_on_talk': self.stop_on_talk, 'id': clip_id})
                except asyncio.CancelledError:
                    with contextlib.suppress(Exception):  # stopping part way: this clip stops too
                        await asyncio.wait_for(self.desk.audio('POST', 'hush', {'id': clip_id}), 10)
                    raise
                if not played.get('ok'):
                    out.error = str(played.get('message') or 'playing failed')
                    break
                said.append(part)
                if played.get('interrupted') or played.get('hushed'):
                    out.interrupted = True
                    break
        finally:
            for task in (ready, coming):
                if task is not None and not task.done():
                    task.cancel()
            if (said or ready.done()) and self.still_mine():
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self._done_talking(), 15)
        out.text = ' '.join(said)
        out.how = 'voice' if said else ''
        return out

    async def answer_live(self, *, instructions: str, text: str, audio16: bytes = b'',
                          tools: list[dict] | None = None, source: AsyncIterator | None = None) -> Spoken:
        """A live voice model answers; its speech plays as it arrives.
        ``source`` instead: speech made some other way, played the same way."""
        out = Spoken()
        if source is None and not self.talker:
            out.error = 'no live voice key'
            return out
        play_id = uuid.uuid4().hex[:12]
        ready: asyncio.Task | None = None
        words: list[str] = []
        pending = bytearray()
        whole = bytearray()  # for computers that can't stream: played in one go at the end
        sent = 0
        got = 0  # bytes of speech the model made, all of which the transcript covers
        pieces: list[tuple[int, str]] = []  # (bytes made before its sound, words), for ``source``
        made_all = False
        heard_s: float | None = None  # how much of it played before it was cut off
        started = False
        dispatched = False  # some of it went to the computer (it may be playing before we hear back)

        async def push(end: bool = False) -> dict:
            nonlocal sent, dispatched
            body: dict[str, Any] = {'id': play_id, 'rate': 24000, 'stop_on_talk': self.stop_on_talk, 'end': end}
            chunk = bytes(pending)
            pending.clear()
            if chunk:
                body['audio'] = base64.b64encode(chunk).decode()
                dispatched = True
            reply = await self.desk.audio('POST', 'stream', body)
            if reply.get('error') == 'not_found':
                self.streams = False  # an older computer: everything is played in one go at the end
                whole.extend(chunk)
            elif reply.get('ok'):
                sent += len(chunk)
            return reply

        try:
            answer = source if source is not None else realtime_answer(
                self.talker, instructions=instructions, text=text, audio16=audio16, tools=tools)
            try:
                async with contextlib.aclosing(answer):
                    async for kind, data in answer:
                        if kind == 'tool':
                            if not started:
                                out.tool = data
                                break
                            continue  # it already spoke: what it said stands
                        if kind == 'text':
                            words.append(data)
                            pieces.append((got, data))
                            continue
                        if not data:
                            continue
                        got += len(data)
                        if not started:
                            started = True
                            ready = asyncio.create_task(self._ready_to_talk())
                        if not self.streams:
                            whole.extend(data)
                            continue
                        pending.extend(data)
                        if ready is not None and not ready.done():
                            continue  # still unmuting: hold the start
                        if ready is not None and not ready.result():
                            out.muted = True
                            break
                        if len(pending) >= (STREAM_FIRST_BYTES if sent == 0 else STREAM_BATCH_BYTES):
                            reply = await push()
                            if not self.streams:
                                continue
                            if not reply.get('ok'):
                                out.error = str(reply.get('message') or 'playing failed')
                                break
                            if reply.get('interrupted') or reply.get('stopped'):
                                out.interrupted = True
                                break
                    else:
                        made_all = True
            except RealtimeError as exc:
                out.error = str(exc)
                logger.warning('Meeting live voice: %s', exc)
            except (TimeoutError, OSError) as exc:
                out.error = f'the live voice model did not answer in time ({type(exc).__name__})'
                logger.warning('Meeting live voice: %s', out.error)
            try:
                if started and not out.muted and not out.interrupted:
                    if ready is not None and not await ready:
                        out.muted = True
                    elif not self.streams:
                        if whole:
                            from cognitrix.providers.speech import pcm_to_wav

                            dispatched = True
                            played = await self.desk.audio('POST', 'say', {
                                'audio': base64.b64encode(pcm_to_wav(bytes(whole), 24000)).decode(), 'suffix': '.wav',
                                'stop_on_talk': self.stop_on_talk, 'id': play_id})
                            out.interrupted = bool(played.get('interrupted') or played.get('hushed'))
                            sent = len(whole) if played.get('ok') else 0
                            heard_s = float(played.get('seconds') or 0)
                    else:
                        reply = await push(end=True)
                        if self.streams:
                            last = await self._wait_played(play_id, reply)
                            out.interrupted = bool(last.get('interrupted') or last.get('stopped'))
                            heard_s = float(last.get('played_s') or 0)
                        elif whole:  # the computer turned out not to stream: play it in one go
                            from cognitrix.providers.speech import pcm_to_wav

                            dispatched = True
                            played = await self.desk.audio('POST', 'say', {
                                'audio': base64.b64encode(pcm_to_wav(bytes(whole), 24000)).decode(), 'suffix': '.wav',
                                'stop_on_talk': self.stop_on_talk, 'id': play_id})
                            out.interrupted = bool(played.get('interrupted') or played.get('hushed'))
                            sent = len(whole) if played.get('ok') else 0
                            heard_s = float(played.get('seconds') or 0)
                elif started and self.streams and sent:
                    last = await self.desk.audio('POST', 'stream', {'id': play_id})
                    heard_s = float(last.get('played_s') or 0) if last.get('known', True) else 0.0
                    await self.desk.audio('POST', 'hush', {'id': play_id})
                    out.interrupted = True  # stopped part way: what it went on to say was never heard
            finally:
                if ready is not None and not ready.done():
                    ready.cancel()
                if started and self.still_mine():
                    await self._done_talking()
        except asyncio.CancelledError:
            # Cognitrix is stopping (or the call ended) part way: never leave the
            # microphone on or this answer playing. Only this answer: another
            # worker that took the call over may be speaking already.
            if ready is not None and not ready.done():
                ready.cancel()
            if dispatched:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self.desk.audio('POST', 'hush', {'id': play_id}), 10)
            if started and self.still_mine():
                with contextlib.suppress(Exception):  # tried even when the hush failed
                    await asyncio.wait_for(self._done_talking(), 15)
            raise
        spoken = ''.join(words).strip()
        if (out.interrupted or out.error) and heard_s is not None and got:
            # Only what played before it was cut off or failed: the words come ahead of the sound.
            if source is not None:
                # Its words come piece by piece with their sound: keep the pieces that played.
                spoken = heard_pieces(pieces, got, heard_s * 48000, made_all)
            else:
                spoken = heard_part(spoken, heard_s * 48000 / got)
        if sent and not out.muted:
            out.how = 'voice'
            out.text = spoken or '(spoke)'
        return out

    async def _wait_played(self, play_id: str, reply: dict) -> dict:
        """Wait until the stream has played out; its last status."""
        deadline = time.monotonic() + float(reply.get('seconds') or 0) + 10
        while reply.get('ok') and reply.get('playing') and time.monotonic() < deadline:
            if reply.get('interrupted') or reply.get('stopped'):
                break
            await asyncio.sleep(0.25)
            reply = await self.desk.audio('POST', 'stream', {'id': play_id})
        return reply
