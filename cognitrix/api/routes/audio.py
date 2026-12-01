"""Voice input: per-user speech-to-text settings and the transcription call.

``GET /audio/settings`` lists the providers, which of them already have a key
on the server, and the user's choice. ``PUT /audio/settings`` saves the
provider, model and (when the server has no key for it) the user's own key.
``POST /audio/transcriptions`` takes the raw recording as the request body and
returns ``{"text": ...}``.

Keys are never sent back; the settings only say whether one is set.
"""
from __future__ import annotations

import json
import logging
import time
from collections import defaultdict, deque
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from cognitrix.agents import access as agent_access
from cognitrix.common.secret_box import seal, unseal_or_empty
from cognitrix.common.security import AuthContext, get_auth_context, jwt_only
from cognitrix.models.voice_settings import FishVoice, VoiceSettings

from ...providers.speech import (
    CLONE_MAX_BYTES,
    FISH_VOICE_ID,
    MAX_SPEECH_CHARS,
    SPEECH_PROVIDERS,
    SpeechError,
    fish_clone,
    fish_forget,
    fish_model,
    fish_voices,
    key_id,
    speak,
)
from ...providers.transcription import (
    MAX_AUDIO_BYTES,
    MAX_AUDIO_SECONDS,
    VOICE_PROVIDERS,
    TranscriptionError,
    server_key,
    transcribe,
)

logger = logging.getLogger('cognitrix.log')

audio_api = APIRouter(prefix='/audio', dependencies=[Depends(jwt_only)])

MAX_MODEL_LENGTH = 100
MAX_KEY_LENGTH = 400
# Transcriptions per user per minute; generous for a person, stops a runaway loop.
RATE_LIMIT_PER_MINUTE = 20
_recent: dict[str, deque[float]] = defaultdict(deque)


class VoiceSettingsUpdate(BaseModel):
    provider: str | None = None
    """'' means Auto: the first provider with a key."""
    model: str | None = None
    api_key: str | None = None
    """A key for ``provider``. '' removes the saved one."""


def _user_key(ctx: AuthContext) -> str:
    return agent_access.owner_key(ctx.user)


async def _load(user_key: str) -> VoiceSettings | None:
    return await VoiceSettings.find_one({'user_id': user_key})


def _keys(row: VoiceSettings | None) -> dict[str, str]:
    if row is None or not row.api_keys:
        return {}
    try:
        data = json.loads(unseal_or_empty(row.api_keys) or '{}')
    except (TypeError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items() if v} if isinstance(data, dict) else {}


def _effective(row: VoiceSettings | None) -> tuple[str, str, str]:
    """(provider, model, api_key) to use for this user; provider '' if none works."""
    keys = _keys(row)
    chosen = (row.provider if row else '') or ''
    if chosen in VOICE_PROVIDERS:
        provider = chosen
    else:
        provider = next((p for p in VOICE_PROVIDERS if keys.get(p) or server_key(p)), '')
    if not provider:
        return '', '', ''
    model = (row.model if row and chosen == provider else '') or VOICE_PROVIDERS[provider].default_model
    return provider, model, keys.get(provider) or server_key(provider)


def _payload(row: VoiceSettings | None) -> dict[str, Any]:
    keys = _keys(row)
    provider, model, api_key = _effective(row)
    return {
        'provider': (row.provider if row else '') or '',
        'model': (row.model if row else '') or '',
        'effective': {'provider': provider, 'model': model, 'ready': bool(provider and api_key)},
        'max_seconds': MAX_AUDIO_SECONDS,
        'providers': [
            {
                'id': p.id,
                'label': p.label,
                'models': list(p.models),
                'default_model': p.default_model,
                'server_key': bool(server_key(p.id)),
                'user_key': bool(keys.get(p.id)),
                'key_hint': f'…{keys[p.id][-4:]}' if keys.get(p.id) else None,
                'key_url': p.key_url,
            }
            for p in VOICE_PROVIDERS.values()
        ],
    }


