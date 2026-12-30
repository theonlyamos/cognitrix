"""Live voice mode in chats on a realtime model (cognitrix/sessions/live_voice.py
and the /audio/live routes)."""
from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_tools_and_instructions_make_the_live_model_the_agents_voice():
    from cognitrix.sessions import live_voice

    names = [t['name'] for t in live_voice.live_tools('Ada')]
    assert names == ['ask_agent', 'stop_agent', 'answer_approval', 'answer_question', 'end_voice']
    text = live_voice.instructions('Ada', 'person: hi\nagent: hello', 'Plans trips.')
    assert 'voice of Ada' in text and 'Plans trips.' in text and 'ask_agent' in text
    assert text.endswith('person: hi\nagent: hello')
    long = live_voice.instructions('Ada', 'x' * 50000)
    assert len(long) < live_voice.HISTORY_CHARS + 3000


def test_openai_session_and_events():
    from cognitrix.sessions import live_voice

    session = live_voice.openai_session(instructions='hi', voice='marin', tools=live_voice.live_tools('Ada'))['session']
    assert session['audio']['input']['format']['rate'] == 24000
    assert session['audio']['input']['turn_detection']['type'] == 'semantic_vad'
    assert session['audio']['input']['transcription']['model'] == live_voice.OPENAI_TRANSCRIBE_MODEL
    assert session['tools'][0]['type'] == 'function'
    to = live_voice.openai_to_browser
    assert to({'type': 'response.output_audio.delta', 'delta': base64.b64encode(b'\1\2').decode()}) == [b'\1\2']
    assert to({'type': 'input_audio_buffer.speech_started'}) == [{'type': 'speech_started'}]
    assert to({'type': 'conversation.item.input_audio_transcription.completed', 'transcript': ' hi '}) == [
        {'type': 'user_text', 'text': 'hi'}]
    call = to({'type': 'response.output_item.done', 'item': {
        'type': 'function_call', 'call_id': 'c1', 'name': 'ask_agent', 'arguments': '{"request": "book it"}'}})
    assert call == [{'type': 'tool', 'call_id': 'c1', 'name': 'ask_agent', 'args': {'request': 'book it'}}]
    assert to({'type': 'response.done', 'response': {'status': 'completed'}}) == [{'type': 'turn_done'}]
    assert to({'type': 'error', 'error': {'code': 'response_cancel_not_active'}}) == []
    result = live_voice.openai_tool_result('c1', 'started')
    assert result[0]['item'] == {'type': 'function_call_output', 'call_id': 'c1', 'output': 'started'}
    assert result[1] == {'type': 'response.create'}


def test_gemini_session_resumes_and_events():
    from cognitrix.sessions import live_voice

    setup = live_voice.gemini_session(model='gemini-4-live', instructions='hi', voice='Kore', tools=[])['setup']
    assert setup['model'] == 'models/gemini-4-live'
    assert setup['inputAudioTranscription'] == {} and setup['contextWindowCompression'] == {'slidingWindow': {}}
    assert setup['sessionResumption'] == {}
    again = live_voice.gemini_session(model='gemini-4-live', instructions='hi', voice='Kore', tools=[], handle='h1')
    assert again['setup']['sessionResumption'] == {'handle': 'h1'}
    assert live_voice.gemini_audio(b'\0\0')['realtimeInput']['audio']['mimeType'] == 'audio/pcm;rate=16000'

    state = live_voice.GeminiState()
    out = live_voice.gemini_to_browser({
        'sessionResumptionUpdate': {'resumable': True, 'newHandle': 'h2'},
        'serverContent': {'inputTranscription': {'text': 'book'},
                          'modelTurn': {'parts': [{'inlineData': {'data': base64.b64encode(b'\3').decode()}}]},
                          'outputTranscription': {'text': 'On it'}, 'turnComplete': True}}, state)
    assert out == [{'type': 'user_text', 'text': 'book', 'partial': True}, b'\3',
                   {'type': 'agent_text', 'delta': 'On it'}, {'type': 'turn_done'}]
    assert state.handle == 'h2'
    calls = live_voice.gemini_to_browser({'toolCall': {'functionCalls': [
        {'id': 'f1', 'name': 'stop_agent', 'args': {}}]}}, state)
    assert calls == [{'type': 'tool', 'call_id': 'f1', 'name': 'stop_agent', 'args': {}}]
    assert live_voice.gemini_to_browser({'serverContent': {'interrupted': True}}, state) == [{'type': 'interrupted'}]
    live_voice.gemini_to_browser({'goAway': {'timeLeft': '5s'}}, state)
    assert state.going_away
    response = live_voice.gemini_tool_result('f1', 'stop_agent', 'stopped')[0]['toolResponse']['functionResponses'][0]
    assert response == {'id': 'f1', 'name': 'stop_agent', 'response': {'result': 'stopped'}}


