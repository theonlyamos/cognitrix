"""Live voice mode in chats on a realtime speech-to-speech model.

The browser streams the microphone to ``/audio/live/socket``; the server
relays it to OpenAI Realtime or Gemini Live (keys never leave the server)
and streams the spoken answer back. The live model is the agent's voice: it
talks with the person and hands anything that needs work (tools, look-ups,
files, actions) to the chat's agent through its ``ask_agent`` tool. The chat
page runs that as an ordinary chat turn, so approvals, questions and the saved
history work as they do when typing, and the agent's reply comes back to the
live model to say out loud.

Browser -> server: binary frames of 16-bit mono PCM at ``input_rate``, and
JSON text frames ``{"type": "say", "text"}`` (material for the model to speak
about), ``{"type": "tool_result", "call_id", "name", "output"}`` and
``{"type": "cancel"}``.

Server -> browser: binary frames of 16-bit mono PCM at 24 kHz, and JSON
``ready``, ``user_text``, ``agent_text``, ``speech_started``, ``interrupted``,
``turn_done``, ``tool``, ``reconnecting`` and ``error`` events.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger('cognitrix.log')

OUTPUT_RATE = 24000
CLASSIC_INPUT_RATE = 16000
INPUT_RATES = {'openai': 24000, 'google': 16000}
REALTIME_MODE = 'realtime'
CLASSIC_MODE = 'classic'
TICKET_TTL_S = 60
MAX_RECONNECTS = 30
HISTORY_CHARS = 12000
OPENAI_TRANSCRIBE_MODEL = 'gpt-transcribe'

ASK_AGENT = 'ask_agent'
STOP_AGENT = 'stop_agent'
ANSWER_APPROVAL = 'answer_approval'
ANSWER_QUESTION = 'answer_question'
END_VOICE = 'end_voice'


def live_tools(agent: str) -> list[dict]:
    """The tools the live model has. All of them are carried out by the chat page."""
    return [
        {'name': ASK_AGENT, 'description': (
            f'Hand a request to {agent}, who can use tools, search, read and change files, run tasks and '
            'remember things. Use it for anything beyond small talk or what is already in the conversation. '
            f'{agent} works on it in the chat and its answer comes back to you to say.'),
         'parameters': {'type': 'object', 'properties': {
             'request': {'type': 'string', 'description': (
                 'The person\'s request written as their own chat message, in the first person and in their '
                 'words as closely as you can (for example "What\'s on my calendar tomorrow morning?"), with '
                 'anything from the conversation needed to understand it.')}},
             'required': ['request']}},
        {'name': STOP_AGENT, 'description': f'Stop {agent} working, when the person asks to stop or cancel.',
         'parameters': {'type': 'object', 'properties': {}}},
        {'name': ANSWER_APPROVAL, 'description': (
            f'Pass on the person\'s answer to an approval {agent} asked for. Only after the person answered it '
            'out loud.'),
         'parameters': {'type': 'object', 'properties': {
             'approve': {'type': 'boolean', 'description': 'True when the person allowed it.'}},
             'required': ['approve']}},
        {'name': ANSWER_QUESTION, 'description': f'Pass on the person\'s answer to a question {agent} asked.',
         'parameters': {'type': 'object', 'properties': {
             'answer': {'type': 'string', 'description': 'The option they picked, or what they said.'}},
             'required': ['answer']}},
        {'name': END_VOICE, 'description': 'End voice mode, when the person says goodbye or asks to stop talking.',
         'parameters': {'type': 'object', 'properties': {}}},
    ]


def instructions(agent: str, history: str = '', description: str = '', *, desktop_mode: bool = False) -> str:
    about = f' {description.strip()}' if description and description.strip() else ''
    parts = [
        f'You are the voice of {agent}, an AI agent, talking with the person live.{about} '
        'Speak naturally and briefly, like a person on a call: a sentence or two, no lists, no markdown, '
        'no reading out code, links or long numbers. Answer in the language the person speaks.',
        f'You cannot use tools or look things up yourself. For anything that needs work, facts you do not '
        f'already have from the conversation, or an action, call {ASK_AGENT} and say in a few words that you '
        f'are on it. Then stop: never guess or give the answer yourself before {agent}\'s reply comes back. '
        f'When it does, tell the person the answer in your own words and say the full answer is in the chat when '
        'it is long.',
        f'When {agent} asks for an approval or a question, you will be told: ask the person out loud, then call '
        f'{ANSWER_APPROVAL} or {ANSWER_QUESTION} with what they said. Never answer those yourself. '
        f'If the person asks to stop the work, call {STOP_AGENT}. If they say goodbye, call {END_VOICE}.',
    ]
    if desktop_mode:
        parts.append(
            'Desktop mode is on: keep replies extra concise and hands-free. While desktop actions run, '
            'you may receive short progress updates (such as opening an app, looking at a window, or '
            'clicking a target): narrate them aloud in a few natural words without talking over the '
            'person, and stop right away if they say stop.'
        )
    if history.strip():
        parts.append('The chat so far (most recent last):\n' + history.strip()[-HISTORY_CHARS:])
    return '\n\n'.join(parts)


# ------------------------------------------------------------ OpenAI Realtime

def openai_session(*, instructions: str, voice: str, tools: list[dict]) -> dict:
    return {'type': 'session.update', 'session': {
        'type': 'realtime', 'output_modalities': ['audio'], 'instructions': instructions,
        'audio': {
            'input': {'format': {'type': 'audio/pcm', 'rate': INPUT_RATES['openai']},
                      'turn_detection': {'type': 'semantic_vad', 'create_response': True, 'interrupt_response': True},
                      'transcription': {'model': OPENAI_TRANSCRIBE_MODEL}},
            'output': {'format': {'type': 'audio/pcm', 'rate': OUTPUT_RATE}, 'voice': voice},
        },
        'tools': [{'type': 'function', **t} for t in tools], 'tool_choice': 'auto',
    }}


def openai_audio(pcm: bytes) -> dict:
    return {'type': 'input_audio_buffer.append', 'audio': base64.b64encode(pcm).decode()}


def openai_say(text: str) -> list[dict]:
    return [{'type': 'conversation.item.create', 'item': {
        'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': text}]}},
        {'type': 'response.create'}]


def openai_tool_result(call_id: str, output: str) -> list[dict]:
    return [{'type': 'conversation.item.create', 'item': {
        'type': 'function_call_output', 'call_id': call_id, 'output': output}},
        {'type': 'response.create'}]


def openai_to_browser(event: dict) -> list[dict | bytes]:
    """What one OpenAI server event means for the page."""
    kind = event.get('type')
    if kind == 'response.output_audio.delta':
        data = base64.b64decode(event.get('delta') or '')
        return [data] if data else []
    if kind == 'response.output_audio_transcript.delta':
        return [{'type': 'agent_text', 'delta': str(event.get('delta') or '')}]
    if kind == 'input_audio_buffer.speech_started':
        return [{'type': 'speech_started'}]
    if kind == 'conversation.item.input_audio_transcription.delta':
        delta = str(event.get('delta') or '')
        return [{'type': 'partial_user_text', 'text': delta}] if delta else []
    if kind == 'conversation.item.input_audio_transcription.completed':
        return [{'type': 'user_text', 'text': str(event.get('transcript') or '').strip()}]
    if kind == 'response.output_item.done':
        item = event.get('item') or {}
        if item.get('type') == 'function_call':
            try:
                args = json.loads(item.get('arguments') or '{}')
            except ValueError:
                args = {}
            return [{'type': 'tool', 'call_id': str(item.get('call_id') or ''), 'name': str(item.get('name') or ''),
                     'args': args if isinstance(args, dict) else {}}]
        return []
    if kind == 'response.done':
        response = event.get('response') or {}
        if response.get('status') == 'failed':
            details = response.get('status_details') or {}
            message = str((details.get('error') or {}).get('message') or 'The answer failed.')
            return [{'type': 'error', 'message': message}, {'type': 'turn_done'}]
        return [{'type': 'turn_done'}]
    if kind == 'error':
        error = event.get('error') or {}
        if error.get('code') in ('response_cancel_not_active', 'conversation_already_has_active_response'):
            return []
        return [{'type': 'error', 'message': str(error.get('message') or error.get('code') or 'Live voice failed.')}]
    return []


# ------------------------------------------------------------ Gemini Live

def gemini_session(*, model: str, instructions: str, voice: str, tools: list[dict], handle: str = '') -> dict:
    setup: dict[str, Any] = {
        'model': model if model.startswith('models/') else f'models/{model}',
        'generationConfig': {'responseModalities': ['AUDIO'],
                             'speechConfig': {'voiceConfig': {'prebuiltVoiceConfig': {'voiceName': voice}}}},
        'systemInstruction': {'parts': [{'text': instructions}]},
        'tools': [{'functionDeclarations': tools}],
        'inputAudioTranscription': {},
        'outputAudioTranscription': {},
        # Audio sessions stop at 15 minutes without this; the connection itself
        # lasts about 10, so it is resumed with the latest handle.
        'contextWindowCompression': {'slidingWindow': {}},
        'sessionResumption': {'handle': handle} if handle else {},
    }
    return {'setup': setup}


def gemini_audio(pcm: bytes) -> dict:
    return {'realtimeInput': {'audio': {'data': base64.b64encode(pcm).decode(),
                                        'mimeType': f'audio/pcm;rate={INPUT_RATES["google"]}'}}}


def gemini_say(text: str) -> list[dict]:
    return [{'clientContent': {'turns': [{'role': 'user', 'parts': [{'text': text}]}], 'turnComplete': True}}]


def gemini_tool_result(call_id: str, name: str, output: str) -> list[dict]:
    return [{'toolResponse': {'functionResponses': [
        {'id': call_id, 'name': name, 'response': {'result': output}}]}}]


@dataclass
class GeminiState:
    handle: str = ''
    going_away: bool = False
    partial_transcript: str = ''


def gemini_to_browser(message: dict, state: GeminiState) -> list[dict | bytes]:
    out: list[dict | bytes] = []
    update = message.get('sessionResumptionUpdate') or {}
    if update.get('resumable') and update.get('newHandle'):
        state.handle = str(update['newHandle'])
    if 'goAway' in message:
        state.going_away = True
    for call in (message.get('toolCall') or {}).get('functionCalls') or []:
        args = call.get('args') or {}
        out.append({'type': 'tool', 'call_id': str(call.get('id') or ''), 'name': str(call.get('name') or ''),
                    'args': args if isinstance(args, dict) else {}})
    content = message.get('serverContent') or {}
    if content.get('interrupted'):
        state.partial_transcript = ''
        out.append({'type': 'interrupted'})
    input_tx = content.get('inputTranscription') or {}
    heard = input_tx.get('text')
    has_model_output = bool(
        (content.get('modelTurn') or {}).get('parts')
        or (content.get('outputTranscription') or {}).get('text')
        or content.get('turnComplete')
    )
    if heard:
        heard_str = str(heard)
        is_finished = bool(input_tx.get('finished'))
        out.append({'type': 'user_text', 'text': heard_str, 'partial': not is_finished})
        is_incremental = input_tx.get('finished') is False or (
            not is_finished and not has_model_output
        )
        if is_incremental:
            state.partial_transcript = (state.partial_transcript + heard_str)[-2000:]
            partial_clean = state.partial_transcript.strip()
            if partial_clean:
                out.append({'type': 'partial_user_text', 'text': partial_clean})
        elif is_finished:
            state.partial_transcript = ''
    for part in (content.get('modelTurn') or {}).get('parts') or []:
        data = (part.get('inlineData') or {}).get('data')
        if data:
            out.append(base64.b64decode(data))
    words = (content.get('outputTranscription') or {}).get('text')
    if words:
        out.append({'type': 'agent_text', 'delta': str(words)})
    if has_model_output:
        state.partial_transcript = ''
    if content.get('turnComplete'):
        out.append({'type': 'turn_done'})
    return out


# ------------------------------------------------------------ tickets

@dataclass
class Ticket:
    user_key: str
    provider: str
    api_key: str
    model: str
    voice: str
    instructions: str
    tools: list[dict]
    desktop_mode: bool = False
    session_id: str = ''
    agent_id: str = ''
    agent_name: str = ''
    expires: float = field(default_factory=lambda: time.monotonic() + TICKET_TTL_S)


_tickets: dict[str, Ticket] = {}


def issue(ticket: Ticket) -> str:
    now = time.monotonic()
    for key, t in list(_tickets.items()):
        if t.expires < now:
            _tickets.pop(key, None)
    token = secrets.token_urlsafe(24)
    _tickets[token] = ticket
    return token


def redeem(token: str) -> Ticket | None:
    ticket = _tickets.pop(token, None)
    if ticket is None or ticket.expires < time.monotonic():
        return None
    return ticket


async def classic_capabilities(user_key: str, *, reader: Any = None) -> dict[str, Any]:
    """Resolve STT + TTS capabilities for classic voice mode (local Whisper /
    keyed STT + agent/CLI turn + local offline TTS or browser speech)."""
    from cognitrix.api.routes.audio import _effective, _load
    from cognitrix.providers.transcription import provider_ready

    row = await _load(user_key)
    stt_provider, stt_model, stt_key = _effective(row)
    stt_ready = provider_ready(stt_provider, stt_key)
    tts_provider = str(getattr(reader, 'provider', '') or '') if reader else ''
    tts_voice = str(getattr(reader, 'voice', '') or '') if reader else ''
    return {
        'stt_provider': stt_provider,
        'stt_model': stt_model,
        'stt_ready': stt_ready,
        'tts_provider': tts_provider or 'browser',
        'tts_voice': tts_voice,
    }


def classic_start_payload(
    capabilities: dict[str, Any],
    *,
    desktop_mode: bool = False,
) -> dict[str, Any]:
    """Response payload for ``POST /audio/live`` when realtime WebSocket API keys
    are absent and the client should use classic voice mode."""
    stt_provider = str(capabilities.get('stt_provider') or '')
    stt_model = str(capabilities.get('stt_model') or '')
    stt_ready = bool(capabilities.get('stt_ready'))
    tts_provider = str(capabilities.get('tts_provider') or 'browser')
    tts_voice = str(capabilities.get('tts_voice') or '')
    reason = (
        'No realtime voice API key is configured; using classic voice mode '
        '(speech-to-text, agent reply, and local/browser speech).'
        if stt_ready
        else 'No realtime voice API key is configured; classic voice mode is available '
        'once Local (Whisper) or a speech-to-text key is set up under Settings, Voice.'
    )
    return {
        'mode': CLASSIC_MODE,
        'path': '',
        'provider': CLASSIC_MODE,
        'model': stt_model,
        'voice': tts_voice,
        'stt_provider': stt_provider,
        'stt_model': stt_model,
        'stt_ready': stt_ready,
        'tts_provider': tts_provider,
        'tts_voice': tts_voice,
        'input_rate': CLASSIC_INPUT_RATE,
        'output_rate': OUTPUT_RATE,
        'desktop_mode': desktop_mode,
        'reason': reason,
    }


# ------------------------------------------------------------ the relay

class Upstream:
    """One connection to the live model; reopened when the provider ends it."""

    def __init__(self, ticket: Ticket):
        self.t = ticket
        self.ws: Any = None
        self.gemini = GeminiState()
        self.response_active: bool = False

    async def open(self) -> None:
        import websockets

        t = self.t
        self.response_active = False
        if t.provider == 'openai':
            from cognitrix.app_settings import get as app_setting
            from cognitrix.providers.base import _DEFAULT_BASE_URLS, assert_key_destination_allowed
            from cognitrix.providers.speech import realtime_url

            base_url = (app_setting('OPENAI_BASE_URL') or _DEFAULT_BASE_URLS.get('openai', '')).rstrip('/')
            assert_key_destination_allowed(base_url, t.api_key)
            self.ws = await websockets.connect(realtime_url(base_url, t.model),
                                               additional_headers={'Authorization': f'Bearer {t.api_key}'},
                                               max_size=None, open_timeout=15)
            await self.ws.send(json.dumps(openai_session(instructions=t.instructions, voice=t.voice, tools=t.tools)))
            return
        from cognitrix.meetings.voice import GEMINI_LIVE_URL

        self.ws = await websockets.connect(GEMINI_LIVE_URL, additional_headers={'x-goog-api-key': t.api_key},
                                           max_size=None, open_timeout=15)
        self.gemini.going_away = False
        await self.ws.send(json.dumps(gemini_session(model=t.model, instructions=t.instructions, voice=t.voice,
                                                     tools=t.tools, handle=self.gemini.handle)))
        async for raw in self.ws:
            message = json.loads(raw)
            if 'setupComplete' in message:
                return
            if message.get('error'):
                raise RuntimeError(str(message['error']))

    async def close(self) -> None:
        self.response_active = False
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:  # noqa: BLE001 - already gone
                pass
            self.ws = None

    async def send(self, events: list[dict]) -> None:
        if self.ws is None:
            return
        for event in events:
            await self.ws.send(json.dumps(event))

    async def audio(self, pcm: bytes) -> None:
        if self.ws is None or not pcm:
            return
        await self.send([openai_audio(pcm) if self.t.provider == 'openai' else gemini_audio(pcm)])

    async def from_page(self, msg: dict) -> None:
        kind = msg.get('type')
        openai = self.t.provider == 'openai'
        if kind == 'say':
            text = str(msg.get('text') or '').strip()[:20000]
            if text:
                if openai:
                    self.response_active = True
                await self.send(openai_say(text) if openai else gemini_say(text))
        elif kind == 'tool_result':
            call_id = str(msg.get('call_id') or '')
            output = str(msg.get('output') or '')[:20000]
            if call_id:
                if openai:
                    self.response_active = True
                await self.send(openai_tool_result(call_id, output) if openai
                                else gemini_tool_result(call_id, str(msg.get('name') or ''), output))
        elif kind == 'cancel' and openai:
            await self.send([{'type': 'response.cancel'}])

    def to_page(self, raw: str | bytes) -> list[dict | bytes]:
        message = json.loads(raw)
        if self.t.provider == 'openai':
            kind = message.get('type')
            if kind in ('response.created', 'response.output_audio.delta', 'response.output_audio_transcript.delta'):
                self.response_active = True
            elif kind == 'response.done':
                self.response_active = False
            elif kind == 'error':
                code = (message.get('error') or {}).get('code')
                if code == 'conversation_already_has_active_response':
                    self.response_active = True
                elif code == 'response_cancel_not_active':
                    self.response_active = False
            return openai_to_browser(message)
        return gemini_to_browser(message, self.gemini)


def _closed_reason(exc: BaseException) -> str:
    rcvd = getattr(exc, 'rcvd', None)
    return str(getattr(rcvd, 'reason', '') or exc)[:300]


def _open_error(provider: str, exc: BaseException) -> str:
    from cognitrix.meetings.voice import _status_message

    label = 'OpenAI' if provider == 'openai' else 'Google Gemini'
    response = getattr(exc, 'response', None)
    if response is not None and getattr(response, 'status_code', None):
        return _status_message(label, response.status_code)
    reason = _closed_reason(exc)
    return f'{label} live voice could not start: {reason}' if reason else f'{label} live voice could not start.'


async def relay(websocket: Any, ticket: Ticket) -> None:
    """Carry one live voice conversation between the page and the model
    until the page leaves."""
    from fastapi import WebSocketDisconnect

    from cognitrix.sessions import voice_desktop

    upstream = Upstream(ticket)

    async def tell(event: dict) -> None:
        await websocket.send_text(json.dumps(event))

    try:
        await upstream.open()
    except Exception as exc:  # noqa: BLE001 - the page shows why
        logger.info('Live voice could not start: %s', exc)
        await tell({'type': 'error', 'message': _open_error(ticket.provider, exc), 'fatal': True})
        await websocket.close()
        return
    await tell({'type': 'ready', 'provider': ticket.provider, 'model': ticket.model, 'voice': ticket.voice,
                'input_rate': INPUT_RATES[ticket.provider], 'output_rate': OUTPUT_RATE,
                'desktop_mode': ticket.desktop_mode})

    speculator = (
        voice_desktop.VoiceDesktopSpeculator(
            ticket.user_key,
            session_id=ticket.session_id,
            agent_id=ticket.agent_id,
        )
        if ticket.desktop_mode else None
    )
    narrator = (
        voice_desktop.VoiceProgressNarrator(agent_name=ticket.agent_name, agent_id=ticket.agent_id)
        if ticket.desktop_mode else None
    )

    page_gone = asyncio.Event()
    reconnects = 0
    user_speaking = False
    partial_buffer = ''
    gemini_heard_buffer = ''

    async def _finalize_speculation(final_text: str) -> None:
        if speculator is None:
            return
        warm = await speculator.consume_or_discard(final_text)
        if warm:
            try:
                from cognitrix.memory import speculative

                stash = getattr(speculative, 'stash_voice_warm', None)
                if callable(stash):
                    stash(ticket.user_key, ticket.session_id, warm, query=final_text)
            except Exception:  # noqa: BLE001 - handoff is best-effort
                logger.debug('Voice speculative warm stash failed', exc_info=True)
            await tell({'type': 'speculative_ready', 'kinds': sorted(warm.keys())})

    async def page_to_model() -> None:
        nonlocal partial_buffer
        try:
            while True:
                msg = await websocket.receive()
                if msg.get('type') == 'websocket.disconnect':
                    break
                try:
                    if msg.get('bytes') is not None:
                        await upstream.audio(msg['bytes'])
                    elif msg.get('text') is not None:
                        data = json.loads(msg['text'])
                        if isinstance(data, dict):
                            kind = data.get('type')
                            if kind == 'partial_transcript':
                                if speculator is not None:
                                    text = str(data.get('text') or '').strip()[:2000]
                                    if text:
                                        partial_buffer = text
                                        speculator.on_partial_transcript(text)
                                continue
                            if kind == 'progress':
                                if narrator is not None:
                                    if ticket.provider == 'openai' and upstream.response_active:
                                        continue
                                    tool = str(data.get('tool') or '').strip()
                                    label = str(data.get('label') or '').strip()
                                    raw_details = data.get('details')
                                    details = raw_details if isinstance(raw_details, dict) else None
                                    cue = narrator.should_narrate(
                                        tool, label, details=details, user_speaking=user_speaking,
                                    )
                                    if cue:
                                        if data.get('overlay', True):
                                            narrator.emit_overlay_note(cue)
                                        await upstream.from_page({'type': 'say', 'text': cue})
                                continue
                            await upstream.from_page(data)
                except (ValueError, TypeError):
                    continue
                except Exception:  # noqa: BLE001 - upstream reconnecting; drop this frame
                    continue
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            page_gone.set()

    async def model_to_page() -> None:
        nonlocal reconnects, user_speaking, partial_buffer, gemini_heard_buffer
        while not page_gone.is_set():
            ws = upstream.ws
            reason = ''
            try:
                async for raw in ws:
                    for item in upstream.to_page(raw):
                        if isinstance(item, bytes):
                            await websocket.send_bytes(item)
                            continue
                        event_type = item.get('type')
                        if event_type == 'speech_started':
                            user_speaking = True
                            partial_buffer = ''
                            gemini_heard_buffer = ''
                            if narrator is not None:
                                narrator.reset()
                            await tell(item)
                        elif event_type == 'interrupted':
                            user_speaking = True
                            partial_buffer = ''
                            gemini_heard_buffer = ''
                            if narrator is not None:
                                narrator.reset()
                            await tell(item)
                        elif event_type == 'partial_user_text':
                            user_speaking = True
                            raw_text = str(item.get('text') or '')
                            if ticket.provider == 'openai':
                                partial_buffer = (partial_buffer + raw_text)[-2000:]
                                current_partial = partial_buffer.strip()
                            else:
                                partial_buffer = raw_text[:2000]
                                current_partial = partial_buffer.strip()
                            if current_partial:
                                if speculator is not None:
                                    speculator.on_partial_transcript(current_partial)
                                await tell({'type': 'partial_user_text', 'text': current_partial})
                        elif event_type == 'user_text':
                            await tell(item)
                            if item.get('partial'):
                                user_speaking = True
                                gemini_heard_buffer = (gemini_heard_buffer + str(item.get('text') or ''))[-2000:]
                            else:
                                user_speaking = False
                                item_text = str(item.get('text') or '').strip()
                                if ticket.provider != 'openai' and gemini_heard_buffer.strip():
                                    prior = gemini_heard_buffer.strip()
                                    if item_text and not item_text.startswith(prior):
                                        final_text = f'{gemini_heard_buffer}{item.get("text") or ""}'.strip()[:2000]
                                    else:
                                        final_text = (item_text or prior)[:2000]
                                else:
                                    final_text = item_text[:2000]
                                partial_buffer = ''
                                gemini_heard_buffer = ''
                                if narrator is not None:
                                    narrator.reset()
                                await _finalize_speculation(final_text)
                        else:
                            if event_type in ('agent_text', 'tool', 'turn_done'):
                                user_speaking = False
                                if ticket.provider != 'openai':
                                    final_text = gemini_heard_buffer.strip() or partial_buffer.strip()
                                    if final_text:
                                        gemini_heard_buffer = ''
                                        partial_buffer = ''
                                        await _finalize_speculation(final_text)
                                if event_type == 'turn_done':
                                    partial_buffer = ''
                                    gemini_heard_buffer = ''
                            await tell(item)
            except Exception as exc:  # noqa: BLE001 - closed by the provider
                reason = _closed_reason(exc)
            if page_gone.is_set():
                return
            # The provider ended the connection (Gemini does every ~10 minutes,
            # OpenAI at its session limit): open a new one and carry on.
            reconnects += 1
            if reconnects > MAX_RECONNECTS:
                await tell({'type': 'error', 'message': 'Live voice stopped after too many reconnects.', 'fatal': True})
                return
            await tell({'type': 'reconnecting'})
            await upstream.close()
            try:
                await upstream.open()
            except Exception as exc:  # noqa: BLE001
                message = _open_error(ticket.provider, exc)
                if reason:
                    message += f' (it had closed: {reason})'
                await tell({'type': 'error', 'message': message, 'fatal': True})
                return
            await tell({'type': 'ready', 'provider': ticket.provider, 'model': ticket.model, 'voice': ticket.voice,
                        'input_rate': INPUT_RATES[ticket.provider], 'output_rate': OUTPUT_RATE,
                        'desktop_mode': ticket.desktop_mode, 'resumed': True})

    tasks = [asyncio.create_task(page_to_model()), asyncio.create_task(model_to_page())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        if speculator is not None:
            speculator.cancel_all()
        for task in tasks:
            task.cancel()
        await upstream.close()
        try:
            await websocket.close()
        except (RuntimeError, WebSocketDisconnect):
            pass