@audio_api.get('/settings')
async def get_voice_settings(ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    return _payload(await _load(_user_key(ctx)))


@audio_api.put('/settings')
async def update_voice_settings(
    body: VoiceSettingsUpdate, ctx: AuthContext = Depends(get_auth_context)
) -> dict[str, Any]:
    user_key = _user_key(ctx)
    row = await _load(user_key)
    provider = (row.provider if row else '') or ''
    model = (row.model if row else '') or ''
    keys = _keys(row)

    if body.provider is not None:
        new_provider = body.provider.strip().lower()
        if new_provider and new_provider not in VOICE_PROVIDERS:
            raise HTTPException(status_code=400, detail=f"Unknown voice provider '{body.provider}'.")
        if new_provider != provider:
            model = ''
        provider = new_provider
    if body.model is not None:
        model = body.model.strip()
        if len(model) > MAX_MODEL_LENGTH or any(c.isspace() for c in model):
            raise HTTPException(status_code=400, detail='That model name looks wrong.')
        if model and not provider:
            raise HTTPException(status_code=400, detail='Pick a provider before choosing a model.')
    if body.api_key is not None:
        if not provider:
            raise HTTPException(status_code=400, detail='Pick a provider before adding a key.')
        key = body.api_key.strip()
        if len(key) > MAX_KEY_LENGTH or any(c.isspace() for c in key):
            raise HTTPException(status_code=400, detail='That API key looks wrong.')
        if key:
            keys[provider] = key
        else:
            keys.pop(provider, None)

    data = {'provider': provider, 'model': model, 'api_keys': seal(json.dumps(keys)) if keys else ''}
    if row is None:
        row = VoiceSettings(user_id=user_key, **data)
        await row.save()
    else:
        await VoiceSettings.update_one({'user_id': user_key}, data)
    return _payload(await _load(user_key))


def _check_rate(user_key: str) -> None:
    now = time.monotonic()
    recent = _recent[user_key]
    while recent and now - recent[0] > 60:
        recent.popleft()
    if len(recent) >= RATE_LIMIT_PER_MINUTE:
        raise HTTPException(status_code=429, detail='Too many transcriptions. Wait a minute and try again.')
    recent.append(now)


async def _read_body(request: Request) -> bytes:
    declared = request.headers.get('content-length')
    if declared and declared.isdigit() and int(declared) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail='The recording is too large (25 MB at most).')
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_AUDIO_BYTES:
            raise HTTPException(status_code=413, detail='The recording is too large (25 MB at most).')
        chunks.append(chunk)
    return b''.join(chunks)


