"""Fish Audio's live speech-to-text (Transcribe Stream 2) for a call.

A meeting agent hears the call as speech-sized pieces (the sandbox recorder
cuts them at pauses). With the Fish model ``transcribe-stream-2`` picked,
``FishLive`` keeps one realtime session open for the whole call and hands
each piece to it, instead of uploading every piece as a file: no new HTTPS
request and upload per piece, and Fish starts on the words as they arrive.

The session runs in manual turn mode: each piece is sent, then ``finalize``
asks Fish to commit it, and the ``committed`` text is the piece's text. The
recorder already decides where speech starts and ends, so Fish doesn't cut
turns of its own. Pieces go one at a time (the meeting's transcription
worker is sequential), so each commit belongs to the piece just sent.

Protocol (docs.fish.audio, realtime ASR, Dec 2026): ``wss://api.fish.audio/
v1/asr/realtime`` with the key and a ``model`` header; every frame is one
MessagePack map with a ``type``. Sessions last 60 minutes at most, so a
session is replaced before that; a closed or failed one is opened again on
the next piece. Callers fall back to file transcription on ``FishLiveError``.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

logger = logging.getLogger('cognitrix.log')

FISH_LIVE_URL = 'wss://api.fish.audio/v1/asr/realtime'
FISH_LIVE_MODEL = 'transcribe-stream-2'
RATE = 16000  # what the sandbox recorder records
CHUNK_BYTES = RATE * 2  # one second of 16-bit mono per message (Fish takes up to 1 MiB)
MAX_SESSION_S = 55 * 60  # Fish ends a session at 60 minutes
OPEN_TIMEOUT_S = 20.0
COMMIT_TIMEOUT_S = 30.0
MAX_TERMS = 100
MAX_TERM_CHARS = 32
MARKS = re.compile(r'<\|speaker:\d+\|>')


class FishLiveError(Exception):
    """The live session failed; transcribe the piece another way."""


def config_message(language: str | None = None, terms: list[str] | None = None) -> dict:
    """The first message of a session. Fish refuses any field it doesn't
    know, so only documented ones are sent."""
    message: dict[str, Any] = {
        'type': 'config',
        'audio': {'format': 'pcm_s16le', 'sample_rate': RATE, 'channels': 1},
        'turn_detection': {'mode': 'manual'},
        # Speakers are told apart in the second pass; sound tags stay out, as with files.
        'results': {'diarize': False, 'tag_audio_events': False},
    }
    kept = []
    for term in terms or []:
        term = ' '.join(str(term or '').split())
        if term and len(term) <= MAX_TERM_CHARS and term not in kept:
            kept.append(term)
    if kept:
        message['context'] = {'terms': kept[:MAX_TERMS]}
    code = (language or '').strip().lower()
    if re.fullmatch(r'[a-z]{2,3}(-[a-z0-9]{2,8})?', code):
        message['language_hints'] = [code]
    return message


def _pack(message: dict) -> bytes:
    import msgpack

    return msgpack.packb(message)


def _unpack(frame: Any) -> dict:
    import msgpack

    if isinstance(frame, str):  # Fish only sends binary frames
        return {}
    try:
        message = msgpack.unpackb(frame)
    except Exception:
        return {}
    return message if isinstance(message, dict) else {}


async def _connect(api_key: str) -> Any:
    import websockets

    return await websockets.connect(
        FISH_LIVE_URL,
        additional_headers={'Authorization': f'Bearer {api_key}', 'model': FISH_LIVE_MODEL},
        max_size=None,
        open_timeout=OPEN_TIMEOUT_S,
    )


class FishLive:
    """One live Fish session for one call, opened on the first piece."""

    def __init__(self, api_key: str, *, language: str | None = None, terms: list[str] | None = None):
        self.api_key = api_key
        self.language = language
        self.terms = list(terms or [])
        self.ws: Any = None
        self.reader: asyncio.Task | None = None
        self.opened = 0.0
        self.commits: asyncio.Queue = asyncio.Queue()
        self.lock = asyncio.Lock()
        self.failures = 0

    async def _open(self) -> None:
        await self.close()
        try:
            ws = await _connect(self.api_key)
        except Exception as exc:
            status = getattr(getattr(exc, 'response', None), 'status_code', None)
            raise FishLiveError(f'could not open the session ({status or exc})') from exc
        try:
            await ws.send(_pack(config_message(self.language, self.terms)))
            async with asyncio.timeout(OPEN_TIMEOUT_S):
                while True:
                    message = _unpack(await ws.recv())
                    kind = message.get('type')
                    if kind == 'session_started':
                        break
                    if kind == 'error':
                        raise FishLiveError(f"refused: {message.get('error_type')} {message.get('message')}")
        except FishLiveError:
            await ws.close()
            raise
        except BaseException as exc:  # cancelled too: a socket left open keeps billing
            await ws.close()
            if isinstance(exc, Exception):
                raise FishLiveError(f'the session did not start ({exc})') from exc
            raise
        self.ws, self.opened = ws, time.monotonic()
        self.commits = asyncio.Queue()
        self.reader = asyncio.create_task(self._read(ws, self.commits))

    async def _read(self, ws: Any, commits: asyncio.Queue) -> None:
        try:
            async for frame in ws:
                message = _unpack(frame)
                kind = message.get('type')
                if kind == 'committed':
                    commits.put_nowait(message)
                elif kind == 'error' and not message.get('recoverable'):
                    logger.warning('Fish live transcription stopped: %s %s', message.get('error_type'),
                                   message.get('message'))
                    break
                elif kind == 'error':
                    logger.info('Fish live transcription: %s %s', message.get('error_type'), message.get('message'))
        except Exception as exc:
            logger.info('Fish live transcription closed: %s', exc)
        finally:
            commits.put_nowait(None)  # whoever waits for a commit learns the session is gone

    def _alive(self) -> bool:
        return (self.ws is not None and self.reader is not None and not self.reader.done()
                and time.monotonic() - self.opened < MAX_SESSION_S)

    async def transcribe(self, pcm: bytes) -> str:
        """The text of one piece (16 kHz 16-bit mono PCM). Raises FishLiveError."""
        async with self.lock:
            try:
                if not self._alive():
                    await self._open()
                while not self.commits.empty():  # a commit nobody waited for (a timed-out piece)
                    if self.commits.get_nowait() is None:
                        await self._open()
                        break
            except FishLiveError:
                self.failures += 1  # an endpoint that won't open counts toward giving up too
                raise
            try:
                for start in range(0, len(pcm), CHUNK_BYTES):
                    await self.ws.send(_pack({'type': 'audio', 'data': bytes(pcm[start:start + CHUNK_BYTES])}))
                await self.ws.send(_pack({'type': 'finalize'}))
                async with asyncio.timeout(COMMIT_TIMEOUT_S):
                    message = await self.commits.get()
            except TimeoutError as exc:
                await self.close()
                self.failures += 1
                raise FishLiveError('no text came back in time') from exc
            except Exception as exc:
                await self.close()
                self.failures += 1
                raise FishLiveError(f'the session broke ({exc})') from exc
            if message is None:
                await self.close()
                self.failures += 1
                raise FishLiveError('the session ended')
            self.failures = 0
            return ' '.join(MARKS.sub(' ', str(message.get('text') or '')).split())

    async def close(self) -> None:
        ws, reader = self.ws, self.reader
        self.ws = self.reader = None
        if ws is not None:
            try:
                await ws.send(_pack({'type': 'audio_done'}))
            except Exception:
                pass
            try:
                await ws.close()
            except Exception:
                pass
        if reader is not None and not reader.done():
            reader.cancel()
            try:
                await reader
            except (asyncio.CancelledError, Exception):
                pass


__all__ = ['FISH_LIVE_MODEL', 'FishLive', 'FishLiveError', 'config_message']
