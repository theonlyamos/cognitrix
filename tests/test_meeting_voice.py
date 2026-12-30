"""Speaking out loud in calls: the pieces that don't need a whole call
(cognitrix/meetings/voice.py and the sandbox's player in computer/sandbox/audio.py)."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import stat
import time
from types import SimpleNamespace

import pytest


def test_answers_are_read_first_sentence_alone_then_in_bigger_pieces():
    from cognitrix.meetings.voice import sentences

    parts = sentences('Yes. The launch is on Friday. Kofi owns the notes. Ada sends the recap!  ')
    assert parts[0] == 'Yes.'
    assert ' '.join(parts) == 'Yes. The launch is on Friday. Kofi owns the notes. Ada sends the recap!'
    long = sentences('word ' * 200, size=100)
    assert all(len(p) <= 100 for p in long) and len(long) > 5
    assert sentences('   ') == []


def test_sound_is_resampled_for_the_live_voice_model():
    from array import array

    from cognitrix.meetings.voice import resample

    pcm = array('h', [0, 1000, 2000, 3000] * 400).tobytes()
    out = resample(pcm, 16000, 24000)
    assert len(out) // 2 == 2400
    assert resample(pcm, 16000, 16000) == pcm and resample(b'', 16000, 24000) == b''


@pytest.fixture
async def voice_db(tmp_path):
    from odbms import DBMS

    from cognitrix.meetings.extras import MeetingSettings
    from cognitrix.models.voice_settings import FishVoice, VoiceSettings

    db_file = str(tmp_path / 'v.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    for model in (FishVoice, VoiceSettings, MeetingSettings):
        create = model.create_table_async
        await create()


def _view(*names):
    return SimpleNamespace(elements=[SimpleNamespace(name=n, role='push button', enabled=True) for n in names])


def test_the_microphone_button_is_read_by_what_pressing_it_does():
    from cognitrix.meetings.voice import find_mic

    assert find_mic(_view('Mute all', 'Turn off microphone (ctrl + d)')) == ('on', 1)
    assert find_mic(_view('Turn on microphone (ctrl + d)')) == ('off', 0)
    assert find_mic(_view('Unmute (Ctrl+Shift+M)'))[0] == 'off'
    assert find_mic(_view('Mute mic'))[0] == 'on'
    # Other people's controls and "mute everyone" are never the agent's own button.
    assert find_mic(_view('Mute all', 'Mute Kofi Mensah', 'Unmute everyone')) == ('', None)


def test_openai_realtime_gets_one_answer_with_the_question_sound_and_its_tools():
    from cognitrix.meetings import voice

    events = voice.openai_events(instructions='Be brief.', voice='marin', text='<transcript>x</transcript>',
                                 audio24=b'\0\0' * 10, tools=voice.realtime_tools('Sam', True))
    session, response = events[0]['session'], events[1]['response']
    assert session['audio']['input']['turn_detection'] is None  # it answers only when asked
    assert response['conversation'] == 'none' and response['output_modalities'] == ['audio']
    content = response['input'][0]['content']
    assert content[0]['type'] == 'input_text' and content[1]['type'] == 'input_audio'
    assert [t['name'] for t in response['tools']] == ['stay_quiet', 'ask_owner']
    assert [t['name'] for t in voice.realtime_tools('Sam', False)] == ['stay_quiet']


def test_openai_realtime_events_are_read():
    from cognitrix.meetings import voice

    pcm = base64.b64encode(b'\1\0' * 4).decode()
    assert voice.openai_event({'type': 'response.output_audio.delta', 'delta': pcm}) == ('audio', b'\1\0' * 4)
    assert voice.openai_event({'type': 'response.output_audio_transcript.delta', 'delta': 'Hi'}) == ('text', 'Hi')
    call = {'type': 'response.output_item.done', 'item': {'type': 'function_call', 'name': 'ask_owner',
                                                         'arguments': json.dumps({'question': 'Monday?'})}}
    assert voice.openai_event(call) == ('tool', ('ask_owner', {'question': 'Monday?'}))
    assert voice.openai_event({'type': 'response.done', 'response': {'status': 'completed'}}) == ('done', None)
    assert voice.openai_event({'type': 'rate_limits.updated'}) is None
    with pytest.raises(voice.RealtimeError):
        voice.openai_event({'type': 'error', 'error': {'message': 'bad key'}})


def test_gemini_live_messages_are_read():
    from cognitrix.meetings import voice

    setup = voice.gemini_setup(model='gemini-live', instructions='Be brief.', voice='Kore',
                               tools=voice.realtime_tools('Sam', False))
    assert setup['setup']['model'] == 'models/gemini-live'
    assert setup['setup']['generationConfig']['responseModalities'] == ['AUDIO']
    data = base64.b64encode(b'\2\0').decode()
    got = voice.gemini_events({'serverContent': {'modelTurn': {'parts': [{'inlineData': {'data': data}}]},
                                                 'outputTranscription': {'text': 'Friday'}, 'turnComplete': True}})
    assert got == [('audio', b'\2\0'), ('text', 'Friday'), ('done', None)]
    quiet = voice.gemini_events({'toolCall': {'functionCalls': [{'name': 'stay_quiet', 'args': {}}]}})
    assert quiet == [('tool', ('stay_quiet', {})), ('done', None)]


async def test_voices_follow_the_settings_and_fall_back_to_a_service_with_a_key(monkeypatch):
    from cognitrix.api.routes import audio
    from cognitrix.meetings import voice

    async def load(_user):
        return None

    monkeypatch.setattr(audio, '_load', load)
    monkeypatch.setattr(audio, '_speech_key', lambda row, p: 'g-key' if p == 'google' else '')
    settings = SimpleNamespace(speech_provider='openai', speech_voice='Puck', realtime_provider='',
                               realtime_voice='nobody', realtime_model='')
    reader, talker = await voice.voices_for('u1', settings)
    assert (reader.provider, reader.api_key, reader.voice) == ('google', 'g-key', 'Puck')
    assert talker.provider == 'google' and talker.voice == 'Kore' and talker.model == voice.GEMINI_LIVE_DEFAULT
    monkeypatch.setattr(audio, '_speech_key', lambda row, p: '')
    reader, talker = await voice.voices_for('u1', settings)
    assert not reader and not talker


async def test_gemini_4_live_can_be_picked_per_call_or_as_the_default(monkeypatch):
    from cognitrix import app_settings
    from cognitrix.api.routes import audio
    from cognitrix.meetings import voice
    from cognitrix.providers import google_models

    assert voice.GEMINI_LIVE_MODELS[0] == 'gemini-4-live'
    assert not any(google_models.is_retired(m) for m in voice.GEMINI_LIVE_MODELS)
    setup = voice.gemini_setup(model='gemini-4-live', instructions='hi', voice='Kore', tools=[])['setup']
    assert setup['model'] == 'models/gemini-4-live'
    assert 'thinkingConfig' not in setup['generationConfig']  # fast mode: blocking stay_quiet calls still work

    async def load(_user):
        return None

    monkeypatch.setattr(audio, '_load', load)
    monkeypatch.setattr(audio, '_speech_key', lambda row, p: 'g-key' if p == 'google' else '')
    picked = SimpleNamespace(speech_provider='', speech_voice='', realtime_provider='google',
                             realtime_voice='', realtime_model='gemini-4-live')
    _, talker = await voice.voices_for('u1', picked)
    assert talker.model == 'gemini-4-live'

    monkeypatch.setattr(app_settings, 'get', lambda name, default='': 'gemini-4-live'
                        if name == voice.GEMINI_LIVE_MODEL_ENV else default)
    _, talker = await voice.voices_for('u1', SimpleNamespace(**{**vars(picked), 'realtime_model': ''}))
    assert talker.model == 'gemini-4-live'
    setting = app_settings.registry()[voice.GEMINI_LIVE_MODEL_ENV]
    assert {v for v, _ in setting.options} >= {'', *voice.GEMINI_LIVE_MODELS}


async def test_a_gemini_model_never_goes_to_openai_when_the_keys_change(monkeypatch):
    from cognitrix.api.routes import audio
    from cognitrix.meetings import voice

    async def load(_user):
        return None

    monkeypatch.setattr(audio, '_load', load)
    monkeypatch.setattr(audio, '_speech_key', lambda row, p: 'o-key' if p == 'openai' else '')
    for provider in ('', 'google'):
        picked = SimpleNamespace(speech_provider='', speech_voice='', realtime_provider=provider,
                                 realtime_voice='', realtime_model='gemini-4-live')
        _, talker = await voice.voices_for('u1', picked)
        assert talker.provider == 'openai' and talker.model == voice.OPENAI_REALTIME_DEFAULT
    monkeypatch.setattr(audio, '_speech_key', lambda row, p: 'g-key' if p == 'google' else '')
    picked = SimpleNamespace(speech_provider='', speech_voice='', realtime_provider='openai',
                             realtime_voice='', realtime_model='gpt-realtime-2.1')
    _, talker = await voice.voices_for('u1', picked)
    assert talker.provider == 'google' and talker.model == voice.GEMINI_LIVE_DEFAULT
    assert voice.live_model_fits('google', 'models/gemini-4-live')
    assert voice.live_model_fits('openai', 'gpt-realtime-2.1') and not voice.live_model_fits('openai', 'gemini-4-live')


def test_meeting_settings_keep_the_speaking_choices():
    from cognitrix.meetings.extras import MeetingSettings

    row = MeetingSettings(user_id='u', voice_engine=None, mic=None, stop_on_talk=None, follow_ups=None)
    assert (row.voice_engine, row.mic, row.stop_on_talk, row.follow_ups) == ('speech', 'speaking', True, False)
    row = MeetingSettings(user_id='u', voice_engine='realtime', mic='manual', stop_on_talk=0, follow_ups=1)
    assert (row.voice_engine, row.mic, row.stop_on_talk, row.follow_ups) == ('realtime', 'manual', False, True)
    assert MeetingSettings(user_id='u', mic='always').mic == 'speaking'


# --- the sandbox's player -------------------------------------------------------


@pytest.fixture
def fake_pulse(tmp_path, monkeypatch):
    """pacat and paplay that take their time like real ones."""
    for name, body in (('pacat', 'cat > "$FAKE_OUT"\n'), ('paplay', 'sleep 2\n')):
        path = tmp_path / name
        path.write_text('#!/bin/sh\n' + body)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv('PATH', f'{tmp_path}{os.pathsep}{os.environ["PATH"]}')
    monkeypatch.setenv('FAKE_OUT', str(tmp_path / 'played.raw'))
    return tmp_path


def _wait(check, seconds=5.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


def test_a_stream_plays_what_arrives_and_ends(fake_pulse):
    from cognitrix.computer.sandbox import audio

    desk = audio.DesktopAudio('agent')
    desk.modules = ['1']  # ready
    first = desk.stream('a1', b'\1\0' * 100, rate=24000)
    assert first['ok'] and first['id'] == 'a1' and first['seconds'] == round(200 / 48000, 2)
    desk.stream('a1', b'\2\0' * 100)
    done = desk.stream('a1', end=True)
    assert done['ok']
    assert _wait(lambda: not desk.stream('a1')['playing'])
    assert (fake_pulse / 'played.raw').read_bytes() == b'\1\0' * 100 + b'\2\0' * 100
    assert desk.stream('other')['known'] is False
    assert desk.stream('b1', b'\0\0', rate=11025)['error'] == 'bad_request'


def test_someone_talking_over_a_stream_stops_it(fake_pulse):
    from cognitrix.computer.sandbox import audio

    desk = audio.DesktopAudio('agent')
    desk.modules = ['1']
    rec = desk.recorder = audio.Recorder('x.monitor')
    desk.stream('a1', b'\1\0' * 1000, stop_on_talk=0.2)
    rec.run_start = time.time()  # someone starts talking after the agent did
    assert _wait(lambda: desk.stream('a1')['interrupted'])
    assert _wait(lambda: not desk.stream('a1')['playing'])


def test_talking_over_a_clip_stops_it_and_hush_stops_it_too(fake_pulse):
    import threading

    from cognitrix.computer.sandbox import audio

    desk = audio.DesktopAudio('agent')
    desk.modules = ['1']
    rec = desk.recorder = audio.Recorder('x.monitor')
    wav = audio.wav_bytes(b'\0\0' * 1600)
    threading.Timer(0.3, lambda: setattr(rec, 'run_start', time.time())).start()
    out = desk.say(wav, '.wav', stop_on_talk=0.2)
    assert out['ok'] and out['interrupted'] and out['seconds'] < 1.8
    threading.Timer(0.3, desk.hush).start()
    out = desk.say(wav, '.wav')
    assert out['ok'] and out['hushed'] and out['seconds'] < 1.8
    # Talking that started before the agent did never counts.
    rec.run_start = time.time() - 5
    assert rec.talking_s(time.time()) == 0.0


def test_runs_of_talking_are_measured_across_short_breaths():
    from array import array

    from cognitrix.computer.sandbox import audio

    rec = audio.Recorder('x.monitor')
    loud = array('h', [3000, -3000] * (audio.FRAME_BYTES // 4)).tobytes()
    quiet = b'\0' * audio.FRAME_BYTES
    frames = [loud, loud, quiet, loud, quiet, quiet, quiet, quiet, quiet]

    class Stream:
        def __init__(self):
            self.frames = list(frames)

        def read(self, _n):
            if not self.frames:
                return b''
            frame = self.frames.pop(0)
            if not self.frames:
                Stream.end_run = rec.run_start
            elif len(self.frames) == 5:
                Stream.mid_run = rec.run_start
            return frame

    rec._proc = SimpleNamespace(stdout=Stream())
    rec._loop()
    assert Stream.mid_run > 0  # one quiet frame doesn't end the run
    assert Stream.end_run == 0.0  # four quiet frames do


# --- Fish Audio -----------------------------------------------------------------


def _fish_http(monkeypatch, module, handler):
    """Every httpx client ``module`` makes answers with ``handler``."""
    import httpx

    real = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs['transport'] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(module.httpx, 'AsyncClient', client)


async def test_fish_audio_reads_aloud_as_a_stream_of_pcm(monkeypatch):
    import httpx

    from cognitrix.providers import speech

    seen = {}

    def handler(request):
        seen['body'] = json.loads(request.content)
        seen['headers'] = request.headers
        return httpx.Response(200, content=b'\1\0\2\0\3')  # an odd byte waits for its pair

    _fish_http(monkeypatch, speech, handler)
    pieces = [p async for p in speech.fish_stream('Friday.', voice='a' * 32, api_key='fk')]
    assert b''.join(pieces) == b'\1\0\2\0'
    assert seen['body']['format'] == 'pcm' and seen['body']['sample_rate'] == 24000
    assert seen['body']['reference_id'] == 'a' * 32 and seen['headers']['authorization'] == 'Bearer fk'
    assert seen['headers']['model'] == 's3-pro'
    await speech.fish_stream('Friday.', model='s1', api_key='fk').__anext__()
    assert seen['headers']['model'] == 's3-pro'  # s1 retires; Fish would quietly read it with s2.1-pro
    await speech.fish_stream('[softly] Friday.', model='drama-3', api_key='fk').__anext__()
    assert seen['headers']['model'] == 'drama-3' and seen['body']['text'] == '[softly] Friday.'
    audio, mime = await speech.speak('Friday.', provider='fish', voice='not a voice!', api_key='fk')
    assert mime == 'audio/wav' and audio.startswith(b'RIFF') and 'reference_id' not in seen['body']


async def test_fish_audio_errors_are_said_plainly(monkeypatch):
    import httpx

    from cognitrix.providers import speech

    _fish_http(monkeypatch, speech, lambda request: httpx.Response(402, json={'message': 'no credit', 'status': 402}))
    with pytest.raises(speech.SpeechError, match='out of credit'):
        await speech.speak('Friday.', provider='fish', api_key='fk')


async def test_fish_audio_voices_are_listed_by_name_own_ones_first(monkeypatch):
    import httpx

    from cognitrix.providers import speech

    speech._fish_voices.clear()

    def handler(request):
        if request.url.params.get('self') == 'true':
            return httpx.Response(200, json={'items': [
                {'_id': 'b' * 32, 'title': 'My voice', 'type': 'tts', 'state': 'trained'},
                {'_id': 'c' * 32, 'title': 'Still training', 'type': 'tts', 'state': 'training'}]})
        return httpx.Response(200, json={'items': [
            {'_id': 'b' * 32, 'title': 'My voice', 'type': 'tts', 'state': 'trained'},
            {'_id': 'd' * 32, 'title': 'Narrator', 'type': 'tts', 'state': 'trained'}]})

    _fish_http(monkeypatch, speech, handler)
    voices = await speech.fish_voices('fk-key-123456')
    assert voices == [{'id': 'b' * 32, 'title': 'My voice', 'own': True, 'state': 'trained'},
                      {'id': 'c' * 32, 'title': 'Still training', 'own': True, 'state': 'training'},
                      {'id': 'd' * 32, 'title': 'Narrator', 'own': False, 'state': 'trained'}]
    # A key everyone on the server shares never lists its account's private voices.
    shared = await speech.fish_voices('fk-key-123456', account=False)
    assert [v['id'] for v in shared] == ['b' * 32, 'd' * 32] and not any(v['own'] for v in shared)
    assert speech.voice_allowed('fish', 'e' * 32) and not speech.voice_allowed('fish', 'bad voice')


async def test_fish_audio_transcribes_and_tells_speakers_apart(monkeypatch):
    import httpx

    from cognitrix.providers import transcription

    seen = []

    def handler(request):
        seen.append((request.headers['model'], request.content))
        return httpx.Response(200, json={
            'text': '<|speaker:0|>Hello there. [laughter] [Acme] <|speaker:1|>Hi.',
            'speaker_turns': [{'speaker': 'speaker:3', 'text': 'Hello there.'},
                              {'speaker': 'speaker:3', 'text': 'How are you?'},
                              {'speaker': 'speaker:1', 'text': 'Hi.'}]})

    _fish_http(monkeypatch, transcription, handler)
    wav = transcription._wav_bytes(b'\0\0' * 16000, transcription.WavInfo(16000, 1, 16, 44, 32000))
    text = await transcription.transcribe(wav, mime='audio/wav', provider='fish', model='', api_key='fk')
    assert text == 'Hello there. [laughter] [Acme] Hi.'  # only Fish's speaker marks go
    assert seen[0][0] == 'transcribe-2-pro' and b'name="ignore_timestamps"\r\n\r\ntrue' in seen[0][1]
    lines = await transcription.transcribe_speakers(wav, mime='audio/wav', provider='fish', model='transcribe-1',
                                                    api_key='fk', hints=['Acme', 'Ama Owusu', 'acme'])
    assert lines == 'Speaker 1: Hello there. How are you?\nSpeaker 2: Hi.'
    assert seen[1][0] == 'transcribe-2-pro'  # transcribe-1 retires; Fish would bill a bad name as it
    assert b'name="diarize"\r\n\r\ntrue' in seen[1][1]
    # Names that may come up go to Fish as key terms, one field each.
    assert seen[1][1].count(b'name="keyterms"') == 2 and b'Ama Owusu' in seen[1][1]
    # The older Pro model still tells speakers apart, but takes no key terms.
    await transcription.transcribe_speakers(wav, mime='audio/wav', provider='fish', model='transcribe-1-pro',
                                            api_key='fk', hints=['Acme'])
    assert seen[2][0] == 'transcribe-1-pro' and b'name="diarize"\r\n\r\ntrue' in seen[2][1]
    assert b'name="keyterms"' not in seen[2][1]


async def test_fish_audio_reads_answers_but_never_talks_live(monkeypatch, voice_db):
    from cognitrix.api.routes import audio
    from cognitrix.meetings import voice
    from cognitrix.models.voice_settings import FishVoice

    async def load(_user):
        return None

    monkeypatch.setattr(audio, '_load', load)
    monkeypatch.setattr(audio, '_speech_key', lambda row, p: 'fk' if p == 'fish' else '')
    settings = SimpleNamespace(speech_provider='fish', speech_voice='f' * 32, realtime_provider='fish',
                               realtime_voice='', realtime_model='')
    await FishVoice(user_id='u1', voice_id='f' * 32, state='trained').save()
    reader, talker = await voice.voices_for('u1', settings)
    assert (reader.provider, reader.voice) == ('fish', 'f' * 32) and not talker
    # Someone else's private voice is never used, even if their settings name it.
    reader, _talker = await voice.voices_for('u2', settings)
    assert (reader.provider, reader.voice) == ('fish', '')


def test_speech_made_piece_by_piece_keeps_the_pieces_that_played():
    from cognitrix.meetings.voice import heard_pieces

    pieces = [(0, ' One two.'), (1000, ' Three four five six.')]
    assert heard_pieces(pieces, 3000, 1000, True) == 'One two.'
    assert heard_pieces(pieces, 3000, 2000, True) == 'One two. Three four…'
    assert heard_pieces(pieces, 3000, 3000, True) == 'One two. Three four five six.'
    # The second piece was still being made: its length is guessed from the first one's pace.
    assert heard_pieces(pieces, 1200, 1150, False).startswith('One two.')
    assert heard_pieces(pieces, 1200, 500, False) == 'One…'


async def test_a_fish_audio_voice_is_made_from_a_recording_kept_private(monkeypatch):
    import httpx

    from cognitrix.providers import speech

    seen = {}

    def handler(request):
        seen['method'], seen['url'] = request.method, str(request.url)
        seen['body'] = request.content
        if request.method == 'DELETE':
            return httpx.Response(200)
        return httpx.Response(201, json={'_id': 'e' * 32, 'title': 'Ama', 'state': 'trained'})

    _fish_http(monkeypatch, speech, handler)
    speech._fish_voices[('key-123456789012', True)] = (time.monotonic(), [])
    wav = speech.pcm_to_wav(b'\0\0' * 16000 * 12, 16000)
    made = await speech.fish_clone(wav, mime='audio/wav', title='  Ama ', api_key='key-123456789012')
    assert made == {'id': 'e' * 32, 'title': 'Ama', 'state': 'trained', 'author': ''}
    assert seen['url'].endswith('/model')
    for field in (b'name="visibility"\r\n\r\nprivate', b'name="train_mode"\r\n\r\nfast', b'name="type"\r\n\r\ntts',
                  b'name="voices"; filename="voice.wav"'):
        assert field in seen['body']
    assert ('key-123456789012', True) not in speech._fish_voices  # the list is fetched again
    with pytest.raises(speech.SpeechError, match='too short'):
        await speech.fish_clone(wav[:2000], mime='audio/wav', title='x', api_key='k')
    # The length comes from the recording itself, not from what the app says.
    with pytest.raises(speech.SpeechError, match='too short'):
        await speech.fish_clone(speech.pcm_to_wav(b'\0\0' * 16000 * 5, 16000), mime='audio/wav', title='x',
                                api_key='k', seconds=60)
    with pytest.raises(speech.SpeechError, match='too long'):
        await speech.fish_clone(speech.pcm_to_wav(b'\x80' * 4000 * 301, 4000, bits=8),
                                mime='audio/wav', title='x', api_key='k')
    with pytest.raises(speech.SpeechError, match='WAV, MP3'):
        await speech.fish_clone(wav, mime='video/mp4', title='x', api_key='k')
    await speech.fish_forget('e' * 32, api_key='k')
    assert seen['method'] == 'DELETE' and seen['url'].endswith('/model/' + 'e' * 32)


async def test_cloning_a_voice_needs_consent_and_deleting_needs_it_to_be_yours(monkeypatch, voice_db):
    from fastapi import HTTPException

    from cognitrix.api.routes import audio
    from cognitrix.meetings.extras import MeetingSettings
    from cognitrix.models.voice_settings import FishVoice

    async def load(_user):
        return None  # no key of their own: everyone here shares the server's Fish key

    async def voices(_key, *, account=True):
        assert not account  # a shared key never lists the account's private voices as anyone's
        return [{'id': 'b' * 32, 'title': 'Public', 'own': False, 'state': 'trained'},
                {'id': 'd' * 32, 'title': 'Kofi', 'own': False, 'state': 'trained'}]

    made = []

    async def clone(body, **kwargs):
        made.append(kwargs)
        return {'id': 'c' * 32, 'title': kwargs['title'], 'state': 'training'}

    gone = []

    async def forget(voice_id, **kwargs):
        gone.append(voice_id)

    at_fish = {'state': 'training'}

    async def model(voice_id, *, api_key, fresh=False):
        return {'id': voice_id, 'title': 'Ama', 'state': at_fish['state'], 'visibility': 'private'}

    who = {'key': 'u1'}
    monkeypatch.setattr(audio, '_load', load)
    monkeypatch.setattr(audio, 'server_key', lambda p: 'fk' if p == 'fish' else '')
    monkeypatch.setattr(audio, '_speech_key', lambda row, p: 'fk' if p == 'fish' else '')
    monkeypatch.setattr(audio, 'fish_voices', voices)
    monkeypatch.setattr(audio, 'fish_clone', clone)
    monkeypatch.setattr(audio, 'fish_forget', forget)
    monkeypatch.setattr(audio, 'fish_model', model)
    monkeypatch.setattr(audio, '_user_key', lambda ctx: who['key'])

    class Body:
        headers = {'content-type': 'audio/wav', 'content-length': '10'}

        async def stream(self):
            yield b'RIFF....'

    with pytest.raises(HTTPException) as no_consent:
        await audio.clone_voice(Body(), title='Ama', consent=False, ctx=None)
    assert no_consent.value.status_code == 400 and not made
    out = await audio.clone_voice(Body(), title='Ama', consent=True, seconds=42.0, ctx=None)
    assert out['id'] == 'c' * 32 and made[0]['mime'] == 'audio/wav' and made[0]['api_key'] == 'fk'
    assert made[0]['seconds'] == 42.0
    # Someone else on the same key made 'd': it is theirs alone.
    await FishVoice(user_id='u2', voice_id='d' * 32, shared=True, state='trained').save()

    options = await audio.speech_options(ctx=None)
    fish = next(p for p in options['providers'] if p['id'] == 'fish')
    assert fish['own_voices'] == ['c' * 32] and fish['voice_states'] == {'c' * 32: 'training'}
    assert fish['voices'] == ['b' * 32]  # still training: not offered yet; 'd' is not theirs
    at_fish['state'] = 'trained'
    assert await audio.voice_status('c' * 32, ctx=None) == {'id': 'c' * 32, 'title': 'Ama', 'state': 'trained'}
    assert (await FishVoice.find({'voice_id': 'c' * 32}))[0].state == 'trained'
    # Settings opened again later, after training finished without anyone watching: the list catches up.
    await FishVoice.update_many({'voice_id': 'c' * 32}, {'state': 'training'})
    fish = next(p for p in (await audio.speech_options(ctx=None))['providers'] if p['id'] == 'fish')
    assert fish['voice_states'] == {'c' * 32: 'trained'} and 'c' * 32 in fish['voices']

    assert not await audio.fish_voice_allowed('u1', None, 'd' * 32)
    assert await audio.fish_voice_allowed('u2', None, 'd' * 32)
    assert not await audio.fish_voice_allowed('u1', None, 'e' * 32)  # private on the shared account
    for theirs in ('b' * 32, 'd' * 32):
        with pytest.raises(HTTPException) as not_yours:
            await audio.delete_voice(theirs, ctx=None)
        assert not_yours.value.status_code == 404
        with pytest.raises(HTTPException):
            await audio.voice_status(theirs, ctx=None)

    await MeetingSettings(user_id='u1', speech_provider='fish', speech_voice='c' * 32).save()
    assert await audio.delete_voice('c' * 32, ctx=None) == {'status': 'deleted'} and gone == ['c' * 32]
    assert not await FishVoice.find({'voice_id': 'c' * 32})
    assert (await MeetingSettings.find({'user_id': 'u1'}))[0].speech_voice == ''


class _Desk:
    """A call's computer: the microphone presses and the audio routes."""

    def __init__(self, played_s=0.0):
        self.mic, self.calls, self.played_s, self.screen = [], [], played_s, object()
        self.streaming = asyncio.Event()

    async def do(self, fn, _screen, *args):
        self.mic.append(args[0] if args else None)
        return 'on' if (args and args[0]) else 'off'

    async def audio(self, method, route, body=None):
        self.calls.append((route, dict(body or {})))
        if route == 'stream':
            self.streaming.set()
            return {'ok': True, 'playing': False, 'played_s': self.played_s, 'known': True}
        return {'ok': True}