@audio_api.post('/transcriptions')
async def create_transcription(
    request: Request,
    language: str | None = None,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    """Transcribe the request body (16 kHz mono WAV from the app's recorder;
    OpenAI, Groq and Deepgram also take webm/ogg/mp3/m4a)."""
    user_key = _user_key(ctx)
    mime = (request.headers.get('content-type') or 'audio/wav').split(';')[0].strip().lower()
    if not mime.startswith('audio/'):
        raise HTTPException(status_code=415, detail='Send the recording as audio (for example audio/wav).')
    provider, model, api_key = _effective(await _load(user_key))
    if not provider:
        raise HTTPException(
            status_code=400,
            detail='Voice input needs a speech-to-text provider. Add a key under Settings, Voice input.',
        )
    audio = await _read_body(request)
    _check_rate(user_key)
    try:
        text = await transcribe(audio, mime=mime, provider=provider, model=model, api_key=api_key, language=language)
    except TranscriptionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return {'text': text, 'provider': provider, 'model': model}


# ------------------------------------------------------------- spoken replies

SPEECH_RATE_LIMIT_PER_MINUTE = 30
_recent_speech: dict[str, deque[float]] = defaultdict(deque)


class SpeechRequest(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_SPEECH_CHARS)
    provider: str = ''
    """'' means the first provider with a key."""
    voice: str = ''


def _speech_key(row: VoiceSettings | None, provider: str) -> str:
    return _keys(row).get(provider) or server_key(provider)


@audio_api.get('/speech/options')
async def speech_options(ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """Which services can read replies aloud for this person. The app can
    always fall back to the voices built into the browser."""
    row = await _load(_user_key(ctx))
    providers = []
    for p in SPEECH_PROVIDERS.values():
        key = _speech_key(row, p.id)
        option: dict[str, Any] = {'id': p.id, 'label': p.label, 'voices': list(p.voices), 'ready': bool(key)}
        if p.id == 'fish':
            # Fish voices are ids: the person's own first, then popular public ones, with their names.
            found = await fish_voice_list(_user_key(ctx), row) if key else []
            option['voices'] = [v['id'] for v in found if v['state'] == 'trained']
            option['voice_labels'] = {v['id']: v['title'] + ('' if v['own'] else ' (public)') for v in found}
            option['custom_voices'] = True
            option['own_voices'] = [v['id'] for v in found if v['own']]
            option['voice_states'] = {v['id']: v['state'] for v in found if v['own']}
        providers.append(option)
    return {'max_chars': MAX_SPEECH_CHARS, 'providers': providers}


@audio_api.post('/speech')
async def create_speech(body: SpeechRequest, ctx: AuthContext = Depends(get_auth_context)) -> Response:
    user_key = _user_key(ctx)
    row = await _load(user_key)
    provider = body.provider.strip().lower()
    if not provider:
        provider = next((p for p in SPEECH_PROVIDERS if _speech_key(row, p)), '')
    if provider not in SPEECH_PROVIDERS:
        raise HTTPException(status_code=400, detail='No speech service is set up. Add an OpenAI, Gemini or Fish Audio key under Settings, Voice.')
    now = time.monotonic()
    recent = _recent_speech[user_key]
    while recent and now - recent[0] > 60:
        recent.popleft()
    if len(recent) >= SPEECH_RATE_LIMIT_PER_MINUTE:
        raise HTTPException(status_code=429, detail='Too many read-aloud requests. Wait a minute and try again.')
    recent.append(now)
    voice = body.voice
    if provider == 'fish' and not await fish_voice_allowed(user_key, row, voice):
        voice = ''  # someone else's private voice: Fish's own default instead
    try:
        audio, mime = await speak(body.text, provider=provider, voice=voice, api_key=_speech_key(row, provider))
    except SpeechError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return Response(content=audio, media_type=mime, headers={'Cache-Control': 'no-store'})


# ------------------------------------------------------------- your own voice
#
# A Fish key is either the person's own (pasted under Voice input: the
# account and all its voices are theirs) or the server's, shared by everyone
# here. On a shared key, private voices belong to whoever made them in
# Cognitrix (FishVoice rows); the account's other private voices belong to
# nobody here.

CLONE_RATE_LIMIT_PER_HOUR = 10
_recent_clones: dict[str, deque[float]] = defaultdict(deque)


def _fish_key(row: VoiceSettings | None) -> tuple[str, bool]:
    """(the Fish key for this person, whether the whole server shares it)."""
    own = _keys(row).get('fish', '')
    return (own, False) if own else (server_key('fish'), True)


UNFINISHED = ('created', 'training', '')


async def _made_here(user_key: str, api_key: str) -> list[FishVoice]:
    return await FishVoice.find({'user_id': user_key, 'key_id': key_id(api_key)}) or []


async def fish_voice_list(user_key: str, row: VoiceSettings | None) -> list[dict]:
    """[{id, title, own, state}]: this person's own voices, then public ones."""
    api_key, shared = _fish_key(row)
    if not api_key:
        return []
    rows = await _made_here(user_key, api_key)
    for row in rows:
        if row.state in UNFINISHED:  # it may have finished training since: ask Fish (kept a few minutes)
            try:
                model = await fish_model(row.voice_id, api_key=api_key)
            except SpeechError:
                continue
            state = (model or {}).get('state') or ('failed' if model is None else '')
            if state and state != row.state:
                await FishVoice.update_many({'voice_id': row.voice_id, 'user_id': user_key}, {'state': state})
                row.state = state
    mine = [{'id': v.voice_id, 'title': v.title or v.voice_id, 'own': True, 'state': v.state or 'trained'}
            for v in rows]
    seen = {v['id'] for v in mine}
    listed = await fish_voices(api_key, account=not shared)
    for voice in listed:
        if voice['own'] and voice['id'] not in seen:
            mine.append(voice)
            seen.add(voice['id'])
    taken = set()
    if shared:  # private voices other people here made never show up as public ones
        taken = {v.voice_id for v in await FishVoice.find({'key_id': key_id(api_key)}) or []} - seen
    return mine + [v for v in listed if not v['own'] and v['id'] not in seen and v['id'] not in taken]


async def fish_voice_allowed(user_key: str, row: VoiceSettings | None, voice: str) -> bool:
    """Whether this person may read with this Fish voice: their own, or a
    public one. Never another person's private voice on a shared key."""
    if not voice:
        return True
    if not FISH_VOICE_ID.match(voice):
        return False
    made = await FishVoice.find({'voice_id': voice}) or []
    if made:
        return any(v.user_id == user_key for v in made)
    api_key, shared = _fish_key(row)
    if not shared:
        return True  # their own Fish account
    try:
        model = await fish_model(voice, api_key=api_key)
    except SpeechError:
        return False
    return bool(model) and model.get('visibility') in ('public', 'unlist')


@audio_api.post('/fish/voices')
async def clone_voice(
    request: Request,
    title: str = '',
    consent: bool = False,
    seconds: float | None = None,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    """Make a private Fish Audio voice from the request body: a recording of
    the person's own voice (or one they have permission to use). ``seconds``:
    how long the app measured it to be, for formats the server can't read."""
    if not consent:
        raise HTTPException(status_code=400, detail='Confirm the voice is yours, or that you have permission to use it.')
    user_key = _user_key(ctx)
    api_key, _shared = _fish_key(await _load(user_key))
    if not api_key:
        raise HTTPException(status_code=400, detail='Add a Fish Audio key under Settings, Voice input first.')
    declared = request.headers.get('content-length')
    if declared and declared.isdigit() and int(declared) > CLONE_MAX_BYTES:
        raise HTTPException(status_code=413, detail='The recording is too large (25 MB at most).')
    now = time.monotonic()
    recent = _recent_clones[user_key]
    while recent and now - recent[0] > 3600:
        recent.popleft()
    if len(recent) >= CLONE_RATE_LIMIT_PER_HOUR:
        raise HTTPException(status_code=429, detail='Too many new voices this hour. Try again later.')
    audio = await _read_body(request)
    mime = (request.headers.get('content-type') or 'audio/wav').split(';')[0].strip().lower()
    recent.append(now)
    try:
        made = await fish_clone(audio, mime=mime, title=title, api_key=api_key, seconds=seconds)
    except SpeechError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    await FishVoice(user_id=user_key, voice_id=made['id'], key_id=key_id(api_key), title=made['title'],
                    state=made['state'] or 'created',
                    created_at=datetime.now(UTC).isoformat()).save()
    return made


async def _own_voice(user_key: str, voice_id: str) -> tuple[FishVoice | None, str]:
    """(the row for a voice this person made, the key to reach it with).
    404 unless the voice is theirs: made by them here, or on their own key."""
    api_key, shared = _fish_key(await _load(user_key))
    if not api_key:
        raise HTTPException(status_code=400, detail='Add a Fish Audio key under Settings, Voice input first.')
    rows = await FishVoice.find({'voice_id': voice_id}) or []
    mine = next((r for r in rows if r.user_id == user_key), None)
    if mine is None and (rows or shared or not FISH_VOICE_ID.match(voice_id)):
        raise HTTPException(status_code=404, detail='That is not one of your Fish Audio voices.')
    return mine, api_key


@audio_api.get('/fish/voices/{voice_id}')
async def voice_status(voice_id: str, ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """Whether one of the person's own voices is ready to read with."""
    user_key = _user_key(ctx)
    row, api_key = await _own_voice(user_key, voice_id)
    try:
        model = await fish_model(voice_id, api_key=api_key, fresh=True)
    except SpeechError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    if model is None:
        raise HTTPException(status_code=404, detail='Fish Audio no longer has that voice.')
    if row is not None and model['state'] and model['state'] != row.state:
        await FishVoice.update_many({'voice_id': voice_id, 'user_id': user_key}, {'state': model['state']})
    return {'id': voice_id, 'title': model['title'], 'state': model['state']}


@audio_api.delete('/fish/voices/{voice_id}')
async def delete_voice(voice_id: str, ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """Delete one of the person's own Fish Audio voices, and stop meetings
    asking for it."""
    from cognitrix.meetings.extras import MeetingSettings

    user_key = _user_key(ctx)
    _row, api_key = await _own_voice(user_key, voice_id)
    try:
        await fish_forget(voice_id, api_key=api_key)
    except SpeechError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    await FishVoice.delete_many({'voice_id': voice_id, 'user_id': user_key})
    await MeetingSettings.update_many({'user_id': user_key, 'speech_voice': voice_id}, {'speech_voice': ''})
    return {'status': 'deleted'}
