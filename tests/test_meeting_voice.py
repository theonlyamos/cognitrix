"""Speaking out loud in calls: the pieces that don't need a whole call
(cognitrix/meetings/voice.py and the sandbox's player in computer/sandbox/audio.py)."""
from __future__ import annotations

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
