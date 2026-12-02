"""Fish Audio live speech-to-text (providers/fish_live.py) against a fake session."""
import asyncio

import msgpack
import pytest

from cognitrix.providers import fish_live, transcription


class FakeSession:
    """Speaks Fish's realtime protocol: config -> session_started; audio then
    finalize -> committed with what ``texts`` says next."""

    def __init__(self, texts=(), refuse=None, silent=False):
        self.sent = []
        self.out: asyncio.Queue = asyncio.Queue()
        self.texts = list(texts)
        self.refuse = refuse
        self.silent = silent
        self.closed = False
        self.turn = 0

    async def send(self, frame):
        message = msgpack.unpackb(frame)
        self.sent.append(message)
        if message['type'] == 'config':
            if self.refuse:
                self.out.put_nowait({'type': 'error', 'error_type': self.refuse, 'message': 'no', 'recoverable': False})
            else:
                self.out.put_nowait({'type': 'session_started', 'session_id': 's', 'request_id': 'r'})
        elif message['type'] == 'finalize' and not self.silent:
            text = self.texts.pop(0) if self.texts else ''
            self.out.put_nowait({'type': 'committed', 'turn_index': self.turn, 'text': text, 'reason': 'finalize'})
            self.turn += 1

    async def recv(self):
        return msgpack.packb(await self.out.get())

    def __aiter__(self):
        return self

    async def __anext__(self):
        message = await self.out.get()
        if message is None:
            raise StopAsyncIteration
        return msgpack.packb(message)

    async def close(self):
        self.closed = True
        self.out.put_nowait(None)


def _serve(monkeypatch, *sessions):
    opened = []
    queue = list(sessions)

    async def connect(api_key):
        opened.append(api_key)
        return queue.pop(0)

    monkeypatch.setattr(fish_live, '_connect', connect)
    return opened


async def test_pieces_go_through_one_live_session(monkeypatch):
    session = FakeSession(texts=['<|speaker:0|>Hello there.', 'Budget is due Friday.'])
    opened = _serve(monkeypatch, session)
    live = fish_live.FishLive('fk', language='en', terms=['Ada', 'Acme', 'x' * 40, 'Ada'])
    pcm = b'\1\0' * 40000  # 2.5 s: three audio messages
    assert await live.transcribe(pcm) == 'Hello there.'
    assert await live.transcribe(b'\0\0' * 100) == 'Budget is due Friday.'
    assert opened == ['fk']  # one session for the whole call
    config = session.sent[0]
    assert config['audio'] == {'format': 'pcm_s16le', 'sample_rate': 16000, 'channels': 1}
    assert config['turn_detection'] == {'mode': 'manual'} and config['language_hints'] == ['en']
    assert config['context'] == {'terms': ['Ada', 'Acme']}  # too-long terms and repeats left out
    kinds = [m['type'] for m in session.sent]
    assert kinds == ['config', 'audio', 'audio', 'audio', 'finalize', 'audio', 'finalize']
    assert b''.join(m['data'] for m in session.sent[1:4]) == pcm
    await live.close()
    assert session.sent[-1] == {'type': 'audio_done'} and session.closed


async def test_a_refused_or_silent_session_raises_so_the_piece_goes_as_a_file(monkeypatch):
    refused = FakeSession(refuse='invalid_config')
    _serve(monkeypatch, refused)
    live = fish_live.FishLive('fk')
    with pytest.raises(fish_live.FishLiveError, match='invalid_config'):
        await live.transcribe(b'\0\0')
    assert live.failures == 1 and refused.closed  # a session that won't open counts as a failure

    async def unreachable(api_key):
        raise OSError('no route')

    monkeypatch.setattr(fish_live, '_connect', unreachable)
    with pytest.raises(fish_live.FishLiveError):
        await live.transcribe(b'\0\0')
    assert live.failures == 2

    monkeypatch.setattr(fish_live, 'COMMIT_TIMEOUT_S', 0.05)
    silent, fresh = FakeSession(silent=True), FakeSession(texts=['Back again.'])
    opened = _serve(monkeypatch, silent, fresh)
    live = fish_live.FishLive('fk')
    with pytest.raises(fish_live.FishLiveError, match='in time'):
        await live.transcribe(b'\0\0')
    assert silent.closed and live.failures == 1
    assert await live.transcribe(b'\0\0') == 'Back again.'  # a new session for the next piece
    assert len(opened) == 2 and live.failures == 0
    await live.close()


async def test_an_old_session_is_replaced_before_fish_ends_it(monkeypatch):
    first, second = FakeSession(texts=['One.']), FakeSession(texts=['Two.'])
    opened = _serve(monkeypatch, first, second)
    live = fish_live.FishLive('fk')
    assert await live.transcribe(b'\0\0') == 'One.'
    live.opened -= fish_live.MAX_SESSION_S
    assert await live.transcribe(b'\0\0') == 'Two.'
    assert len(opened) == 2 and first.closed
    await live.close()


def test_the_live_model_is_a_fish_choice_and_files_use_transcribe_2_pro():
    assert 'transcribe-stream-2' in transcription.VOICE_PROVIDERS['fish'].models
    assert transcription.VOICE_PROVIDERS['fish'].default_model == 'transcribe-2-pro'
    assert transcription.FISH_RETIRED['transcribe-stream-2'] == 'transcribe-2-pro'


async def test_stopping_while_a_session_opens_closes_its_socket(monkeypatch):
    class Slow(FakeSession):
        async def send(self, frame):
            self.sent.append(msgpack.unpackb(frame))  # never answers the config

    slow = Slow()
    _serve(monkeypatch, slow)
    task = asyncio.create_task(fish_live.FishLive('fk').transcribe(b'\0\0'))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert slow.closed