def _mouth(desk):
    from cognitrix.meetings.voice import Mouth, Voice

    settings = SimpleNamespace(mic='speaking', stop_on_talk=True)
    return Mouth(desk, settings, Voice('fish', 'fk', ''), Voice('', '', ''))


async def test_a_voice_failing_part_way_keeps_only_the_words_that_played():
    from cognitrix.meetings.voice import RealtimeError

    async def source():
        yield 'text', ' One two.'
        yield 'audio', b'\0' * 48000  # a second at 24 kHz
        yield 'text', ' Three four.'
        yield 'audio', b'\0' * 48000
        raise RealtimeError('Fish Audio stopped')

    desk = _Desk(played_s=1.0)
    out = await _mouth(desk).answer_live(instructions='', text='', source=source())
    assert out.error == 'Fish Audio stopped' and out.how == 'voice'
    assert out.text == 'One two.'  # 'Three four.' was never heard
    assert desk.mic[0] is True and desk.mic[-1] is False


async def test_stopping_part_way_hushes_the_call_and_turns_the_microphone_off():
    import asyncio

    async def source():
        yield 'text', ' Hello.'
        yield 'audio', b'\0' * 4800
        await asyncio.sleep(0.05)  # the microphone is on by now
        yield 'audio', b'\0' * 4800
        await asyncio.Event().wait()  # the answer never finishes
        yield 'audio', b''

    desk = _Desk()
    task = asyncio.create_task(_mouth(desk).answer_live(instructions='', text='', source=source()))
    await asyncio.wait_for(desk.streaming.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    play_id = desk.calls[0][1]['id']
    assert ('hush', {'id': play_id}) in desk.calls  # only this answer: never another worker's
    assert desk.mic[-1] is False


async def test_a_speaker_pass_that_tells_nobody_apart_says_so(monkeypatch):
    import httpx

    from cognitrix.providers import transcription

    def handler(request):
        return httpx.Response(200, json={'text': 'Hello there. Hi.', 'speaker_turns': []})

    _fish_http(monkeypatch, transcription, handler)
    wav = transcription._wav_bytes(b'\0\0' * 16000, transcription.WavInfo(16000, 1, 16, 44, 32000))
    with pytest.raises(transcription.TranscriptionError, match='tell the speakers apart'):
        await transcription.transcribe_speakers(wav, mime='audio/wav', provider='fish', model='', api_key='fk')


class _Fish:
    """Fish accounts by key: which voices each can reach, and deletes."""

    def __init__(self, accounts):
        self.accounts = accounts  # key -> {voice_id: {title, state, visibility}}
        self.deleted = []

    def owner(self, key):
        return 'acct-' + key

    async def model(self, voice_id, *, api_key, fresh=False):
        found = self.accounts.get(api_key, {}).get(voice_id)
        return None if found is None else {'id': voice_id, 'author': self.owner(api_key), **found}

    async def forget(self, voice_id, *, api_key):
        from cognitrix.providers.speech import SpeechError

        if voice_id not in self.accounts.get(api_key, {}):
            raise SpeechError("Fish Audio doesn't have that voice on this account.", 404)
        self.deleted.append((api_key, voice_id))
        del self.accounts[api_key][voice_id]

    async def voices(self, api_key, *, account=True):
        items = self.accounts.get(api_key, {}) if account else {}
        return [{'id': v, 'title': m['title'], 'own': True, 'state': m['state']} for v, m in items.items()]


def _fish_routes(monkeypatch, fish, keys, server='server-key'):
    from cognitrix.api.routes import audio

    who = {'key': 'u1'}

    async def load(user):
        return SimpleNamespace(user=user)

    monkeypatch.setattr(audio, '_load', load)
    monkeypatch.setattr(audio, '_keys', lambda row: {'fish': keys[row.user]} if keys.get(row.user) else {})
    monkeypatch.setattr(audio, 'server_key', lambda p: server if p == 'fish' else '')
    monkeypatch.setattr(audio, 'fish_model', fish.model)
    monkeypatch.setattr(audio, 'fish_forget', fish.forget)
    monkeypatch.setattr(audio, 'fish_voices', fish.voices)
    monkeypatch.setattr(audio, '_user_key', lambda ctx: who['key'])
    return audio, who


async def test_a_voice_on_another_fish_account_is_never_reported_deleted(monkeypatch, voice_db):
    from fastapi import HTTPException

    from cognitrix.models.voice_settings import FishVoice

    v = 'a' * 32
    fish = _Fish({'key-one': {v: {'title': 'Mine', 'state': 'trained', 'visibility': 'private'}}, 'key-two': {}})
    keys = {'u1': 'key-two'}  # made with key-one, switched to key-two since
    audio, _who = _fish_routes(monkeypatch, fish, keys)
    await FishVoice(user_id='u1', voice_id=v, account='acct-key-one', state='trained').save()

    listed = await audio.fish_voice_list('u1', await audio._load('u1'))
    assert listed == [{'id': v, 'title': v, 'own': True, 'state': 'elsewhere'}]
    with pytest.raises(HTTPException) as elsewhere:
        await audio.delete_voice(v, ctx=None)
    assert elsewhere.value.status_code == 409 and not fish.deleted
    assert await FishVoice.find({'voice_id': v})  # still theirs
    assert (await audio.voice_status(v, ctx=None))['state'] == 'elsewhere'

    keys['u1'] = 'key-one'  # back on the account it was made on: shown and deletable again
    assert (await audio.fish_voice_list('u1', await audio._load('u1')))[0]['state'] == 'trained'
    assert await audio.delete_voice(v, ctx=None) == {'status': 'deleted'}
    assert fish.deleted == [('key-one', v)] and not await FishVoice.find({'voice_id': v})


async def test_a_voice_elsewhere_can_be_taken_off_the_list(monkeypatch, voice_db):
    from cognitrix.models.voice_settings import FishVoice

    v = 'a' * 32
    fish = _Fish({'key-two': {}})
    audio, _who = _fish_routes(monkeypatch, fish, {'u1': 'key-two'})
    await FishVoice(user_id='u1', voice_id=v, state='trained').save()
    assert await audio.delete_voice(v, local_only=True, ctx=None) == {'status': 'forgotten'}
    assert not fish.deleted and not await FishVoice.find({'voice_id': v})


async def test_other_peoples_voices_stay_hidden_whatever_key_is_saved(monkeypatch, voice_db):
    from cognitrix.models.voice_settings import FishVoice

    theirs, mine = 'b' * 32, 'c' * 32
    fish = _Fish({'server-key': {theirs: {'title': 'Ama', 'state': 'trained', 'visibility': 'private'},
                                 mine: {'title': 'Mine', 'state': 'trained', 'visibility': 'private'}}})
    # u1 saved the server's own key as theirs: it is still treated as shared.
    audio, _who = _fish_routes(monkeypatch, fish, {'u1': 'server-key'})
    await FishVoice(user_id='u2', voice_id=theirs, shared=True, state='trained').save()
    listed = await audio.fish_voice_list('u1', await audio._load('u1'))
    assert theirs not in {v['id'] for v in listed} and mine not in {v['id'] for v in listed}
    assert audio._fish_key(await audio._load('u1')) == ('server-key', True)

    # A personal key that happens to reach someone else's voice still never lists it as theirs.
    fish.accounts['personal'] = fish.accounts.pop('server-key')
    audio, _who = _fish_routes(monkeypatch, fish, {'u1': 'personal'})
    ids = {v['id'] for v in await audio.fish_voice_list('u1', await audio._load('u1'))}
    assert theirs not in ids and mine in ids
    assert not await audio.fish_voice_allowed('u1', await audio._load('u1'), theirs)


async def test_admins_give_or_delete_voices_nobody_here_owns(monkeypatch, voice_db):
    from fastapi import HTTPException

    from cognitrix.agents import access
    from cognitrix.models import User
    from cognitrix.models.voice_settings import FishVoice

    old, kept = 'd' * 32, 'e' * 32
    fish = _Fish({'server-key': {old: {'title': 'Old clone', 'state': 'trained', 'visibility': 'private'},
                                 kept: {'title': 'Ama', 'state': 'trained', 'visibility': 'private'}}})
    audio, _who = _fish_routes(monkeypatch, fish, {})
    admin = {'yes': False}

    async def is_admin(_user):
        return admin['yes']

    person = SimpleNamespace(id='p1', email='kofi@example.com', name='Kofi')

    async def get(user_id):
        return person if user_id == 'p1' else None

    async def everyone():
        return [person]

    monkeypatch.setattr(access, 'is_admin', is_admin)
    monkeypatch.setattr(access, 'owner_key', lambda user: 'u-' + str(getattr(user, 'id', '')))
    monkeypatch.setattr(User, 'get', get)
    monkeypatch.setattr(User, 'all', everyone)
    ctx = SimpleNamespace(user=SimpleNamespace(id='admin'))
    await FishVoice(user_id='u-p2', voice_id=kept, shared=True, state='trained').save()

    with pytest.raises(HTTPException) as no:
        await audio.server_voices(ctx=ctx)
    assert no.value.status_code == 403
    admin['yes'] = True
    listed = {v['id']: v['owner'] for v in (await audio.server_voices(ctx=ctx))['voices']}
    assert listed == {old: '', kept: 'u-p2'}

    await audio.give_server_voice(old, audio.VoiceOwner(user_id='p1'), ctx=ctx)
    row = (await FishVoice.find({'voice_id': old}))[0]
    assert row.user_id == 'u-p1' and row.shared and row.account == 'acct-server-key'
    assert (await audio.fish_voice_list('u-p1', await audio._load('u-p1')))[0]['id'] == old  # theirs again

    await audio.delete_server_voice(kept, ctx=ctx)
    assert fish.deleted == [('server-key', kept)] and not await FishVoice.find({'voice_id': kept})


async def test_a_voice_whose_save_fails_is_deleted_at_fish(monkeypatch, voice_db):
    from fastapi import HTTPException

    from cognitrix.models.voice_settings import FishVoice

    fish = _Fish({'server-key': {}})
    audio, _who = _fish_routes(monkeypatch, fish, {})

    async def clone(body, **kwargs):
        fish.accounts['server-key']['f' * 32] = {'title': 'x', 'state': 'trained', 'visibility': 'private'}
        return {'id': 'f' * 32, 'title': 'x', 'state': 'trained', 'author': 'acct-server-key'}

    async def broken(self):
        raise RuntimeError('database is locked')

    monkeypatch.setattr(audio, 'fish_clone', clone)
    monkeypatch.setattr(FishVoice, 'save', broken)

    class Body:
        headers = {'content-type': 'audio/wav', 'content-length': '10'}

        async def stream(self):
            yield b'RIFF....'

    with pytest.raises(HTTPException) as failed:
        await audio.clone_voice(Body(), title='x', consent=True, ctx=None)
    assert failed.value.status_code == 500 and fish.deleted == [('server-key', 'f' * 32)]


async def test_removing_someone_deletes_their_voices_on_the_server_key(monkeypatch, voice_db):
    from cognitrix import people_removal
    from cognitrix.models.voice_settings import FishVoice
    from cognitrix.providers import speech, transcription

    fish = _Fish({'server-key': {'a' * 32: {'title': 'x', 'state': 'trained', 'visibility': 'private'}}})
    monkeypatch.setattr(speech, 'fish_forget', fish.forget)
    monkeypatch.setattr(transcription, 'server_key', lambda p: 'server-key' if p == 'fish' else '')
    await FishVoice(user_id='gone', voice_id='a' * 32, shared=True).save()
    await FishVoice(user_id='gone', voice_id='b' * 32, shared=False).save()  # on their own account
    assert await people_removal._delete_shared_voices('gone') == 1
    assert fish.deleted == [('server-key', 'a' * 32)]


def test_compressed_wavs_are_measured_by_their_media_not_their_size(monkeypatch):
    import struct

    from cognitrix.providers import speech
    from cognitrix.providers.transcription import parse_wav

    adpcm = b'RIFF' + struct.pack('<I', 0) + b'WAVE' + b'fmt ' + struct.pack('<IHHIIHH', 20, 0x11, 1, 16000, 8000, 256, 4)
    adpcm += b'\0' * 4 + b'data' + struct.pack('<I', 120000) + b'\0' * 120000
    assert parse_wav(adpcm) is None
    probed = []

    def run(cmd, **kwargs):
        probed.append(cmd[0])
        return SimpleNamespace(returncode=0, stdout=b'15.0\n')

    monkeypatch.setattr(speech.shutil, 'which', lambda name: '/usr/bin/ffprobe')
    monkeypatch.setattr(speech.subprocess, 'run', run)
    assert speech.audio_seconds(adpcm, 'wav') == 15.0 and probed == ['/usr/bin/ffprobe']
    assert speech.audio_seconds(speech.pcm_to_wav(b'\0\0' * 16000 * 12, 16000), 'wav') == 12.0


async def test_stopping_right_after_sending_hushes_even_before_the_computer_answers():
    import asyncio

    class SlowDesk(_Desk):
        async def audio(self, method, route, body=None):
            if route == 'stream':
                self.calls.append((route, dict(body or {})))
                self.streaming.set()
                await asyncio.Event().wait()  # the computer took it, its answer never comes
            return await super().audio(method, route, body)

    async def source():
        yield 'audio', b'\0' * 4800
        await asyncio.sleep(0.05)
        yield 'audio', b'\0' * 4800

    desk = SlowDesk()
    task = asyncio.create_task(_mouth(desk).answer_live(instructions='', text='', source=source()))
    await asyncio.wait_for(desk.streaming.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert any(route == 'hush' for route, _ in desk.calls) and desk.mic[-1] is False


async def test_a_failed_hush_still_turns_the_microphone_off_and_a_lost_call_keeps_it():
    import asyncio

    class BadHush(_Desk):
        async def audio(self, method, route, body=None):
            if route == 'hush':
                raise OSError('the computer went away')
            return await super().audio(method, route, body)

    async def source():
        yield 'audio', b'\0' * 4800
        await asyncio.sleep(0.05)
        yield 'audio', b'\0' * 4800
        await asyncio.Event().wait()
        yield 'audio', b''

    for lost in (False, True):
        desk = BadHush()
        mouth = _mouth(desk)
        mouth.still_mine = lambda lost=lost: not lost
        task = asyncio.create_task(mouth.answer_live(instructions='', text='', source=source()))
        await asyncio.wait_for(desk.streaming.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        if lost:  # another worker has the call now: its microphone is left alone
            assert desk.mic == [True]
        else:
            assert desk.mic[-1] is False


def test_a_hush_with_an_id_only_stops_that_stream():
    from cognitrix.computer.sandbox.audio import DesktopAudio

    box = DesktopAudio.__new__(DesktopAudio)
    box._playing, box._playing_id, box._hushed = None, '', False
    stopped = []
    box.player = SimpleNamespace(id='new', stop=lambda: stopped.append('new'))
    assert box.hush('old')['ok'] and not stopped
    box.hush('new')
    assert stopped == ['new']


def test_voice_bool_delegates_to_speech_provider_readiness(monkeypatch):
    from cognitrix.meetings.voice import Voice
    from cognitrix.providers import speech

    assert not Voice()
    assert not Voice('openai', '')
    assert bool(Voice('openai', 'sk-test')) is True

    monkeypatch.setattr(speech, 'local_tts_backend', lambda: '')
    assert bool(Voice('local', '')) is False

    monkeypatch.setattr(speech, 'local_tts_backend', lambda: 'piper')
    assert bool(Voice('local', '')) is True
