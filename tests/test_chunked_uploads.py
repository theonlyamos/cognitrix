"""Tests for streaming/chunked attachment uploads over localhost and Tailscale."""
from __future__ import annotations

import asyncio
import errno
import hashlib
import io
import shutil
import struct
import time
import zlib

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from cognitrix.api.routes.uploads import uploads_api
from cognitrix.common.security import create_access_token
from cognitrix.media import chunked_uploads, document_capabilities, document_storage, staging
from cognitrix.media.types import MediaOwnership, MediaValidationError
from cognitrix.tailscale import doors


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
async def upload_env(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema, settings

    db_file = str(tmp_path / 'uploads.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()

    monkeypatch.setattr(settings, 'workdir', tmp_path / 'workdir')
    monkeypatch.setattr(settings, 'tools_root', tmp_path / 'tools')
    monkeypatch.setattr(staging.settings, 'workdir', tmp_path / 'workdir')
    chunked_uploads.clear_all_sessions_for_tests()
    yield tmp_path
    chunked_uploads.clear_all_sessions_for_tests()


async def _make_user_and_headers(name: str = 'Ada', email: str = 'ada@example.com'):
    from cognitrix.models import User

    user = User(name=name, email=email, password='x' * 20)
    await user.save()
    saved = await User.find_one({'email': email})
    token = create_access_token({'sub': saved.email, 'user_id': saved.id})
    return saved, {'Authorization': f'Bearer {token}'}


def _build_app(*, door: str | None = None) -> FastAPI:
    app = FastAPI()
    app.include_router(uploads_api, prefix='/api/v1')
    if door is not None:
        inner = app

        async def wrapped(scope, receive, send):
            if scope['type'] == 'http':
                scope = {**scope, doors.SCOPE_KEY: door}
            await inner(scope, receive, send)

        return wrapped  # type: ignore[return-value]
    return app


def _client(app, *, peer: tuple[str, int] = ('127.0.0.1', 50000)) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, client=peer)
    return httpx.AsyncClient(transport=transport, base_url='http://localhost')


async def test_unauthenticated_requests_rejected_on_every_upload_endpoint(upload_env):
    app = _build_app()
    async with _client(app) as client:
        assert (await client.get('/api/v1/uploads/capabilities')).status_code == 401
        assert (await client.post('/api/v1/uploads/sessions', json={
            'filename': 'big.pdf', 'total_bytes': 1024,
        })).status_code == 401
        fake_id = 'a' * 32
        assert (await client.get(f'/api/v1/uploads/sessions/{fake_id}')).status_code == 401
        assert (await client.put(f'/api/v1/uploads/sessions/{fake_id}/chunks/0', content=b'abc')).status_code == 401
        assert (await client.post(f'/api/v1/uploads/sessions/{fake_id}/complete', json={'sha256': '0' * 64})).status_code == 401
        assert (await client.delete(f'/api/v1/uploads/sessions/{fake_id}')).status_code == 401


async def test_cross_user_access_to_upload_session_is_denied(upload_env):
    _ada, ada_headers = await _make_user_and_headers('Ada', 'ada@example.com')
    _bob, bob_headers = await _make_user_and_headers('Bob', 'bob@example.com')
    app = _build_app()

    async with _client(app) as client:
        created = await client.post(
            '/api/v1/uploads/sessions',
            headers=ada_headers,
            json={'filename': 'secret.txt', 'total_bytes': 10, 'chunk_size': 5},
        )
        assert created.status_code == 201
        uid = created.json()['upload_id']

        assert (await client.get(f'/api/v1/uploads/sessions/{uid}', headers=bob_headers)).status_code == 404
        assert (await client.put(
            f'/api/v1/uploads/sessions/{uid}/chunks/0',
            headers=bob_headers,
            content=b'12345',
        )).status_code == 404
        assert (await client.post(
            f'/api/v1/uploads/sessions/{uid}/complete',
            headers=bob_headers,
            json={'sha256': _sha256(b'1234567890')},
        )).status_code == 404
        assert (await client.delete(f'/api/v1/uploads/sessions/{uid}', headers=bob_headers)).status_code == 404


async def test_transport_detection_allows_localhost_and_tailscale_and_blocks_remote(upload_env):
    _ada, headers = await _make_user_and_headers()

    # Localhost IPv4 & IPv6
    for peer, expected in (
        (('127.0.0.1', 50000), ('localhost', True)),
        (('::1', 50000), ('localhost', True)),
        (('100.64.12.34', 50000), ('tailscale', True)),
        (('100.127.255.1', 50000), ('tailscale', True)),
        (('fd7a:115c:a1e0::42', 50000), ('tailscale', True)),
        (('203.0.113.5', 50000), ('remote', False)),
        (('100.63.0.1', 50000), ('remote', False)),
        (('100.128.0.1', 50000), ('remote', False)),
    ):
        async with _client(_build_app(), peer=peer) as client:
            res = await client.get('/api/v1/uploads/capabilities', headers=headers)
            assert res.status_code == 200
            data = res.json()
            assert (data['transport'], data['chunked_supported']) == expected
            create = await client.post(
                '/api/v1/uploads/sessions',
                headers=headers,
                json={'filename': 'f.txt', 'total_bytes': 4, 'chunk_size': 4},
            )
            assert create.status_code == (201 if expected[1] else 403)

    # Proxied localhost (X-Forwarded-For, X-Real-IP, CF-Connecting-IP, True-Client-IP) must be treated as remote.
    async with _client(_build_app(), peer=('127.0.0.1', 50000)) as client:
        for header_name in ('X-Forwarded-For', 'X-Real-IP', 'CF-Connecting-IP', 'True-Client-IP'):
            proxied_headers = {**headers, header_name: '198.51.100.2'}
            caps = await client.get('/api/v1/uploads/capabilities', headers=proxied_headers)
            assert caps.json()['chunked_supported'] is False
            assert caps.json()['transport'] == 'remote'
            refused = await client.post(
                '/api/v1/uploads/sessions',
                headers=proxied_headers,
                json={'filename': 'f.txt', 'total_bytes': 4, 'chunk_size': 4},
            )
            assert refused.status_code == 403

    # Tailscale Serve private door allows chunked uploads; Tailscale Funnel public door blocks them.
    async with _client(_build_app(door=doors.TAILNET), peer=('198.51.100.7', 0)) as client:
        caps = await client.get('/api/v1/uploads/capabilities', headers=headers)
        assert caps.json()['chunked_supported'] is True
        assert caps.json()['transport'] == 'tailscale'
        ok = await client.post(
            '/api/v1/uploads/sessions',
            headers=headers,
            json={'filename': 'f.txt', 'total_bytes': 4, 'chunk_size': 4},
        )
        assert ok.status_code == 201

    async with _client(_build_app(door=doors.PUBLIC), peer=('198.51.100.7', 0)) as client:
        caps = await client.get('/api/v1/uploads/capabilities', headers=headers)
        assert caps.json()['chunked_supported'] is False
        assert caps.json()['transport'] == 'remote'
        denied = await client.post(
            '/api/v1/uploads/sessions',
            headers=headers,
            json={'filename': 'f.txt', 'total_bytes': 4, 'chunk_size': 4},
        )
        assert denied.status_code == 403


async def test_out_of_order_chunks_and_resume_reassemble_exact_bytes(upload_env):
    ada, headers = await _make_user_and_headers()
    c0, c1, c2 = b'AAAA' * 4, b'BBBB' * 4, b'CC'
    full = c0 + c1 + c2
    full_sha = _sha256(full)
    app = _build_app()

    async with _client(app) as client:
        created = await client.post(
            '/api/v1/uploads/sessions',
            headers=headers,
            json={'filename': 'ordered.txt', 'mime_type': 'text/plain', 'total_bytes': len(full), 'chunk_size': 16},
        )
        assert created.status_code == 201
        uid = created.json()['upload_id']
        assert created.json()['total_chunks'] == 3

        # Upload out of order: chunk 2, then chunk 0.
        r2 = await client.put(
            f'/api/v1/uploads/sessions/{uid}/chunks/2',
            headers={**headers, 'X-Chunk-SHA256': _sha256(c2)},
            content=c2,
        )
        assert r2.status_code == 200
        assert r2.json()['received_chunks'] == [2]

        r0 = await client.put(
            f'/api/v1/uploads/sessions/{uid}/chunks/0',
            headers={**headers, 'X-Chunk-SHA256': _sha256(c0)},
            content=c0,
        )
        assert r0.status_code == 200
        assert r0.json()['received_chunks'] == [0, 2]

        # Completing before chunk 1 arrives fails with 409 naming missing chunk 1.
        incomplete = await client.post(
            f'/api/v1/uploads/sessions/{uid}/complete',
            headers=headers,
            json={'sha256': full_sha},
        )
        assert incomplete.status_code == 409
        assert '1' in incomplete.json()['detail']

        # Resume check reports received_chunks accurately.
        status = await client.get(f'/api/v1/uploads/sessions/{uid}', headers=headers)
        assert status.status_code == 200
        assert status.json()['received_chunks'] == [0, 2]

        # Upload remaining chunk 1 and idempotently retry chunk 0.
        r1 = await client.put(
            f'/api/v1/uploads/sessions/{uid}/chunks/1',
            headers={**headers, 'X-Chunk-SHA256': _sha256(c1)},
            content=c1,
        )
        assert r1.status_code == 200
        retry0 = await client.put(
            f'/api/v1/uploads/sessions/{uid}/chunks/0',
            headers={**headers, 'X-Chunk-SHA256': _sha256(c0)},
            content=c0,
        )
        assert retry0.status_code == 200

        done = await client.post(
            f'/api/v1/uploads/sessions/{uid}/complete',
            headers=headers,
            json={'sha256': full_sha},
        )
        assert done.status_code == 200
        assert done.json()['sha256'] == full_sha
        assert done.json()['status'] == 'completed'

    # Verify assembled file on disk matches exact chunk order c0 + c1 + c2.
    session = chunked_uploads.get_session(uid, user_key=ada.id)
    assert session.payload_path.read_bytes() == full


async def test_chunk_and_whole_file_checksum_mismatches_and_bad_indices_rejected(upload_env):
    _ada, headers = await _make_user_and_headers()
    payload = b'hello streaming world'
    app = _build_app()

    async with _client(app) as client:
        created = await client.post(
            '/api/v1/uploads/sessions',
            headers=headers,
            json={'filename': 'verify.txt', 'total_bytes': len(payload), 'chunk_size': 10},
        )
        assert created.status_code == 201
        uid = created.json()['upload_id']

        # Out-of-range chunk index rejected.
        assert (await client.put(
            f'/api/v1/uploads/sessions/{uid}/chunks/99', headers=headers, content=b'x',
        )).status_code == 400
        assert (await client.put(
            f'/api/v1/uploads/sessions/{uid}/chunks/-1', headers=headers, content=b'x',
        )).status_code == 400

        # Bad per-chunk checksum rejected with 422 and chunk is NOT recorded.
        bad_chunk = await client.put(
            f'/api/v1/uploads/sessions/{uid}/chunks/0',
            headers={**headers, 'X-Chunk-SHA256': 'f' * 64},
            content=payload[:10],
        )
        assert bad_chunk.status_code == 422
        status = await client.get(f'/api/v1/uploads/sessions/{uid}', headers=headers)
        assert status.json()['received_chunks'] == []

        # Wrong chunk byte length rejected with 400.
        short = await client.put(
            f'/api/v1/uploads/sessions/{uid}/chunks/0',
            headers=headers,
            content=payload[:5],
        )
        assert short.status_code == 400

        # Upload all valid chunks.
        for idx, start in enumerate(range(0, len(payload), 10)):
            piece = payload[start:start + 10]
            res = await client.put(
                f'/api/v1/uploads/sessions/{uid}/chunks/{idx}',
                headers={**headers, 'X-Chunk-SHA256': _sha256(piece)},
                content=piece,
            )
            assert res.status_code == 200

        # Missing whole-file checksum rejected with 400.
        no_sha = await client.post(f'/api/v1/uploads/sessions/{uid}/complete', headers=headers, json={})
        assert no_sha.status_code == 400

        # Wrong whole-file checksum rejected with 422.
        wrong_sha = await client.post(
            f'/api/v1/uploads/sessions/{uid}/complete',
            headers=headers,
            json={'sha256': '0' * 64},
        )
        assert wrong_sha.status_code == 422

        # Correct whole-file checksum succeeds.
        ok = await client.post(
            f'/api/v1/uploads/sessions/{uid}/complete',
            headers=headers,
            json={'sha256': _sha256(payload)},
        )
        assert ok.status_code == 200


async def test_size_caps_enforced_at_session_init_chunk_and_claim(upload_env, monkeypatch):
    ada, headers = await _make_user_and_headers()
    monkeypatch.setattr(chunked_uploads, 'MAX_STREAMED_FILE_BYTES', 20)
    monkeypatch.setattr(chunked_uploads, 'MAX_STREAMED_TOTAL_BYTES', 30)
    monkeypatch.setattr(chunked_uploads, 'MAX_CHUNK_BYTES', 10)
    app = _build_app()

    async with _client(app) as client:
        # Exceeds file cap -> 413.
        too_big = await client.post(
            '/api/v1/uploads/sessions',
            headers=headers,
            json={'filename': 'huge.pdf', 'total_bytes': 21, 'chunk_size': 10},
        )
        assert too_big.status_code == 413

        # Exceeds chunk cap -> 413.
        chunk_too_big = await client.post(
            '/api/v1/uploads/sessions',
            headers=headers,
            json={'filename': 'ok.pdf', 'total_bytes': 15, 'chunk_size': 11},
        )
        assert chunk_too_big.status_code == 413

        # Dishonest chunk streaming more bytes than MAX_CHUNK_BYTES -> 413.
        created = await client.post(
            '/api/v1/uploads/sessions',
            headers=headers,
            json={'filename': 'f1.txt', 'total_bytes': 20, 'chunk_size': 10},
        )
        assert created.status_code == 201
        uid1 = created.json()['upload_id']

        async def oversized_stream():
            yield b'x' * 12

        over = await client.put(
            f'/api/v1/uploads/sessions/{uid1}/chunks/0',
            headers=headers,
            content=oversized_stream(),
        )
        assert over.status_code == 413

        # Complete two 20-byte uploads (each <= 20, combined 40 > 30 total cap).
        for idx, data in enumerate((b'a' * 10, b'b' * 10)):
            assert (await client.put(f'/api/v1/uploads/sessions/{uid1}/chunks/{idx}', headers=headers, content=data)).status_code == 200
        assert (await client.post(
            f'/api/v1/uploads/sessions/{uid1}/complete', headers=headers, json={'sha256': _sha256(b'a' * 10 + b'b' * 10)},
        )).status_code == 200

        created2 = await client.post(
            '/api/v1/uploads/sessions',
            headers=headers,
            json={'filename': 'f2.txt', 'total_bytes': 20, 'chunk_size': 10},
        )
        uid2 = created2.json()['upload_id']
        for idx, data in enumerate((b'c' * 10, b'd' * 10)):
            assert (await client.put(f'/api/v1/uploads/sessions/{uid2}/chunks/{idx}', headers=headers, content=data)).status_code == 200
        assert (await client.post(
            f'/api/v1/uploads/sessions/{uid2}/complete', headers=headers, json={'sha256': _sha256(b'c' * 10 + b'd' * 10)},
        )).status_code == 200

    with pytest.raises(Exception) as exc:
        chunked_uploads.claim_completed_sessions([uid1, uid2], user_key=ada.id)
    assert getattr(exc.value, 'status_code', None) == 413


async def test_streamed_large_document_stages_promotes_and_cannot_be_replayed(upload_env, monkeypatch):
    from cognitrix.session_ownership import claim_new

    ada, headers = await _make_user_and_headers()
    # Keep standard upload cap tiny (1 KiB) while streamed cap allows 16 KiB,
    # proving a file larger than MAX_UPLOAD_FILE_BYTES promotes cleanly end-to-end.
    monkeypatch.setattr(staging, 'MAX_UPLOAD_FILE_BYTES', 1024)
    monkeypatch.setattr(staging, 'MAX_UPLOAD_TOTAL_BYTES', 2048)

    payload = (b'row,value\n' * 600)  # 6000 bytes (> 1024 standard cap)
    app = _build_app()
    async with _client(app) as client:
        created = await client.post(
            '/api/v1/uploads/sessions',
            headers=headers,
            json={'filename': 'large.csv', 'mime_type': 'text/csv', 'total_bytes': len(payload), 'chunk_size': 2048},
        )
        assert created.status_code == 201
        uid = created.json()['upload_id']
        for idx, start in enumerate(range(0, len(payload), 2048)):
            chunk = payload[start:start + 2048]
            res = await client.put(
                f'/api/v1/uploads/sessions/{uid}/chunks/{idx}',
                headers={**headers, 'X-Chunk-SHA256': _sha256(chunk)},
                content=chunk,
            )
            assert res.status_code == 200
        done = await client.post(
            f'/api/v1/uploads/sessions/{uid}/complete',
            headers=headers,
            json={'sha256': _sha256(payload)},
        )
        assert done.status_code == 200

    staged = await staging.stage_chunked_uploads([uid], user_key=ada.id, stream_id='stream-1')
    assert len(staged.entries) == 1
    assert staged.entries[0].filename == 'large.csv'
    assert staged.entries[0].size_bytes == len(payload)

    # Replay of the same upload_id must fail (already claimed & discarded).
    with pytest.raises(Exception) as replay_exc:
        await staging.stage_chunked_uploads([uid], user_key=ada.id, stream_id='stream-1')
    assert getattr(replay_exc.value, 'status_code', None) == 404

    # Promote into session-owned durable document storage.
    await claim_new('sess-1', ada.id, 'agent-1')
    ownership = MediaOwnership(session_id='sess-1', user_id=ada.id, agent_id='agent-1')
    promoted = await staging.promote_staged_attachments(staged, ownership)
    try:
        assert len(promoted.document_paths) == 1
        assert promoted.document_paths[0]['name'] == 'large.csv'
        assert promoted.document_paths[0]['mime_type'] == 'text/csv'
    finally:
        staging.release_promoted_attachment_reservation(promoted)


async def test_delete_and_stale_sweep_clean_up_disk(upload_env):
    ada, headers = await _make_user_and_headers()
    app = _build_app()
    async with _client(app) as client:
        c1 = await client.post(
            '/api/v1/uploads/sessions',
            headers=headers,
            json={'filename': 'abort.txt', 'total_bytes': 8, 'chunk_size': 4},
        )
        uid1 = c1.json()['upload_id']
        s1_dir = chunked_uploads.get_session(uid1, user_key=ada.id).session_dir
        assert s1_dir.is_dir()

        deleted = await client.delete(f'/api/v1/uploads/sessions/{uid1}', headers=headers)
        assert deleted.status_code == 200
        assert not s1_dir.exists()
        assert (await client.get(f'/api/v1/uploads/sessions/{uid1}', headers=headers)).status_code == 404

        c2 = await client.post(
            '/api/v1/uploads/sessions',
            headers=headers,
            json={'filename': 'stale.txt', 'total_bytes': 8, 'chunk_size': 4},
        )
        uid2 = c2.json()['upload_id']
        s2 = chunked_uploads.get_session(uid2, user_key=ada.id)
        s2.expires_at = time.time() - 10
        removed = await chunked_uploads.sweep_stale_chunked_uploads()
        assert removed >= 1
        assert not s2.session_dir.exists()


def _make_oversized_valid_png(min_bytes: int) -> bytes:
    """Build a valid PNG exceeding ``min_bytes`` using a valid ancillary tEXt chunk."""
    from PIL import Image

    buf = io.BytesIO()
    Image.new('RGB', (1, 1), color=(255, 0, 0)).save(buf, format='PNG')
    raw = buf.getvalue()
    # Insert a valid tEXt chunk right before the trailing 12-byte IEND chunk.
    pad_len = max(1, min_bytes - len(raw))
    chunk_type = b'tEXt'
    chunk_data = b'pad\x00' + (b'A' * pad_len)
    crc = zlib.crc32(chunk_type)
    crc = zlib.crc32(chunk_data, crc) & 0xFFFFFFFF
    text_chunk = struct.pack('>I', len(chunk_data)) + chunk_type + chunk_data + struct.pack('>I', crc)
    return raw[:-12] + text_chunk + raw[-12:]


async def test_streamed_over_10mib_csv_promotes_and_over_10mib_png_rejected(upload_env):
    """End-to-end regression with MAX_IMAGE_BYTES and MAX_UPLOAD_FILE_BYTES unpatched."""
    from cognitrix.artifacts import DocumentArtifact
    from cognitrix.session_ownership import claim_new

    ada, headers = await _make_user_and_headers()
    csv_payload = b'col1,col2\n' * (11 * 1024 * 1024 // 10 + 10)
    assert len(csv_payload) > 10 * 1024 * 1024
    chunk_size = 4 * 1024 * 1024
    app = _build_app()

    async with _client(app) as client:
        created = await client.post(
            '/api/v1/uploads/sessions',
            headers=headers,
            json={
                'filename': 'big-dataset.csv',
                'mime_type': 'text/csv',
                'total_bytes': len(csv_payload),
                'chunk_size': chunk_size,
            },
        )
        assert created.status_code == 201
        csv_uid = created.json()['upload_id']
        for idx, start in enumerate(range(0, len(csv_payload), chunk_size)):
            part = csv_payload[start:start + chunk_size]
            res = await client.put(
                f'/api/v1/uploads/sessions/{csv_uid}/chunks/{idx}',
                headers={**headers, 'X-Chunk-SHA256': _sha256(part)},
                content=part,
            )
            assert res.status_code == 200
        done = await client.post(
            f'/api/v1/uploads/sessions/{csv_uid}/complete',
            headers=headers,
            json={'sha256': _sha256(csv_payload)},
        )
        assert done.status_code == 200

    staged_csv = await staging.stage_chunked_uploads([csv_uid], user_key=ada.id, stream_id='stream-big-csv')
    await claim_new('sess-big-csv', ada.id, 'agent-1')
    ownership = MediaOwnership(session_id='sess-big-csv', user_id=ada.id, agent_id='agent-1')
    promoted = await staging.promote_staged_attachments(staged_csv, ownership)
    try:
        assert promoted.image_refs == []
        assert len(promoted.document_paths) == 1
        assert promoted.document_paths[0]['name'] == 'big-dataset.csv'
        assert promoted.document_paths[0]['mime_type'] == 'text/csv'
        doc_id = promoted.document_paths[0]['id']
        stored = await DocumentArtifact.get(doc_id)
        assert stored is not None
        assert stored.size_bytes == len(csv_payload)
        assert stored.max_size_bytes == staging.MAX_STREAMED_UPLOAD_FILE_BYTES
        # Capability minting and bounded read also honor the streamed document's limit.
        grants = await document_capabilities.load_turn_document_capabilities(
            ownership, fresh_document_ids=(doc_id,),
        )
        assert len(grants) == 1
        assert grants[0].max_size_bytes == staging.MAX_STREAMED_UPLOAD_FILE_BYTES
        read_back = document_storage.read_document_sync(document_capabilities.storage_record(grants[0]))
        assert len(read_back) == len(csv_payload)
        assert _sha256(read_back) == _sha256(csv_payload)
    finally:
        staging.release_promoted_attachment_reservation(promoted)

    # A real >10 MiB PNG must STILL be rejected by MAX_IMAGE_BYTES at promotion.
    png_payload = _make_oversized_valid_png(11 * 1024 * 1024)
    assert len(png_payload) > 10 * 1024 * 1024
    async with _client(app) as client:
        created_png = await client.post(
            '/api/v1/uploads/sessions',
            headers=headers,
            json={
                'filename': 'huge.png',
                'mime_type': 'image/png',
                'total_bytes': len(png_payload),
                'chunk_size': chunk_size,
            },
        )
        assert created_png.status_code == 201
        png_uid = created_png.json()['upload_id']
        for idx, start in enumerate(range(0, len(png_payload), chunk_size)):
            part = png_payload[start:start + chunk_size]
            res = await client.put(
                f'/api/v1/uploads/sessions/{png_uid}/chunks/{idx}',
                headers={**headers, 'X-Chunk-SHA256': _sha256(part)},
                content=part,
            )
            assert res.status_code == 200
        done_png = await client.post(
            f'/api/v1/uploads/sessions/{png_uid}/complete',
            headers=headers,
            json={'sha256': _sha256(png_payload)},
        )
        assert done_png.status_code == 200

    staged_png = await staging.stage_chunked_uploads([png_uid], user_key=ada.id, stream_id='stream-big-png')
    with pytest.raises(MediaValidationError, match='10 MiB'):
        await staging.promote_staged_attachments(staged_png, ownership)


async def test_concurrent_delete_during_chunk_body_read_returns_404_without_500(upload_env):
    ada, _headers = await _make_user_and_headers()
    session = await chunked_uploads.create_session(
        user_key=ada.id,
        filename='race.bin',
        total_bytes=8,
        chunk_size=8,
    )
    first_piece_sent = asyncio.Event()
    allow_finish = asyncio.Event()

    async def slow_stream():
        yield b'abcd'
        first_piece_sent.set()
        await allow_finish.wait()
        yield b'efgh'

    write_task = asyncio.create_task(
        chunked_uploads.write_chunk(
            session,
            chunk_index=0,
            stream=slow_stream(),
            content_length=8,
            expected_chunk_sha256=_sha256(b'abcdefgh'),
        )
    )
    await asyncio.wait_for(first_piece_sent.wait(), timeout=2.0)

    # delete_session must acquire session.lock() without being blocked by the slow body read.
    await asyncio.wait_for(
        chunked_uploads.delete_session(session.upload_id, user_key=ada.id),
        timeout=2.0,
    )
    assert session.status == 'deleted'
    assert not session.session_dir.exists()

    # Letting the body read complete must return a clean 404 (never 500 FileNotFoundError).
    allow_finish.set()
    with pytest.raises(HTTPException) as exc:
        await write_task
    assert exc.value.status_code == 404
    assert not session.session_dir.exists()


async def test_concurrent_sweep_during_chunk_body_read_returns_404(upload_env):
    ada, _headers = await _make_user_and_headers()
    session = await chunked_uploads.create_session(
        user_key=ada.id,
        filename='sweep-race.bin',
        total_bytes=8,
        chunk_size=8,
    )
    first_piece_sent = asyncio.Event()
    allow_finish = asyncio.Event()

    async def slow_stream():
        yield b'1234'
        first_piece_sent.set()
        await allow_finish.wait()
        yield b'5678'

    write_task = asyncio.create_task(
        chunked_uploads.write_chunk(
            session,
            chunk_index=0,
            stream=slow_stream(),
            content_length=8,
        )
    )
    await asyncio.wait_for(first_piece_sent.wait(), timeout=2.0)
    session.expires_at = time.time() - 5
    removed = await asyncio.wait_for(chunked_uploads.sweep_stale_chunked_uploads(), timeout=2.0)
    assert removed >= 1
    assert session.status == 'deleted'

    allow_finish.set()
    with pytest.raises(HTTPException) as exc:
        await write_task
    assert exc.value.status_code == 404


async def test_user_active_byte_budget_and_disk_free_space_bounds(upload_env, monkeypatch):
    _ada, headers = await _make_user_and_headers()
    monkeypatch.setattr(chunked_uploads, 'MAX_ACTIVE_BYTES_PER_USER', 100)
    app = _build_app()

    async with _client(app) as client:
        ok1 = await client.post(
            '/api/v1/uploads/sessions',
            headers=headers,
            json={'filename': 'a.bin', 'total_bytes': 60, 'chunk_size': 60},
        )
        assert ok1.status_code == 201
        uid1 = ok1.json()['upload_id']

        # Second session pushes user over 100-byte active budget -> 429.
        over_budget = await client.post(
            '/api/v1/uploads/sessions',
            headers=headers,
            json={'filename': 'b.bin', 'total_bytes': 50, 'chunk_size': 50},
        )
        assert over_budget.status_code == 429

        # Deleting first session frees the user's byte budget.
        assert (await client.delete(f'/api/v1/uploads/sessions/{uid1}', headers=headers)).status_code == 200
        ok2 = await client.post(
            '/api/v1/uploads/sessions',
            headers=headers,
            json={'filename': 'b.bin', 'total_bytes': 50, 'chunk_size': 50},
        )
        assert ok2.status_code == 201

        # Insufficient free disk space -> 507.
        monkeypatch.setattr(
            shutil,
            'disk_usage',
            lambda _path: shutil._ntuple_diskusage(1024, 1020, 4),
        )
        no_space = await client.post(
            '/api/v1/uploads/sessions',
            headers=headers,
            json={'filename': 'c.bin', 'total_bytes': 10, 'chunk_size': 10},
        )
        assert no_space.status_code == 507


async def test_committed_unwritten_bytes_accounted_in_free_disk_space_check(upload_env, monkeypatch):
    _ada, ada_headers = await _make_user_and_headers('Ada', 'ada@example.com')
    _bob, bob_headers = await _make_user_and_headers('Bob', 'bob@example.com')
    monkeypatch.setattr(chunked_uploads, 'MIN_FREE_DISK_BYTES', 100)

    free_bytes = 250
    monkeypatch.setattr(
        shutil,
        'disk_usage',
        lambda _path: shutil._ntuple_diskusage(1000, 1000 - free_bytes, free_bytes),
    )
    app = _build_app()

    async with _client(app) as client:
        # Session 1 commits 100 unwritten bytes (100 + 100 min = 200 <= 250 free).
        s1 = await client.post(
            '/api/v1/uploads/sessions',
            headers=ada_headers,
            json={'filename': 'first.bin', 'total_bytes': 100, 'chunk_size': 50},
        )
        assert s1.status_code == 201
        uid1 = s1.json()['upload_id']

        # Session 2 asks for 60 bytes: 60 + 100 committed + 100 min = 260 > 250 -> 507.
        s2_blocked = await client.post(
            '/api/v1/uploads/sessions',
            headers=bob_headers,
            json={'filename': 'second.bin', 'total_bytes': 60, 'chunk_size': 60},
        )
        assert s2_blocked.status_code == 507

        # Writing 50 bytes of Session 1 reduces its unwritten commitment to 50 and free disk to 200.
        put0 = await client.put(
            f'/api/v1/uploads/sessions/{uid1}/chunks/0',
            headers=ada_headers,
            content=b'x' * 50,
        )
        assert put0.status_code == 200
        free_bytes = 200

        # 60 + 50 committed unwritten + 100 min = 210 > 200 -> still 507.
        s2_still_blocked = await client.post(
            '/api/v1/uploads/sessions',
            headers=bob_headers,
            json={'filename': 'second.bin', 'total_bytes': 60, 'chunk_size': 60},
        )
        assert s2_still_blocked.status_code == 507

        # 50 + 50 committed unwritten + 100 min = 200 <= 200 -> succeeds.
        s3 = await client.post(
            '/api/v1/uploads/sessions',
            headers=bob_headers,
            json={'filename': 'fits.bin', 'total_bytes': 50, 'chunk_size': 50},
        )
        assert s3.status_code == 201

        # Deleting Session 1 frees its remaining unwritten commitment and disk space.
        assert (await client.delete(f'/api/v1/uploads/sessions/{uid1}', headers=ada_headers)).status_code == 200
        free_bytes = 250
        # 60 + 50 (from s3) + 100 min = 210 <= 250 -> now succeeds.
        s2_ok = await client.post(
            '/api/v1/uploads/sessions',
            headers=bob_headers,
            json={'filename': 'second.bin', 'total_bytes': 60, 'chunk_size': 60},
        )
        assert s2_ok.status_code == 201


async def test_write_chunk_enospc_returns_507_without_recording_chunk(upload_env, monkeypatch):
    _ada, headers = await _make_user_and_headers()
    app = _build_app()

    async with _client(app) as client:
        created = await client.post(
            '/api/v1/uploads/sessions',
            headers=headers,
            json={'filename': 'diskfull.bin', 'total_bytes': 10, 'chunk_size': 5},
        )
        assert created.status_code == 201
        uid = created.json()['upload_id']

        def fail_enospc(_path, _offset, _data):
            raise OSError(errno.ENOSPC, 'No space left on device')

        monkeypatch.setattr(chunked_uploads, '_write_at_offset', fail_enospc)

        res = await client.put(
            f'/api/v1/uploads/sessions/{uid}/chunks/0',
            headers={**headers, 'X-Chunk-SHA256': _sha256(b'12345')},
            content=b'12345',
        )
        assert res.status_code == 507
        assert 'storage space' in res.json()['detail'].lower()

        status = await client.get(f'/api/v1/uploads/sessions/{uid}', headers=headers)
        assert status.status_code == 200
        assert status.json()['received_chunks'] == []
        assert status.json()['received_bytes'] == 0
