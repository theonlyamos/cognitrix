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
    local_tts_backend,
    local_tts_status,
    speak,
    speech_provider_ready,
)
from ...providers.speech import (
    voices_for as speech_voices_for,
)
from ...providers.transcription import (
    LOCAL_WHISPER_DEFAULT_MODEL,
    LOCAL_WHISPER_MODELS,
    MAX_AUDIO_BYTES,
    MAX_AUDIO_SECONDS,
    VOICE_PROVIDERS,
    TranscriptionError,
    download_local_whisper_model,
    local_whisper_status,
    provider_ready,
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
        provider = next(
            (p for p in VOICE_PROVIDERS if provider_ready(p, keys.get(p) or server_key(p))),
            '',
        )
    if not provider:
        return '', '', ''
    spec = VOICE_PROVIDERS[provider]
    model = (row.model if row and chosen == provider else '') or spec.default_model
    api_key = (keys.get(provider) or server_key(provider)) if spec.needs_key else ''
    return provider, model, api_key


def _payload(row: VoiceSettings | None, *, can_download_local: bool = True) -> dict[str, Any]:
    keys = _keys(row)
    provider, model, api_key = _effective(row)
    local_model = (row.model if row and row.provider == 'local' else '') or LOCAL_WHISPER_DEFAULT_MODEL
    return {
        'provider': (row.provider if row else '') or '',
        'model': (row.model if row else '') or '',
        'effective': {'provider': provider, 'model': model, 'ready': provider_ready(provider, api_key)},
        'max_seconds': MAX_AUDIO_SECONDS,
        'providers': [
            {
                'id': p.id,
                'label': p.label,
                'models': list(p.models),
                'default_model': p.default_model,
                'needs_key': p.needs_key,
                'server_key': bool(server_key(p.id)) if p.needs_key else False,
                'user_key': bool(keys.get(p.id)) if p.needs_key else False,
                'key_hint': f'…{keys[p.id][-4:]}' if p.needs_key and keys.get(p.id) else None,
                'key_url': p.key_url,
                **(
                    {'local': {**local_whisper_status(local_model), 'can_download': can_download_local}}
                    if p.id == 'local'
                    else {}
                ),
            }
            for p in VOICE_PROVIDERS.values()
        ],
    }


@audio_api.get('/settings')
async def get_voice_settings(ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    can_download = await agent_access.is_admin(ctx.user)
    return _payload(await _load(_user_key(ctx)), can_download_local=can_download)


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
        if provider == 'local' and model and model.lower() not in LOCAL_WHISPER_MODELS:
            raise HTTPException(
                status_code=400,
                detail=f"Local Whisper supports {', '.join(LOCAL_WHISPER_MODELS)} models.",
            )
        if provider == 'local' and model:
            model = model.lower()
    if body.api_key is not None:
        if not provider:
            raise HTTPException(status_code=400, detail='Pick a provider before adding a key.')
        if not VOICE_PROVIDERS[provider].needs_key:
            if body.api_key.strip():
                raise HTTPException(status_code=400, detail=f'{VOICE_PROVIDERS[provider].label} does not use an API key.')
        else:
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
    can_download = await agent_access.is_admin(ctx.user)
    return _payload(await _load(user_key), can_download_local=can_download)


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


class LocalWhisperDownloadRequest(BaseModel):
    model: str = ''
    """Local Whisper model size (tiny, base, small). Empty uses the saved or default size."""


@audio_api.post('/local/download')
async def download_local_model(
    body: LocalWhisperDownloadRequest | None = None,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    """Download a local Whisper model (tiny/base/small) off the event loop (admin/single-user only)."""
    if not await agent_access.is_admin(ctx.user):
        raise HTTPException(
            status_code=403,
            detail='Only an admin can download local Whisper models.',
        )
    row = await _load(_user_key(ctx))
    requested = (body.model if body else '').strip().lower()
    if not requested:
        requested = (row.model if row and row.provider == 'local' else '') or LOCAL_WHISPER_DEFAULT_MODEL
    if requested not in LOCAL_WHISPER_MODELS:
        raise HTTPException(
            status_code=400,
            detail=f"Local Whisper supports {', '.join(LOCAL_WHISPER_MODELS)} models.",
        )
    try:
        result = await download_local_whisper_model(requested)
    except TranscriptionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return {**result, 'settings': _payload(row, can_download_local=True)}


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
    allow_local_download = await agent_access.is_admin(ctx.user) if provider == 'local' else True
    try:
        text = await transcribe(
            audio,
            mime=mime,
            provider=provider,
            model=model,
            api_key=api_key,
            language=language,
            allow_local_download=allow_local_download,
        )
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
    spec = SPEECH_PROVIDERS.get(provider)
    if spec is not None and not spec.needs_key:
        return 'local' if local_tts_backend() else ''
    return _keys(row).get(provider) or server_key(provider)


@audio_api.get('/speech/options')
async def speech_options(ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """Which services can read replies aloud for this person. The app can
    always fall back to the voices built into the browser."""
    row = await _load(_user_key(ctx))
    providers = []
    for p in SPEECH_PROVIDERS.values():
        key = _speech_key(row, p.id)
        ready = speech_provider_ready(p.id, key)
        option: dict[str, Any] = {
            'id': p.id,
            'label': p.label,
            'voices': list(speech_voices_for(p.id)),
            'ready': ready,
            'needs_key': p.needs_key,
        }
        if p.id == 'local':
            option['local'] = local_tts_status()
        elif p.id == 'fish':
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
        provider = next((p for p in SPEECH_PROVIDERS if speech_provider_ready(p, _speech_key(row, p))), '')
    if provider not in SPEECH_PROVIDERS:
        raise HTTPException(
            status_code=400,
            detail=(
                'No speech service is set up. Add an OpenAI, Gemini or Fish Audio key under Settings, Voice, '
                'or install a local offline TTS engine (kokoro-onnx, piper, or espeak-ng).'
            ),
        )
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
    spec = SPEECH_PROVIDERS[provider]
    api_key = _speech_key(row, provider) if spec.needs_key else ''
    try:
        audio, mime = await speak(body.text, provider=provider, voice=voice, api_key=api_key)
    except SpeechError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return Response(content=audio, media_type=mime, headers={'Cache-Control': 'no-store'})


# ------------------------------------------------------------- your own voice
#
# A Fish key is either the person's own (pasted under Voice input: the
# account and its untracked voices are theirs) or the server's, shared by
# everyone here. Voices made in Cognitrix are recorded with their maker
# (FishVoice rows): only the maker sees, uses and deletes them, whatever key
# is in use, and nobody else ever sees them listed. Whether a recorded voice
# is reachable is asked of Fish with the key in use now, never assumed from
# the key: after a switch to another Fish account it shows as elsewhere and
# is never reported deleted. Voices on the server's account with no maker
# here (made before this was recorded, a removed person's, a failed save)
# are for an admin to give to their owner or delete.

CLONE_RATE_LIMIT_PER_HOUR = 10
_recent_clones: dict[str, deque[float]] = defaultdict(deque)
UNFINISHED = ('created', 'training', '')
ELSEWHERE = 'elsewhere'
"""A voice this person made that the Fish key in use now can't reach."""


def _fish_key(row: VoiceSettings | None) -> tuple[str, bool]:
    """(the Fish key for this person, whether the whole server shares it).
    A personal key that is the server's own key counts as shared."""
    own = _keys(row).get('fish', '')
    server = server_key('fish')
    if own and own != server:
        return own, False
    return server, True


async def _reach(voice: FishVoice, api_key: str, *, fresh: bool = False) -> dict | None | bool:
    """The voice at Fish as the key in use sees it: its model, None when that
    account can't reach it (elsewhere or deleted), True when Fish couldn't say."""
    try:
        model = await fish_model(voice.voice_id, api_key=api_key, fresh=fresh)
    except SpeechError:
        return True
    if model is not None and voice.account and model.get('author') and model['author'] != voice.account:
        return None  # a voice with the same id on another account: never this one
    return model


async def _taken_by_others(user_key: str) -> set[str]:
    return {v.voice_id for v in await FishVoice.all() or [] if v.user_id != user_key}


async def fish_voice_list(user_key: str, row: VoiceSettings | None) -> list[dict]:
    """[{id, title, own, state}]: this person's own voices, then public ones.
    Other people's voices never show, whichever key is in use."""
    api_key, shared = _fish_key(row)
    if not api_key:
        return []
    mine: list[dict] = []
    for voice in await FishVoice.find({'user_id': user_key}) or []:
        model = await _reach(voice, api_key)
        state = voice.state or 'trained'
        if model is None:
            state = ELSEWHERE
        elif isinstance(model, dict) and model.get('state') and voice.state in UNFINISHED + ('failed', ELSEWHERE):
            state = model['state']  # finished training since (or back on this account)
            if state != voice.state:
                await FishVoice.update_many({'voice_id': voice.voice_id, 'user_id': user_key}, {'state': state})
        mine.append({'id': voice.voice_id, 'title': voice.title or voice.voice_id, 'own': True, 'state': state})
    seen = {v['id'] for v in mine}
    taken = await _taken_by_others(user_key)
    listed = await fish_voices(api_key, account=not shared)
    for voice in listed:
        if voice['own'] and voice['id'] not in seen and voice['id'] not in taken:
            mine.append(voice)  # on their own Fish account, made outside Cognitrix
            seen.add(voice['id'])
    return mine + [v for v in listed if not v['own'] and v['id'] not in seen and v['id'] not in taken]


async def fish_voice_allowed(user_key: str, row: VoiceSettings | None, voice: str) -> bool:
    """Whether this person may read with this Fish voice: their own, or a
    public one. Never another person's private voice."""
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
    api_key, shared = _fish_key(await _load(user_key))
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
    try:
        await FishVoice(user_id=user_key, voice_id=made['id'], account=made.get('author') or '', shared=shared,
                        title=made['title'], state=made['state'] or 'created',
                        created_at=datetime.now(UTC).isoformat()).save()
    except Exception as exc:
        # Never leave a voice at Fish that nobody here can manage.
        logger.exception('Could not record a new Fish voice; deleting it at Fish')
        try:
            await fish_forget(made['id'], api_key=api_key)
        except SpeechError:
            logger.warning('Fish voice %s is left without an owner here; an admin can remove it', made['id'])
        raise HTTPException(status_code=500, detail="The voice couldn't be saved. Try again.") from exc
    return {k: made[k] for k in ('id', 'title', 'state')}


async def _own_voice(user_key: str, voice_id: str) -> tuple[FishVoice | None, str]:
    """(the row for a voice this person made, the key in use). 404 unless the
    voice is theirs: made by them here, or untracked on their own Fish key."""
    api_key, shared = _fish_key(await _load(user_key))
    rows = await FishVoice.find({'voice_id': voice_id}) or []
    mine = next((r for r in rows if r.user_id == user_key), None)
    if mine is None and (rows or shared or not FISH_VOICE_ID.match(voice_id)):
        raise HTTPException(status_code=404, detail='That is not one of your Fish Audio voices.')
    if not api_key and mine is None:
        raise HTTPException(status_code=400, detail='Add a Fish Audio key under Settings, Voice input first.')
    return mine, api_key


@audio_api.get('/fish/voices/{voice_id}')
async def voice_status(voice_id: str, ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """Whether one of the person's own voices is ready to read with
    ('elsewhere': not on the Fish account in use now)."""
    user_key = _user_key(ctx)
    row, api_key = await _own_voice(user_key, voice_id)
    if row is None:
        try:
            model = await fish_model(voice_id, api_key=api_key, fresh=True)
        except SpeechError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        if model is None:
            raise HTTPException(status_code=404, detail='Fish Audio no longer has that voice.')
        return {'id': voice_id, 'title': model['title'], 'state': model['state']}
    model = await _reach(row, api_key, fresh=True) if api_key else None
    if model is True:
        raise HTTPException(status_code=502, detail="Couldn't reach Fish Audio. Try again.")
    if model is None:
        return {'id': voice_id, 'title': row.title, 'state': ELSEWHERE}
    if model['state'] and model['state'] != row.state:
        await FishVoice.update_many({'voice_id': voice_id, 'user_id': user_key}, {'state': model['state']})
    return {'id': voice_id, 'title': model['title'], 'state': model['state']}


async def _forget_locally(voice_id: str, owners: list[str]) -> None:
    from cognitrix.meetings.extras import MeetingSettings

    await FishVoice.delete_many({'voice_id': voice_id})
    for owner in set(owners):
        await MeetingSettings.update_many({'user_id': owner, 'speech_voice': voice_id}, {'speech_voice': ''})


@audio_api.delete('/fish/voices/{voice_id}')
async def delete_voice(voice_id: str, local_only: bool = False,
                       ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """Delete one of the person's own Fish Audio voices, and stop meetings
    asking for it. Only once the Fish account in use has it: a voice on
    another account is never reported deleted. ``local_only``: just take a
    voice made here off the list (it stays at Fish)."""
    user_key = _user_key(ctx)
    row, api_key = await _own_voice(user_key, voice_id)
    if local_only:
        if row is None:
            raise HTTPException(status_code=400, detail='Only voices made in Cognitrix can be taken off the list.')
        await _forget_locally(voice_id, [user_key])
        return {'status': 'forgotten'}
    if row is not None:
        model = await _reach(row, api_key, fresh=True) if api_key else None
        if model is True:
            raise HTTPException(status_code=502, detail="Couldn't reach Fish Audio. Try again.")
        if model is None:
            raise HTTPException(status_code=409, detail=(
                "This voice isn't on the Fish account you use now. Switch back to the key you made it with "
                'to delete it, or take it off the list.'))
    try:
        await fish_forget(voice_id, api_key=api_key)
    except SpeechError as exc:
        if exc.status_code != 404 or row is None:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        # It was there a moment ago (checked above): deleted meanwhile.
    await _forget_locally(voice_id, [user_key])
    return {'status': 'deleted'}


# ------------------------------------------------- voices on the server's key

class VoiceOwner(BaseModel):
    user_id: str


async def _admin(ctx: AuthContext) -> None:
    if not await agent_access.is_admin(ctx.user):
        raise HTTPException(status_code=403, detail='Only an admin can manage the server\'s Fish voices.')


def _server_fish_key() -> str:
    api_key = server_key('fish')
    if not api_key:
        raise HTTPException(status_code=400, detail='This server has no Fish Audio key.')
    return api_key


@audio_api.get('/fish/server-voices')
async def server_voices(ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """Admins: the private voices on the server's Fish account, with who owns
    each here ('' when nobody: made before owners were recorded, a removed
    person's, or one whose save failed)."""
    from cognitrix.models import User

    await _admin(ctx)
    api_key = _server_fish_key()
    names = {agent_access.owner_key(u): str(u.email or u.name or '') for u in await User.all() or []}
    owners = {v.voice_id: v.user_id for v in await FishVoice.all() or []}
    voices = [v for v in await fish_voices(api_key, account=True) if v['own']]
    return {'voices': [{**v, 'owner': owners.get(v['id'], ''), 'owner_name': names.get(owners.get(v['id'], ''), '')}
                       for v in voices]}


@audio_api.put('/fish/server-voices/{voice_id}/owner')
async def give_server_voice(voice_id: str, body: VoiceOwner, ctx: AuthContext = Depends(get_auth_context)) -> dict:
    """Admins: give a voice on the server's Fish account to the person it belongs to."""
    from cognitrix.models import User

    await _admin(ctx)
    api_key = _server_fish_key()
    user = await User.get(body.user_id)
    if user is None:
        raise HTTPException(status_code=404, detail='Person not found')
    try:
        model = await fish_model(voice_id, api_key=api_key, fresh=True)
    except SpeechError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    if model is None:
        raise HTTPException(status_code=404, detail="The server's Fish account has no such voice.")
    owner = agent_access.owner_key(user)
    before = [v.user_id for v in await FishVoice.find({'voice_id': voice_id}) or []]
    await _forget_locally(voice_id, [u for u in before if u != owner])
    await FishVoice(user_id=owner, voice_id=voice_id, account=model.get('author') or '', shared=True,
                    title=model['title'], state=model['state'] or 'trained',
                    created_at=datetime.now(UTC).isoformat()).save()
    return {'status': 'given', 'owner': owner}


@audio_api.delete('/fish/server-voices/{voice_id}')
async def delete_server_voice(voice_id: str, ctx: AuthContext = Depends(get_auth_context)) -> dict:
    """Admins: delete a voice on the server's Fish account."""
    await _admin(ctx)
    api_key = _server_fish_key()
    owners = [v.user_id for v in await FishVoice.find({'voice_id': voice_id}) or []]
    try:
        await fish_forget(voice_id, api_key=api_key)
    except SpeechError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    await _forget_locally(voice_id, owners)
    return {'status': 'deleted'}
