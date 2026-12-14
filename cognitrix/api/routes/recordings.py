"""Recordings of what agents did on a computer (cognitrix/recordings).

Everything here is for the recording's owner, signed in as usual; anyone else
gets 404.

    POST /recordings/start            {run_id?|chat_id?, source: browser|desktop}
                                      -> {id, upload_url, max_seconds}; 409 {reason} when recording is off
    POST /recordings/{id}/chunk?n=N   raw video/webm or video/mp4 bytes, pieces in order from 0; 413 past the cap
                                      -> {id, size, next, stop}: stop true when recording was turned off
    GET  /recordings/{id}/state       {id, status, stop}: the recorder asks every few seconds
    POST /recordings/{id}/finish      {duration_s?} -> {id, status}
    GET  /recordings?run_id=|chat_id= -> {recordings: [...]}
    GET  /recordings/{id}/video       the file (Range supported)
"""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from cognitrix import recordings
from cognitrix.common.security import AuthContext, jwt_only

recordings_api = APIRouter(prefix='/recordings')


def _user_id(ctx: AuthContext) -> str:
    return str(getattr(ctx.user, 'id', '') or '')


def _refused(refused: recordings.Refused):
    if refused.status == 409:
        return JSONResponse(status_code=409, content={'reason': refused.reason})
    raise HTTPException(status_code=refused.status, detail=refused.reason)


async def _owned(recording_id: str, ctx: AuthContext) -> recordings.Recording:
    rec = await recordings.owned(_user_id(ctx), recording_id)
    if rec is None:
        raise HTTPException(status_code=404, detail='Recording not found.')
    return rec


class StartBody(BaseModel):
    run_id: str | None = Field(default=None, max_length=80)
    chat_id: str | None = Field(default=None, max_length=80)
    source: Literal['browser', 'desktop']


@recordings_api.post('/start')
async def start(body: StartBody, ctx: AuthContext = Depends(jwt_only)):
    try:
        rec = await recordings.start(_user_id(ctx), source=body.source, run_id=body.run_id, chat_id=body.chat_id)
    except recordings.Refused as refused:
        return _refused(refused)
    return {'id': rec.id, 'upload_url': f'/recordings/{rec.id}/chunk', 'max_seconds': recordings.MAX_SECONDS}


@recordings_api.post('/{recording_id}/chunk')
async def chunk(recording_id: str, request: Request, n: int = Query(ge=0), ctx: AuthContext = Depends(jwt_only)):
    rec = await _owned(recording_id, ctx)
    if int(request.headers.get('content-length') or 0) > recordings.MAX_CHUNK_BYTES:
        raise HTTPException(status_code=413, detail='This recording is full.')
    data = bytearray()
    async for part in request.stream():
        data += part
        if len(data) > recordings.MAX_CHUNK_BYTES:
            raise HTTPException(status_code=413, detail='This recording is full.')
    try:
        rec = await recordings.append(rec, n, bytes(data))
    except recordings.Refused as refused:
        return _refused(refused)
    return {'id': rec.id, 'size': rec.size, 'next': rec.chunks, 'stop': recordings.wants_stop(rec)}


@recordings_api.get('/{recording_id}/state')
async def state(recording_id: str, ctx: AuthContext = Depends(jwt_only)):
    rec = await _owned(recording_id, ctx)
    return {'id': rec.id, 'status': rec.status, 'stop': recordings.wants_stop(rec)}


class FinishBody(BaseModel):
    duration_s: float | None = Field(default=None, ge=0)


@recordings_api.post('/{recording_id}/finish')
async def finish(recording_id: str, body: FinishBody | None = None, ctx: AuthContext = Depends(jwt_only)):
    rec = await recordings.finish(await _owned(recording_id, ctx), body.duration_s if body else None)
    return {'id': rec.id, 'status': rec.status}


@recordings_api.get('')
async def listing(run_id: str = '', chat_id: str = '', ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    if not run_id and not chat_id:
        raise HTTPException(status_code=400, detail='Give run_id or chat_id.')
    rows = await recordings.listing(_user_id(ctx), run_id=run_id, chat_id=chat_id)
    return {'recordings': [recordings.view(r) for r in rows]}


@recordings_api.get('/{recording_id}/video')
async def video(recording_id: str, ctx: AuthContext = Depends(jwt_only)):
    rec = await _owned(recording_id, ctx)
    path = recordings.file_of(rec)
    if path is None or not path.is_file():
        raise HTTPException(status_code=404, detail='Recording not found.')
    # FileResponse answers Range requests (seeking in the player).
    return FileResponse(path, media_type=rec.mime, headers={
        'Cache-Control': 'private, no-store', 'Vary': 'Authorization', 'X-Content-Type-Options': 'nosniff'})
