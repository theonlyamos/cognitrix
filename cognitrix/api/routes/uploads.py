"""Authenticated chunked/resumable streaming upload routes for large attachments.

Used when the backend is reachable directly over localhost or Tailscale (private
tailnet). Public / proxied callers fall back to the existing bounded upload path.
Every endpoint requires a valid JWT session.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from cognitrix.agents import access as agent_access
from cognitrix.common.security import AuthContext, get_auth_context, jwt_only
from cognitrix.media import chunked_uploads
from cognitrix.media.staging import MAX_UPLOAD_COUNT, MAX_UPLOAD_FILE_BYTES, MAX_UPLOAD_TOTAL_BYTES

uploads_api = APIRouter(prefix='/uploads', dependencies=[Depends(jwt_only)])


def _user_key(ctx: AuthContext) -> str:
    return agent_access.owner_key(ctx.user)


def _require_local_or_tailscale(request: Request) -> str:
    transport, supported = chunked_uploads.upload_transport(request)
    if not supported:
        raise HTTPException(
            status_code=403,
            detail='Chunked uploads are only available over localhost or Tailscale.',
        )
    return transport


class CreateUploadSessionRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=512)
    mime_type: str = Field(default='application/octet-stream', max_length=255)
    total_bytes: int
    chunk_size: int | None = None
    sha256: str | None = None


class CompleteUploadSessionRequest(BaseModel):
    sha256: str | None = None


@uploads_api.get('/capabilities')
async def upload_capabilities(
    request: Request,
    _ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    """Report whether streaming chunked uploads are enabled on this transport and the active limits."""
    transport, supported = chunked_uploads.upload_transport(request)
    return {
        'chunked_supported': supported,
        'transport': transport,
        'chunk_bytes': chunked_uploads.DEFAULT_CHUNK_BYTES,
        'max_chunk_bytes': chunked_uploads.MAX_CHUNK_BYTES,
        'threshold_bytes': chunked_uploads.STREAMING_THRESHOLD_BYTES,
        'max_file_bytes': chunked_uploads.MAX_STREAMED_FILE_BYTES if supported else MAX_UPLOAD_FILE_BYTES,
        'max_total_bytes': chunked_uploads.MAX_STREAMED_TOTAL_BYTES if supported else MAX_UPLOAD_TOTAL_BYTES,
        'max_files': MAX_UPLOAD_COUNT,
        'fallback_max_file_bytes': MAX_UPLOAD_FILE_BYTES,
        'fallback_max_total_bytes': MAX_UPLOAD_TOTAL_BYTES,
    }


@uploads_api.post('/sessions', status_code=201)
async def create_upload_session(
    body: CreateUploadSessionRequest,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    """Start a new resumable chunked upload session (localhost / Tailscale only)."""
    _require_local_or_tailscale(request)
    session = await chunked_uploads.create_session(
        user_key=_user_key(ctx),
        filename=body.filename,
        mime_type=body.mime_type,
        total_bytes=body.total_bytes,
        chunk_size=body.chunk_size,
        expected_sha256=body.sha256,
    )
    return session.summary()


@uploads_api.get('/sessions/{upload_id}')
async def get_upload_session(
    upload_id: str,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    """Inspect a chunked upload session (received chunk indices, progress, status) for resume."""
    session = chunked_uploads.get_session(upload_id, user_key=_user_key(ctx))
    return session.summary()


@uploads_api.put('/sessions/{upload_id}/chunks/{chunk_index}')
async def upload_chunk(
    upload_id: str,
    chunk_index: int,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    """Stream one raw binary chunk at ``chunk_index`` with optional ``X-Chunk-SHA256`` verification."""
    _require_local_or_tailscale(request)
    session = chunked_uploads.get_session(upload_id, user_key=_user_key(ctx))
    raw_len = request.headers.get('content-length')
    content_length: int | None = None
    if raw_len is not None and raw_len.strip():
        try:
            content_length = int(raw_len.strip())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail='Invalid Content-Length.') from exc
    return await chunked_uploads.write_chunk(
        session,
        chunk_index=chunk_index,
        stream=request.stream(),
        content_length=content_length,
        expected_chunk_sha256=request.headers.get('x-chunk-sha256'),
    )


@uploads_api.post('/sessions/{upload_id}/complete')
async def complete_upload_session(
    upload_id: str,
    request: Request,
    body: CompleteUploadSessionRequest | None = None,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    """Finalize a chunked upload after verifying chunk completeness and whole-file SHA-256."""
    _require_local_or_tailscale(request)
    session = chunked_uploads.get_session(upload_id, user_key=_user_key(ctx))
    completed = await chunked_uploads.complete_session(
        session,
        sha256=body.sha256 if body is not None else None,
    )
    return {
        'upload_id': completed.upload_id,
        'filename': completed.filename,
        'mime_type': completed.mime_type,
        'size_bytes': completed.total_bytes,
        'sha256': completed.verified_sha256,
        'status': completed.status,
    }


@uploads_api.delete('/sessions/{upload_id}')
async def abort_upload_session(
    upload_id: str,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    """Abort and delete an in-progress or completed upload session."""
    await chunked_uploads.delete_session(upload_id, user_key=_user_key(ctx))
    return {'status': 'deleted'}