def test_tickets_are_one_use():
    from cognitrix.sessions import live_voice

    t = live_voice.Ticket('u1', 'google', 'k', 'gemini-4-live', 'Kore', 'hi', [])
    token = live_voice.issue(t)
    assert live_voice.redeem(token) is t
    assert live_voice.redeem(token) is None
    assert live_voice.redeem('nope') is None


class FakeUpstreamSocket:
    """Stands in for the provider's websocket."""

    def __init__(self, messages):
        self.sent: list[dict] = []
        self.messages = list(messages)
        self.closed = False

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def close(self):
        self.closed = True

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.messages:
            return self.messages.pop(0)
        await asyncio.sleep(3600)


def _app(monkeypatch, provider='google', key='g-key'):
    from cognitrix.api.routes import live_voice as routes
    from cognitrix.common.security import AuthContext, get_auth_context, jwt_only
    from cognitrix.meetings import voice

    async def voices_for(user_id, settings):
        talker = voice.Voice(provider, key, 'Kore', settings.realtime_model or 'gemini-4-live')
        return voice.Voice(), talker

    monkeypatch.setattr(voice, 'voices_for', voices_for)
    app = FastAPI()
    app.include_router(routes.live_voice_api)
    ctx = AuthContext(user=SimpleNamespace(id='u1', name='Amos'))
    app.dependency_overrides[jwt_only] = lambda: ctx
    app.dependency_overrides[get_auth_context] = lambda: ctx
    return TestClient(app)


def test_start_needs_a_live_key(monkeypatch):
    from cognitrix.api.routes import audio

    async def no_row(_user_key):
        return None

    monkeypatch.setattr(audio, '_load', no_row)
    client = _app(monkeypatch, key='')
    res = client.post('/audio/live', json={})
    assert res.status_code == 200
    body = res.json()
    assert body['mode'] == 'classic' and body['path'] == '' and body['provider'] == 'classic'


def test_socket_relays_audio_both_ways_and_tool_results(monkeypatch):
    from cognitrix.sessions import live_voice

    upstream = FakeUpstreamSocket([json.dumps({'serverContent': {
        'modelTurn': {'parts': [{'inlineData': {'data': base64.b64encode(b'\5\6').decode()}}]},
        'outputTranscription': {'text': 'Hi there'}, 'turnComplete': True}}),
        json.dumps({'toolCall': {'functionCalls': [{'id': 'f1', 'name': 'ask_agent', 'args': {'request': 'x'}}]}})])

    async def open_(self):
        self.ws = upstream

    monkeypatch.setattr(live_voice.Upstream, 'open', open_)
    client = _app(monkeypatch)
    start = client.post('/audio/live', json={'model': 'gemini-4-live'}).json()
    assert start['provider'] == 'google' and start['input_rate'] == 16000 and start['model'] == 'gemini-4-live'
    with client.websocket_connect('/' + start['path']) as ws:
        assert json.loads(ws.receive_text())['type'] == 'ready'
        assert ws.receive_bytes() == b'\5\6'
        assert json.loads(ws.receive_text()) == {'type': 'agent_text', 'delta': 'Hi there'}
        assert json.loads(ws.receive_text()) == {'type': 'turn_done'}
        tool = json.loads(ws.receive_text())
        assert tool['name'] == 'ask_agent' and tool['call_id'] == 'f1'
        ws.send_bytes(b'\1\0\2\0')
        ws.send_text(json.dumps({'type': 'tool_result', 'call_id': 'f1', 'name': 'ask_agent', 'output': 'started'}))
        ws.send_text(json.dumps({'type': 'say', 'text': 'Ada finished.'}))
        for _ in range(50):
            if len(upstream.sent) >= 3:
                break
            import time
            time.sleep(0.02)
    assert upstream.sent[0]['realtimeInput']['audio']['data'] == base64.b64encode(b'\1\0\2\0').decode()
    assert upstream.sent[1]['toolResponse']['functionResponses'][0]['response'] == {'result': 'started'}
    assert upstream.sent[2]['clientContent']['turns'][0]['parts'][0]['text'] == 'Ada finished.'
    # The ticket was used up.
    import pytest
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect), client.websocket_connect('/' + start['path']) as ws:
        ws.receive_text()
