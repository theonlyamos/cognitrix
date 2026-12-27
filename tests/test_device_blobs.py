"""Hybrid CAS blob layer, resumable RPC, multi-peer fallback, Always-On Peer
Mirror, and per-device offline pinning (cognitrix/devices/blobs.py).
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import sqlite3
import time
import uuid
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_device_sync import Device, _pair, _until, sync, template, two  # noqa: F401 - fixtures

from cognitrix.devices import blobs, calls, files, identity, wire
from cognitrix.devices import service as service_module

pytestmark = pytest.mark.sqlite_only


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _session(d: Device, **extra) -> str:
    sid = str(uuid.uuid4())
    cols = {'id': sid, 'user_id': d.owner, 'chat': '[]', **extra}
    d.run(f'INSERT INTO sessions ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})', *cols.values())
    return sid


def _page(d: Device, **extra) -> str:
    pid = str(uuid.uuid4())
    cols = {
        'id': pid,
        'owner_id': d.owner,
        'agent_id': '',
        'session_id': '',
        'task_id': '',
        'title': 'Synced Report',
        'format': 'markdown',
        'version': 1,
        'head_version_id': '',
        'size_bytes': 12,
        'shared_with': '{}',
        'public': 0,
        'public_token': '',
        'share_version': 0,
        'pinned': 0,
        'powers': '[]',
        'created': '2026-12-26 10:00:00',
        'updated': '2026-12-26 10:00:00',
        **extra,
    }
    d.run(f'INSERT INTO artifact_pages ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})', *cols.values())
    return pid


def _version(d: Device, page_id: str, number: int = 1, **extra) -> str:
    vid = str(uuid.uuid4())
    cols = {
        'id': vid,
        'page_id': page_id,
        'number': number,
        'size_bytes': 12,
        'sha256': '',
        'note': '',
        'agent_id': '',
        'session_id': '',
        'task_id': '',
        'run_id': '',
        'parent_version_id': '',
        'made_on': '',
        'created': '2026-12-26 10:00:00',
        **extra,
    }
    d.run(f'INSERT INTO artifact_versions ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})', *cols.values())
    return vid


def _produced(d: Device, **extra) -> str:
    fid = str(uuid.uuid4())
    cols = {
        'id': fid,
        'owner_id': d.owner,
        'session_id': '',
        'task_id': '',
        'name': 'report.bin',
        'path': '',
        'source': 'sandbox',
        'mtime': 1.0,
        'size_bytes': 10,
        'sha256': '',
        'shared': 1,
        'shown': 1,
        'stored': 0,
        'storage_key': '',
        'thumb_key': '',
        'created': '2026-12-26 10:00:00',
        **extra,
    }
    d.run(f'INSERT INTO produced_files ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})', *cols.values())
    return fid


def _write_page_src(svc, page_id: str, version_id: str, data: bytes) -> Path:
    path = blobs._version_path(page_id, version_id, svc)  # noqa: SLF001
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _write_produced_copy(svc, owner: str, file_id: str, name: str, data: bytes) -> tuple[str, Path]:
    from cognitrix.produced_files import storage

    key = f'{storage.folder_key(owner, file_id)}/file/{storage.safe_name(name)}'
    dest = blobs._resolve_under(blobs._produced_root(svc), key)  # noqa: SLF001
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return key, dest


def _write_produced_thumb(svc, owner: str, file_id: str, data: bytes) -> tuple[str, Path]:
    from cognitrix.produced_files import storage

    key = f'{storage.folder_key(owner, file_id)}/thumb.jpg'
    dest = blobs._resolve_under(blobs._produced_root(svc), key)  # noqa: SLF001
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return key, dest


def _make_service(tmp_path: Path, template_db: Path, name: str, owner: str, *, mirror: bool = False):
    dev = Device(tmp_path, template_db, name, owner)
    home = identity.Home(tmp_path / f'{name}-home')
    home.rename(name)
    home.save_settings({'mirror': mirror, 'mirror_budget_mb': 10240})
    svc = service_module.DeviceSync(str(dev.path), host='127.0.0.1', port=0, home=home)
    svc.workdir = tmp_path / f'{name}-work'
    svc.workdir.mkdir(parents=True, exist_ok=True)
    return dev, svc


async def _pair_any(sa, owner_a: str, sb, owner_b: str):
    made = await sa.make_code(owner_a)
    await sb.start_join(owner_b, f'127.0.0.1:{sa.port}', made['code'].lower().replace('-', ''))
    request = await _until(lambda: sa.pending_requests())
    await _until(lambda: sb.join_status().get('state') == 'waiting')
    sa.decide(request[0]['id'], True)
    await _until(lambda: sb.join_status().get('state') == 'joined')


# ---------------------------------------------------------------------------
# 1. Wire framing: blobs-v1 capability and skipping zlib compression


async def test_wire_blobs_v1_skips_zlib_compression_and_stays_backwards_compatible():
    sent_frames: list[bytes] = []

    class FakeWS:
        def __init__(self, inbox: list[bytes], outbox: list[bytes]):
            self.inbox = inbox
            self.outbox = outbox

        async def send_bytes(self, data: bytes) -> None:
            self.outbox.append(data)

        async def receive(self):
            import aiohttp

            return SimpleNamespace(type=aiohttp.WSMsgType.BINARY, data=self.inbox.pop(0))

        async def close(self) -> None:
            pass

    key_a, key_b = os.urandom(32), os.urandom(32)
    # Modern blobs-v1 pair
    ws_a = FakeWS([], sent_frames)
    ws_b = FakeWS(sent_frames, [])
    ch_a = wire.Channel(ws_a, key_a, key_b, {'caps': [wire.CALLS_CAPABILITY, wire.BLOBS_CAPABILITY]})
    ch_b = wire.Channel(ws_b, key_b, key_a, {'caps': [wire.CALLS_CAPABILITY, wire.BLOBS_CAPABILITY]})
    assert ch_a.supports_blobs and ch_b.supports_blobs

    payload = {'t': 'event', 'id': '1', 'e': {'d': 'AAAA' * 20}}
    await ch_a.send(payload, compress=False)
    # Inspect decrypted plaintext directly: must be raw JSON starting with '{', NOT zlib
    plaintext = ch_b._recv.decrypt((0).to_bytes(12, 'big'), sent_frames[0], None)  # noqa: SLF001
    assert plaintext.startswith(b'{')
    assert await ch_b.recv() == payload

    # Compressed frame still works over blobs-v1 channel
    await ch_a.send({'t': 'have', 'v': {'x': 1}}, compress=True)
    plaintext2 = ch_b._recv.decrypt((1).to_bytes(12, 'big'), sent_frames[0], None)  # noqa: SLF001
    assert plaintext2[0] != ord('{') and zlib.decompress(plaintext2).startswith(b'{')
    assert await ch_b.recv() == {'t': 'have', 'v': {'x': 1}}

    # Legacy peer without blobs-v1: compress=False automatically falls back to zlib
    legacy_frames: list[bytes] = []
    ch_new = wire.Channel(FakeWS([], legacy_frames), key_a, key_b, {'caps': [wire.CALLS_CAPABILITY]})
    ch_old = wire.Channel(FakeWS(legacy_frames, []), key_b, key_a, {'caps': [wire.CALLS_CAPABILITY]})
    assert not ch_new.supports_blobs
    await ch_new.send(payload, compress=False)
    legacy_plain = ch_old._recv.decrypt((0).to_bytes(12, 'big'), legacy_frames[0], None)  # noqa: SLF001
    assert legacy_plain[0] != ord('{') and zlib.decompress(legacy_plain).startswith(b'{')
    assert await ch_old.recv() == payload


# ---------------------------------------------------------------------------
# 2. Anti-probing guard: resolve_authorized_sha, blob_have, blob_get


async def test_anti_probing_auth_guard_blocks_unreferenced_incognito_public_and_foreign(two, monkeypatch, tmp_path):  # noqa: F811
    a, b, sa, sb = two
    sa.workdir = tmp_path / 'a-work'
    sb.workdir = tmp_path / 'b-work'
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)

    # Foreign user on A
    a.run("INSERT INTO users (id, name, email) VALUES ('kofi', 'Kofi', 'kofi@example.com')")

    # 1. Authorized synced ArtifactVersion
    ok_bytes = b'# Synced page body'
    ok_sha = _sha(ok_bytes)
    ok_pid = _page(a, title='Public-safe owner page')
    ok_vid = _version(a, ok_pid, 1, sha256=ok_sha, size_bytes=len(ok_bytes))
    _write_page_src(sa, ok_pid, ok_vid, ok_bytes)

    # 2. Authorized synced ProducedFile
    pf_bytes = b'produced-file-bytes-1234'
    pf_sha = _sha(pf_bytes)
    normal_sid = _session(a)
    pf_id = _produced(a, session_id=normal_sid, name='deliverable.bin', sha256=pf_sha, size_bytes=len(pf_bytes))
    pf_key, _ = _write_produced_copy(sa, a.owner, pf_id, 'deliverable.bin', pf_bytes)
    a.run('UPDATE produced_files SET stored=1, storage_key=? WHERE id=?', pf_key, pf_id)

    # 3. Authorized synced Artifact (chat image indexed in syncblobs)
    img_bytes = b'\x89PNG\r\n\x1a\nfake-image-payload'
    img_sha = _sha(img_bytes)
    img_id = str(uuid.uuid4())
    img_key = f'{normal_sid}/{img_id}.png'
    a.run(
        'INSERT INTO artifacts (id, session_id, user_id, storage_key, mime_type, size_bytes) VALUES (?, ?, ?, ?, ?, ?)',
        img_id, normal_sid, a.owner, img_key, 'image/png', len(img_bytes),
    )
    img_path = blobs._resolve_under(blobs._images_root(sa), img_key)  # noqa: SLF001
    img_path.parent.mkdir(parents=True, exist_ok=True)
    img_path.write_bytes(img_bytes)
    blobs.record_local_blob(img_sha, len(img_bytes), kind='artifact_image', ref_table='artifacts', ref_id=img_id, svc=sa)

    # 4. Unreferenced hash (even if inserted into syncblobs!)
    unref_sha = _sha(b'unreferenced-secret-blob')
    blobs.record_local_blob(unref_sha, 24, kind='other', ref_table='produced_files', ref_id='missing-id', svc=sa)

    # 5. Incognito chat page + produced file
    incog_sid = _session(a, incognito=1)
    incog_bytes = b'incognito-secret-page'
    incog_sha = _sha(incog_bytes)
    incog_pid = _page(a, session_id=incog_sid, title='Secret')
    incog_vid = _version(a, incog_pid, 1, sha256=incog_sha, size_bytes=len(incog_bytes))
    _write_page_src(sa, incog_pid, incog_vid, incog_bytes)

    # 6. Public-link visitor chat page
    pub_sid = _session(a, public_link_id='pub-1', visitor_key='vis-1')
    pub_bytes = b'visitor-page-content'
    pub_sha = _sha(pub_bytes)
    pub_pid = _page(a, session_id=pub_sid, title='Visitor')
    pub_vid = _version(a, pub_pid, 1, sha256=pub_sha, size_bytes=len(pub_bytes))
    _write_page_src(sa, pub_pid, pub_vid, pub_bytes)

    # 7. Foreign user page
    foreign_bytes = b'kofi-private-doc'
    foreign_sha = _sha(foreign_bytes)
    foreign_pid = _page(a, owner_id='kofi', title='Kofi')
    foreign_vid = _version(a, foreign_pid, 1, sha256=foreign_sha, size_bytes=len(foreign_bytes))
    _write_page_src(sa, foreign_pid, foreign_vid, foreign_bytes)

    # 8. Unshared task-shelf clutter ProducedFile
    tid = str(uuid.uuid4())
    a.run('INSERT INTO tasks (id, owner_id, title) VALUES (?, ?, ?)', tid, a.owner, 'Job')
    clutter_bytes = b'unshared-task-clutter'
    clutter_sha = _sha(clutter_bytes)
    clutter_id = _produced(a, task_id=tid, name='tmp.log', shared=0, shown=0, sha256=clutter_sha, size_bytes=len(clutter_bytes))
    ck, _ = _write_produced_copy(sa, a.owner, clutter_id, 'tmp.log', clutter_bytes)
    a.run('UPDATE produced_files SET stored=1, storage_key=? WHERE id=?', ck, clutter_id)

    # Direct resolve_authorized_sha checks
    assert blobs.resolve_authorized_sha(sa, ok_sha) is not None
    assert blobs.resolve_authorized_sha(sa, pf_sha) is not None
    assert blobs.resolve_authorized_sha(sa, img_sha) is not None
    for forbidden in (unref_sha, incog_sha, pub_sha, foreign_sha, clutter_sha, 'not-a-sha'):
        assert blobs.resolve_authorized_sha(sa, forbidden) is None

    # Live RPC checks from B -> A
    a_id = sa.home.identity().id
    res = await sb.call(a_id, 'blob_have', {'shas': [
        ok_sha, pf_sha, img_sha, unref_sha, incog_sha, pub_sha, foreign_sha, clutter_sha, 'invalid',
    ]})
    assert set(res['have']) == {ok_sha, pf_sha, img_sha}

    for forbidden in (unref_sha, incog_sha, pub_sha, foreign_sha, clutter_sha):
        with pytest.raises(calls.CallError) as exc:
            await sb.call(a_id, 'blob_get', {'sha': forbidden, 'offset': 0, 'length': 0})
        assert exc.value.code == 'missing'


# ---------------------------------------------------------------------------
# 3. .part range-resume & SHA-256 mismatch rejection


async def test_part_range_resume_and_interrupted_state(two, monkeypatch, tmp_path):  # noqa: F811
    a, b, sa, sb = two
    sa.workdir = tmp_path / 'a-work'
    sb.workdir = tmp_path / 'b-work'
    # Disable background eager mirror so only our explicit fetch_blob calls hit blob_get.
    monkeypatch.setattr(blobs, 'schedule_mirror', lambda _svc: None)
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)

    monkeypatch.setattr(blobs, 'BLOB_CHUNK', 512)
    payload = os.urandom(2048)
    sha = _sha(payload)
    pid = _page(a, title='Big Page')
    vid = _version(a, pid, 1, sha256=sha, size_bytes=len(payload))
    _write_page_src(sa, pid, vid, payload)

    # Intercept sb.call so the first blob_get streams 2 chunks (1024 bytes) then drops!
    orig_call = sb.call
    seen_offsets: list[int] = []
    first_try = True

    async def flaky_call(device_id, op_name, args=None, *, on_event=None, timeout=30.0, sync_first=False):
        nonlocal first_try
        if op_name == 'blob_get':
            seen_offsets.append(int((args or {}).get('offset', 0)))
            if first_try:
                first_try = False
                # Forward first 2 chunks via real server, then simulate mid-stream disconnect
                chunks_seen = 0

                async def cut_after_two(ev):
                    nonlocal chunks_seen
                    await on_event(ev)
                    chunks_seen += 1
                    if chunks_seen >= 2:
                        raise calls.CallError('interrupted', 'Lost connection mid-stream.')

                return await orig_call(device_id, op_name, args, on_event=cut_after_two, timeout=timeout)
        return await orig_call(device_id, op_name, args, on_event=on_event, timeout=timeout, sync_first=sync_first)

    monkeypatch.setattr(sb, 'call', flaky_call)

    dest = sb.workdir / 'fetched.bin'
    part = blobs.part_path_for(dest, sha)

    # First attempt disconnects at 1024 bytes: .part stays intact and state is 'interrupted'
    with pytest.raises(calls.CallError) as exc:
        await blobs.fetch_blob(sha, dest, expected_size=len(payload), ref_table='artifact_versions', ref_id=vid, svc=sb)
    assert exc.value.code == 'interrupted'
    assert not dest.exists()
    assert part.is_file() and part.stat().st_size == 1024
    avail = blobs.availability_for('artifact_versions', vid, sha256=sha, local_exists=False, size=len(payload), svc=sb)
    assert avail['state'] == 'interrupted' and avail['progress'] == 1024 and avail['total'] == len(payload)

    # Second attempt resumes from offset=1024 and completes cleanly!
    got = await blobs.fetch_blob(sha, dest, expected_size=len(payload), ref_table='artifact_versions', ref_id=vid, svc=sb)
    assert got == len(payload)
    assert seen_offsets == [0, 1024]
    assert dest.read_bytes() == payload
    assert not part.exists()
    avail_done = blobs.availability_for('artifact_versions', vid, sha256=sha, local_exists=True, size=len(payload), svc=sb)
    assert avail_done['state'] == 'available_offline' and avail_done['progress'] == len(payload)


async def test_sha256_mismatch_deletes_corrupt_part_and_rejects(two, monkeypatch, tmp_path):  # noqa: F811
    a, b, sa, sb = two
    sa.workdir = tmp_path / 'a-work'
    sb.workdir = tmp_path / 'b-work'
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)

    good = b'expected authentic content' * 10
    sha = _sha(good)
    pid = _page(a, title='Corruptible')
    vid = _version(a, pid, 1, sha256=sha, size_bytes=len(good))
    # Write tampered bytes on sender under the valid sha256 row!
    _write_page_src(sa, pid, vid, b'TAMPERED authentic content' * 10)

    dest = sb.workdir / 'tampered.bin'
    part = blobs.part_path_for(dest, sha)

    with pytest.raises(calls.CallError) as exc:
        await blobs.fetch_blob(sha, dest, expected_size=len(good), svc=sb)
    assert exc.value.code == 'corrupt'
    assert not dest.exists()
    assert not part.exists()


# ---------------------------------------------------------------------------
# 4. Multi-peer fallback when made_on is offline + mirror priority


async def test_multi_peer_fallback_when_made_on_offline_and_mirror_ranking(tmp_path, template, monkeypatch):  # noqa: F811
    # 3 real DeviceSync instances: Origin A (desktop), Mirror M (server mirror=True), Laptop B (desktop)
    da, sa = _make_service(tmp_path, template, 'OriginA', 'user-a', mirror=False)
    dm, sm = _make_service(tmp_path, template, 'MirrorM', 'user-m', mirror=True)
    db, sb = _make_service(tmp_path, template, 'LaptopB', 'user-b', mirror=False)
    try:
        # Pair A <-> M, then M <-> B, and give B a loopback route to A so all 3 connect directly
        await _pair_any(sa, da.owner, sm, dm.owner)
        await _until(lambda: len(sa.channels) == 1 and len(sm.channels) == 1)
        await _pair_any(sm, dm.owner, sb, db.owner)
        await _until(lambda: len(sm.channels) == 2 and len(sb.channels) >= 1)
        a_id = sa.home.identity().id
        m_id = sm.home.identity().id
        b_settings = sb.home.settings()
        b_settings.setdefault('routes', {})[a_id] = [f'127.0.0.1:{sa.port}']
        sb.home.save_settings(b_settings)
        sb.sync_now()
        await _until(lambda: len(sb.channels) == 2 and len(sa.channels) == 2)

        # Origin A creates a synced ProducedFile
        data = b'video-frame-payload-' * 128
        sha = _sha(data)
        sid = _session(da)
        fid = _produced(da, session_id=sid, name='clip.mp4', sha256=sha, size_bytes=len(data), made_on=a_id)
        key_a, _ = _write_produced_copy(sa, da.owner, fid, 'clip.mp4', data)
        da.run('UPDATE produced_files SET stored=1, storage_key=? WHERE id=?', key_a, fid)

        # Wait for metadata to sync to both M and B
        await _until(lambda: dm.one('SELECT id FROM produced_files WHERE id=?', fid) is not None)
        await _until(lambda: db.one('SELECT id FROM produced_files WHERE id=?', fid) is not None)

        # Mirror M eagerly mirrors the synced ProducedFile (automatically via _after_apply or mirror_tick)
        await blobs.mirror_tick(sm)
        assert await _until(lambda: blobs.resolve_authorized_sha(sm, sha) is not None)

        # Ranking check when BOTH A (made_on) and M (mirror) are online: M comes FIRST!
        having = await blobs.peers_having(sb, sha, preferred=a_id)
        assert having[0] == m_id and a_id in having

        # Take Origin A OFFLINE!
        if a_id in sb.channels:
            await sb._close_channel(a_id, sb.channels[a_id])  # noqa: SLF001
        if a_id in sm.channels:
            await sm._close_channel(a_id, sm.channels[a_id])  # noqa: SLF001
        await sa.stop()

        # Pre-click availability on B still reports remote_online via Mirror M!
        row_b = SimpleNamespace(
            id=fid, owner_id=db.owner, name='clip.mp4', sha256=sha, size_bytes=len(data),
            made_on=a_id, stored=False, storage_key='', source='sandbox', path='', kind='video',
        )
        avail = blobs.produced_file_availability(row_b, svc=sb)
        assert avail['state'] == 'remote_online' and avail['device_id'] == m_id

        # Laptop B fetches via produced_fetcher even though made_on (A) is offline!
        monkeypatch.setattr(service_module, '_service', sb)
        dest_b = sb.workdir / 'downloaded-clip.mp4'
        fetcher = files.produced_fetcher(row_b, a_id)
        got = await fetcher(dest_b)
        assert got == len(data) and dest_b.read_bytes() == data
    finally:
        await asyncio.gather(sa.stop(), sm.stop(), sb.stop(), return_exceptions=True)


# ---------------------------------------------------------------------------
# 5. Eager <= 2 MiB auto-pull & thumbnail pull on non-mirror devices


async def test_eager_small_page_and_thumbnail_auto_pull_on_desktop(two, tmp_path):  # noqa: F811
    a, b, sa, sb = two
    sa.workdir = tmp_path / 'a-work'
    sb.workdir = tmp_path / 'b-work'
    sa.home.save_settings({'mirror': False, 'mirror_budget_mb': 10240})
    sb.home.save_settings({'mirror': False, 'mirror_budget_mb': 10240})
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)

    a_id = sa.home.identity().id
    # Small page (<= 2 MiB) -> should be eagerly pulled on B
    small_bytes = b'# Daily Brief\nAll systems green.'
    small_sha = _sha(small_bytes)
    p_small = _page(a, title='Small Brief', size_bytes=len(small_bytes))
    v_small = _version(a, p_small, 1, sha256=small_sha, size_bytes=len(small_bytes), made_on=a_id)
    a.run('UPDATE artifact_pages SET head_version_id=? WHERE id=?', v_small, p_small)
    _write_page_src(sa, p_small, v_small, small_bytes)

    # Large page (> 2 MiB) -> should NOT be eagerly pulled on non-mirror B
    large_size = blobs.EAGER_PAGE_MAX_BYTES + 1024
    large_bytes = b'L' * large_size
    large_sha = _sha(large_bytes)
    p_large = _page(a, title='Huge Report', size_bytes=large_size)
    v_large = _version(a, p_large, 1, sha256=large_sha, size_bytes=large_size, made_on=a_id)
    a.run('UPDATE artifact_pages SET head_version_id=? WHERE id=?', v_large, p_large)
    _write_page_src(sa, p_large, v_large, large_bytes)

    # ProducedFile with thumbnail -> thumbnail should be eagerly pulled on B, full file stays remote
    sid = _session(a)
    pf_bytes = b'M' * 4096
    pf_sha = _sha(pf_bytes)
    thumb_bytes = b'\xff\xd8\xff\xe0fake-jpeg-thumb'
    fid = _produced(a, session_id=sid, name='deck.pdf', sha256=pf_sha, size_bytes=len(pf_bytes), made_on=a_id)
    fk, _ = _write_produced_copy(sa, a.owner, fid, 'deck.pdf', pf_bytes)
    tk, _ = _write_produced_thumb(sa, a.owner, fid, thumb_bytes)
    a.run('UPDATE produced_files SET stored=1, storage_key=?, thumb_key=? WHERE id=?', fk, tk, fid)

    # Wait for metadata to sync to B
    await _until(lambda: b.one('SELECT id FROM artifact_versions WHERE id=?', v_small) is not None)
    await _until(lambda: b.one('SELECT id FROM artifact_versions WHERE id=?', v_large) is not None)
    await _until(lambda: b.one('SELECT id FROM produced_files WHERE id=?', fid) is not None)

    await blobs.mirror_tick(sb)

    small_dest = blobs._version_path(p_small, v_small, sb)  # noqa: SLF001
    large_dest = blobs._version_path(p_large, v_large, sb)  # noqa: SLF001
    assert small_dest.is_file() and small_dest.read_bytes() == small_bytes
    assert not large_dest.exists()

    b_pf = b.one('SELECT stored, thumb_key FROM produced_files WHERE id=?', fid)
    assert not b_pf['stored']  # full binary stays lazy on non-mirror desktop
    assert b_pf['thumb_key']
    b_thumb = blobs._resolve_under(blobs._produced_root(sb), b_pf['thumb_key'])  # noqa: SLF001
    assert b_thumb is not None and b_thumb.read_bytes() == thumb_bytes


# ---------------------------------------------------------------------------
# 6. Mirror LRU eviction respecting pinned_offline & deprioritizing sole-holder


async def test_mirror_lru_eviction_respects_pinned_offline_and_sole_holder_without_tombstones(tmp_path, template):  # noqa: F811
    dm, sm = _make_service(tmp_path, template, 'Mirror', 'user-m', mirror=True)
    try:
        sm.home.save_group({'id': 'grp-1', 'owner': 'user-m', 'joined_at': int(time.time())})
        sm.engine = dm.engine
        me = sm.home.identity().id
        other = 'peer-laptop'
        sid = _session(dm)

        # Create 4 blobs of 1000 bytes each (total = 4000 bytes), budget = 2500 bytes -> must evict 2
        def add_pf(name: str, byte_val: bytes, made_on: str, last_used: float, pinned: bool = False):
            data = byte_val * 1000
            sha = _sha(data)
            fid = _produced(dm, session_id=sid, name=name, sha256=sha, size_bytes=len(data), made_on=made_on)
            key, path = _write_produced_copy(sm, dm.owner, fid, name, data)
            dm.run('UPDATE produced_files SET stored=1, storage_key=? WHERE id=?', key, fid)
            blobs.record_local_blob(sha, len(data), state='ready', kind='other',
                                    ref_table='produced_files', ref_id=fid, pinned_offline=pinned, svc=sm)
            dm.run('UPDATE syncblobs SET last_used=? WHERE sha256=?', last_used, sha)
            return fid, sha, path

        # 1. Oldest, PINNED -> must NEVER be evicted
        f_pinned, _, p_pinned = add_pf('pinned.bin', b'1', other, last_used=10.0, pinned=True)
        # 2. Second oldest, made on THIS device (sole holder) -> deprioritized!
        f_sole, _, p_sole = add_pf('sole.bin', b'2', me, last_used=20.0, pinned=False)
        # 3. Third oldest, unpinned, made elsewhere -> evicted FIRST!
        f_old_remote, _, p_old_remote = add_pf('old-remote.bin', b'3', other, last_used=30.0, pinned=False)
        # 4. Newest, unpinned, made elsewhere -> evicted SECOND (before sole-holder)!
        f_new_remote, _, p_new_remote = add_pf('new-remote.bin', b'4', other, last_used=40.0, pinned=False)

        # Capture baseline so we can verify eviction emits ZERO sync tombstones
        dm.engine.capture()

        evicted = blobs.evict_to_budget(sm, budget_bytes=2500)
        assert evicted == 2
        # Pinned and sole-holder survive; both remote unpinned copies were evicted
        assert p_pinned.is_file()
        assert p_sole.is_file()
        assert not p_old_remote.exists()
        assert not p_new_remote.exists()

        # DB rows still exist and ZERO sync tombstones (or entries) were emitted!
        for fid in (f_pinned, f_sole, f_old_remote, f_new_remote):
            assert dm.one('SELECT id FROM produced_files WHERE id=?', fid) is not None
        assert not dm.one('SELECT stored FROM produced_files WHERE id=?', f_old_remote)['stored']
        assert dm.engine.capture() == []
    finally:
        await sm.stop()


# ---------------------------------------------------------------------------
# 7. Lazy ArtifactPage fetch (read_source_async, page_source, _frame_response, restore)


async def test_lazy_artifact_page_fetch_and_version_metadata_and_pin_endpoints(two, monkeypatch, tmp_path):  # noqa: F811
    from odbms import DBMS

    from cognitrix.api.routes import artifact_pages as page_routes
    from cognitrix.api.routes import produced_files as pf_routes
    from cognitrix.artifact_pages import store
    from cognitrix.common.security import AuthContext
    from cognitrix.config import settings
    from cognitrix.models import User

    a, b, sa, sb = two
    sa.workdir = tmp_path / 'a-work'
    sb.workdir = tmp_path / 'b-work'
    sa.home.save_settings({'mirror': False, 'mirror_budget_mb': 10240})
    sb.home.save_settings({'mirror': False, 'mirror_budget_mb': 10240})
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)

    a_id = sa.home.identity().id
    # Publish a large (> 2 MiB) 2-version page on A so B doesn't eagerly pull it
    v1_text = '# Version One\n' + ('A' * (blobs.EAGER_PAGE_MAX_BYTES + 200))
    v2_text = '# Version Two\n' + ('B' * (blobs.EAGER_PAGE_MAX_BYTES + 200))
    v1_bytes, v2_bytes = v1_text.encode('utf-8'), v2_text.encode('utf-8')
    pid = _page(a, title='Synced Big Doc', version=2, size_bytes=len(v2_bytes))
    v1 = _version(a, pid, 1, sha256=_sha(v1_bytes), size_bytes=len(v1_bytes), made_on=a_id, created='2026-12-26 10:00:00')
    v2 = _version(a, pid, 2, sha256=_sha(v2_bytes), size_bytes=len(v2_bytes), parent_version_id=v1, made_on=a_id,
                  created='2026-12-26 10:05:00')
    a.run('UPDATE artifact_pages SET head_version_id=? WHERE id=?', v2, pid)
    _write_page_src(sa, pid, v1, v1_bytes)
    _write_page_src(sa, pid, v2, v2_bytes)

    # Also sync a ProducedFile for pin-offline route testing
    sid = _session(a)
    pf_bytes = b'pdf-content-here'
    pf_sha = _sha(pf_bytes)
    fid = _produced(a, session_id=sid, name='brief.pdf', sha256=pf_sha, size_bytes=len(pf_bytes), made_on=a_id)
    fk, _ = _write_produced_copy(sa, a.owner, fid, 'brief.pdf', pf_bytes)
    a.run('UPDATE produced_files SET stored=1, storage_key=? WHERE id=?', fk, fid)

    # Wait for metadata to sync to B
    await _until(lambda: b.one('SELECT head_version_id FROM artifact_pages WHERE id=?', pid) is not None
                 and b.one('SELECT head_version_id FROM artifact_pages WHERE id=?', pid)['head_version_id'] == v2)
    await _until(lambda: b.one('SELECT id FROM produced_files WHERE id=?', fid) is not None)

    # Point odbms and workdir at B so API routes operate on B!
    await DBMS.initialize_async('sqlite', database=str(b.path))
    monkeypatch.setattr(settings, 'workdir', sb.workdir)
    monkeypatch.setattr(service_module, '_service', sb)

    b.run("UPDATE users SET password=? WHERE id=?", 'x' * 20, b.owner)
    user_b = await User.get(b.owner)
    ctx_b = AuthContext(user=user_b)

    # Verify version metadata & pre-click availability BEFORE lazy fetch
    page_info = await page_routes.get_page(pid, ctx=ctx_b)
    assert page_info['availability']['state'] == 'remote_online'
    assert page_info['pinned_offline'] is False
    by_num = {v['number']: v for v in page_info['versions']}
    assert by_num[2]['id'] == v2 and by_num[2]['parent_version_id'] == v1
    assert by_num[2]['made_on'] == a_id and by_num[2]['made_on_name'] == 'Laptop'

    # Local file does not exist yet on B
    assert not store.version_source_path(pid, v2).exists()

    # page_source lazily fetches v2!
    src_resp = await page_routes.page_source(pid, None, ctx_b)
    assert src_resp['source'] == v2_text
    assert store.version_source_path(pid, v2).is_file()

    # _frame_response lazily fetches v1!
    assert not store.version_source_path(pid, v1).exists()
    page_obj = await store.get_page(pid)
    frame_resp = await page_routes._frame_response(page_obj, 1)  # noqa: SLF001
    assert frame_resp.status_code == 200
    assert store.version_source_path(pid, v1).is_file()

    # Delete v1 locally, then restore(1) lazily fetches v1 again and publishes v3!
    store.version_source_path(pid, v1).unlink()
    restored = await store.restore(page_obj, 1, b.owner)
    assert restored.version == 3 and store.read_source(restored) == v1_text

    # Pin / unpin ArtifactPage via API
    pinned_res = await page_routes.pin_offline(pid, page_routes.PinOfflineBody(pinned=True), ctx=ctx_b)
    assert pinned_res['ok'] and pinned_res['pinned_offline'] is True
    assert pinned_res['availability']['pinned_offline'] is True
    unpinned_res = await page_routes.pin_offline(pid, page_routes.PinOfflineBody(pinned=False), ctx=ctx_b)
    assert unpinned_res['pinned_offline'] is False

    # Pin / unpin ProducedFile via API & check availability in _details
    pf_info = await pf_routes.get_file(fid, fetch=False, ctx=ctx_b)
    assert pf_info['availability']['state'] == 'remote_online'
    assert pf_info['pinned_offline'] is False
    pf_pin = await pf_routes.pin_offline(fid, pf_routes.PinOfflineBody(pinned=True), ctx=ctx_b)
    assert pf_pin['ok'] and pf_pin['pinned_offline'] is True
    pf_after = await pf_routes.get_file(fid, fetch=False, ctx=ctx_b)
    assert pf_after['pinned_offline'] is True


# ---------------------------------------------------------------------------
# 8. Mirror settings API (GET /devices & PATCH /devices/this)


async def test_mirror_settings_api_defaults_persistence_and_live_advertising(two, monkeypatch):  # noqa: F811
    from cognitrix.api.routes import devices as device_routes
    from cognitrix.common.security import AuthContext

    a, b, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)

    # Role defaults: server -> mirror True, desktop -> mirror False
    monkeypatch.setenv('COGNITRIX_DEVICE_ROLE', 'server')
    assert sa.mirror_enabled() is True and sa.mirror_budget_mb() == 10240
    monkeypatch.setenv('COGNITRIX_DEVICE_ROLE', 'desktop')
    assert sa.mirror_enabled() is False

    monkeypatch.setattr(service_module, '_service', sa)
    ctx_a = AuthContext(user=SimpleNamespace(id=a.owner))

    # PATCH /devices/this enables mirror & updates budget, persisted in home.settings()
    updated = await device_routes.update_this(
        device_routes.ThisBody(mirror=True, mirror_budget_mb=2048),
        ctx=ctx_a,
    )
    assert updated['this']['mirror'] is True
    assert updated['this']['mirror_budget_mb'] == 2048
    assert sa.home.settings()['mirror'] is True
    assert sa.home.settings()['mirror_budget_mb'] == 2048

    # Live peer_meta updates peer B's view of A's mirror flag!
    a_id = sa.home.identity().id
    await _until(lambda: sb.is_peer_mirror(a_id) is True)
    b_status = await sb.status(b.owner)
    peer_a_entry = next(d for d in b_status['devices'] if d['id'] == a_id)
    assert peer_a_entry['mirror'] is True and peer_a_entry['supports_blobs'] is True

    # Out-of-range mirror_budget_mb rejected by update_this
    with pytest.raises(service_module.DeviceError):
        await sa.update_this(a.owner, mirror_budget_mb=128)
    with pytest.raises(service_module.DeviceError):
        await sa.update_this(a.owner, mirror_budget_mb=2_000_000)


# ---------------------------------------------------------------------------
# 9. ProducedFile sha256 population, quota protection for pinned_offline, & web sync notify


async def test_produced_file_sha256_quota_pin_protection_and_task_sync_notify(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.computer.paired import relay
    from cognitrix.config import _ensure_schema, settings
    from cognitrix.produced_files import service as pf_service
    from cognitrix.produced_files import storage
    from cognitrix.produced_files.models import ProducedFile

    db_file = str(tmp_path / 'pf.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()
    monkeypatch.setattr(settings, 'workdir', tmp_path / 'work')
    monkeypatch.setattr(storage, 'quota_bytes', lambda: 1500)
    monkeypatch.setattr(service_module, '_service', None)

    notified = []

    async def fake_relay_send(op_name, payload, *, timeout=30.0):
        notified.append((op_name, payload))
        return {'ok': True}

    monkeypatch.setattr(relay, 'send', fake_relay_send)

    # Store first file (1000 bytes) for a task deliverable -> populates sha256 + notifies web sync!
    data1 = b'1' * 1000
    r1 = ProducedFile(owner_id='u1', task_id='t1', name='one.bin', source='server',
                      mime_type='application/octet-stream', kind='other', shared=True, shown=True,
                      created='2026-12-26 10:00:00')
    await r1.save()

    async def write1(dest: Path) -> int:
        dest.write_bytes(data1)
        return len(data1)

    await pf_service._store_from(r1, write1)  # noqa: SLF001
    assert r1.sha256 == _sha(data1)
    assert notified and notified[-1][0] == 'sync_notify'

    # Pin r1 offline so _keep_within_quota protects it!
    blobs.set_pinned('produced_files', str(r1.id), True, sha256=r1.sha256, size=len(data1))

    # Store second file (1000 bytes) -> total 2000 > quota 1500, but r1 is pinned so r1 stays stored!
    data2 = b'2' * 1000
    r2 = ProducedFile(owner_id='u1', session_id='s1', name='two.bin', source='server',
                      mime_type='application/octet-stream', kind='other', shared=True, shown=True,
                      created='2026-12-26 10:01:00')
    await r2.save()

    async def write2(dest: Path) -> int:
        dest.write_bytes(data2)
        return len(data2)

    await pf_service._store_from(r2, write2)  # noqa: SLF001
    r1_after = await ProducedFile.get(str(r1.id))
    r2_after = await ProducedFile.get(str(r2.id))
    assert r1_after.stored is True and r2_after.stored is True
    assert r2_after.sha256 == _sha(data2)

    # Unpaired single-device install omits availability rather than showing false remote_offline.
    from cognitrix.api.routes import produced_files as pf_routes

    assert blobs.produced_file_availability(r1_after) is None
    assert 'availability' not in pf_routes._details(r1_after)  # noqa: SLF001

    # Syncpins isolation: User B unpinning a shared-SHA file does not clear User A's pin.
    blobs.set_pinned('produced_files', str(r1.id), True, sha256=r1.sha256, owner_id='u1')
    blobs.set_pinned('produced_files', 'other-file', True, sha256=r1.sha256, owner_id='u2')
    blobs.set_pinned('produced_files', 'other-file', False, sha256=r1.sha256, owner_id='u2')
    assert blobs.is_pinned(sha256=r1.sha256, ref_table='produced_files', ref_id=str(r1.id), owner_id='u1') is True


# ---------------------------------------------------------------------------
# 10. PR #380 audit regression tests (C4 e2e, C6, W4, W5, W6, W8, W9, W10, S3)


async def test_c4_produced_file_local_path_resumes_part_and_keeps_thumb(two, monkeypatch, tmp_path):  # noqa: F811
    from odbms import DBMS

    from cognitrix.config import settings
    from cognitrix.produced_files import service as pf_service
    from cognitrix.produced_files import storage
    from cognitrix.produced_files.models import ProducedFile
    from cognitrix.produced_files.sources import SourceError

    a, b, sa, sb = two
    sa.workdir = tmp_path / 'a-work'
    sb.workdir = tmp_path / 'b-work'
    monkeypatch.setattr(blobs, 'schedule_mirror', lambda _svc: None)
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)

    monkeypatch.setattr(blobs, 'BLOB_CHUNK', 512)
    payload = os.urandom(2048)
    sha = _sha(payload)
    a_id = sa.home.identity().id
    sid = _session(a)
    fid = _produced(a, session_id=sid, name='movie.bin', sha256=sha, size_bytes=len(payload), made_on=a_id)
    fk, _ = _write_produced_copy(sa, a.owner, fid, 'movie.bin', payload)
    a.run('UPDATE produced_files SET stored=1, storage_key=? WHERE id=?', fk, fid)

    await _until(lambda: b.one('SELECT id FROM produced_files WHERE id=?', fid) is not None)

    await DBMS.initialize_async('sqlite', database=str(b.path))
    monkeypatch.setattr(settings, 'workdir', sb.workdir)
    monkeypatch.setattr(service_module, '_service', sb)

    # Plant an eager thumbnail on B before attempting download
    tk, thumb_path = _write_produced_thumb(sb, b.owner, fid, b'\xff\xd8eager-thumb')
    b.run('UPDATE produced_files SET thumb_key=? WHERE id=?', tk, fid)

    orig_call = sb.call
    seen_offsets: list[int] = []
    drop_once = True

    async def flaky_call(device_id, op_name, args=None, *, on_event=None, timeout=30.0, sync_first=False):
        nonlocal drop_once
        if op_name == 'blob_get':
            seen_offsets.append(int((args or {}).get('offset', 0)))
            if drop_once:
                drop_once = False
                chunks = 0

                async def cut(ev):
                    nonlocal chunks
                    await on_event(ev)
                    chunks += 1
                    if chunks >= 2:
                        raise calls.CallError('interrupted', 'Drop mid-transfer')

                return await orig_call(device_id, op_name, args, on_event=cut, timeout=timeout)
        return await orig_call(device_id, op_name, args, on_event=on_event, timeout=timeout, sync_first=sync_first)

    monkeypatch.setattr(sb, 'call', flaky_call)

    row_b = await ProducedFile.get(fid)
    dest = storage.resolve(f'{storage.folder_key(row_b.owner_id, fid)}/file/movie.bin')
    part = blobs.part_path_for(dest, sha)

    # First local_path interrupts at 1024 bytes: .part and thumb.jpg MUST be preserved!
    with pytest.raises(SourceError):
        await pf_service.local_path(row_b)
    assert part.is_file() and part.stat().st_size == 1024
    assert thumb_path.is_file()

    # Second local_path resumes from offset=1024 and finishes cleanly!
    got_path = await pf_service.local_path(row_b)
    assert got_path.is_file() and got_path.read_bytes() == payload
    assert seen_offsets == [0, 1024]
    assert not part.exists()
    assert thumb_path.is_file()


async def test_c6_evict_to_budget_excludes_sole_holders_including_empty_made_on_and_chat_images(tmp_path, template):  # noqa: F811
    dm, sm = _make_service(tmp_path, template, 'Mirror', 'user-m', mirror=True)
    try:
        sm.home.save_group({'id': 'grp-1', 'owner': 'user-m', 'joined_at': int(time.time())})
        sm.engine = dm.engine
        me = sm.home.identity().id
        other = 'peer-laptop'
        sid = _session(dm)

        # 1. ProducedFile with made_on == me (sole holder)
        d_me = b'A' * 1000
        sha_me = _sha(d_me)
        f_me = _produced(dm, session_id=sid, name='mine.bin', sha256=sha_me, size_bytes=1000, made_on=me)
        k_me, p_me = _write_produced_copy(sm, dm.owner, f_me, 'mine.bin', d_me)
        dm.run('UPDATE produced_files SET stored=1, storage_key=? WHERE id=?', k_me, f_me)
        blobs.record_local_blob(sha_me, 1000, state='ready', ref_table='produced_files', ref_id=f_me, svc=sm)

        # 2. ProducedFile with empty made_on (sole holder)
        d_empty = b'B' * 1000
        sha_empty = _sha(d_empty)
        f_empty = _produced(dm, session_id=sid, name='untagged.bin', sha256=sha_empty, size_bytes=1000, made_on='')
        k_empty, p_empty = _write_produced_copy(sm, dm.owner, f_empty, 'untagged.bin', d_empty)
        dm.run('UPDATE produced_files SET stored=1, storage_key=? WHERE id=?', k_empty, f_empty)
        blobs.record_local_blob(sha_empty, 1000, state='ready', ref_table='produced_files', ref_id=f_empty, svc=sm)

        # 3. ArtifactVersion with made_on == me (sole holder)
        d_ver = b'C' * 1000
        sha_ver = _sha(d_ver)
        pid = _page(dm, title='Mine')
        vid = _version(dm, pid, 1, sha256=sha_ver, size_bytes=1000, made_on=me)
        p_ver = _write_page_src(sm, pid, vid, d_ver)
        blobs.record_local_blob(sha_ver, 1000, state='ready', ref_table='artifact_versions', ref_id=vid, svc=sm)

        # 4. Local chat image artifact (no made_on -> treated as sole holder unless peer confirmed)
        d_img = b'D' * 1000
        sha_img = _sha(d_img)
        aid = str(uuid.uuid4())
        img_key = f'{sid}/{aid}.png'
        dm.run(
            'INSERT INTO artifacts (id, session_id, user_id, storage_key, mime_type, size_bytes) VALUES (?, ?, ?, ?, ?, ?)',
            aid, sid, dm.owner, img_key, 'image/png', 1000,
        )
        p_img = blobs._resolve_under(blobs._images_root(sm), img_key)  # noqa: SLF001
        p_img.parent.mkdir(parents=True, exist_ok=True)
        p_img.write_bytes(d_img)
        blobs.record_local_blob(sha_img, 1000, state='ready', ref_table='artifacts', ref_id=aid, svc=sm)

        # 5. Remote ProducedFile copy (made_on == other -> ONLY eligible candidate without peer confirmation)
        d_rem = b'E' * 1000
        sha_rem = _sha(d_rem)
        f_rem = _produced(dm, session_id=sid, name='remote.bin', sha256=sha_rem, size_bytes=1000, made_on=other)
        k_rem, p_rem = _write_produced_copy(sm, dm.owner, f_rem, 'remote.bin', d_rem)
        dm.run('UPDATE produced_files SET stored=1, storage_key=? WHERE id=?', k_rem, f_rem)
        blobs.record_local_blob(sha_rem, 1000, state='ready', ref_table='produced_files', ref_id=f_rem, svc=sm)

        # Budget is 100 bytes (way smaller than 5000 bytes), yet ONLY remote copy is evicted!
        evicted = blobs.evict_to_budget(sm, budget_bytes=100)
        assert evicted == 1
        assert not p_rem.exists()
        assert p_me.is_file() and p_empty.is_file() and p_ver.is_file() and p_img.is_file()

        # Once a peer is confirmed to hold sha_img and sha_me, those two CAN be evicted to meet budget.
        evicted2 = blobs.evict_to_budget(sm, budget_bytes=100, peer_confirmed_shas={sha_img, sha_me})
        assert evicted2 == 2
        assert not p_img.exists() and not p_me.exists()
        assert p_empty.is_file() and p_ver.is_file()
    finally:
        await sm.stop()


async def test_w4_legacy_fallback_only_on_missing_and_cleans_orphaned_part(two, monkeypatch, tmp_path):  # noqa: F811
    a, b, sa, sb = two
    sa.workdir = tmp_path / 'a-work'
    sb.workdir = tmp_path / 'b-work'
    monkeypatch.setattr(blobs, 'schedule_mirror', lambda _svc: None)
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    monkeypatch.setattr(service_module, '_service', sb)

    a_id = sa.home.identity().id
    data = b'page-version-bytes-w4'
    sha = _sha(data)
    pid = _page(a, title='Fallback Test')
    vid = _version(a, pid, 1, sha256=sha, size_bytes=len(data), made_on=a_id)
    _write_page_src(sa, pid, vid, data)
    await _until(lambda: b.one('SELECT id FROM artifact_versions WHERE id=?', vid) is not None)

    legacy_calls = []
    orig_legacy = files.fetch_page_version_legacy

    async def spy_legacy(*args, **kwargs):
        legacy_calls.append((args, kwargs))
        return await orig_legacy(*args, **kwargs)

    monkeypatch.setattr(files, 'fetch_page_version_legacy', spy_legacy)

    page_obj = SimpleNamespace(id=pid)
    ver_obj = SimpleNamespace(id=vid, page_id=pid, number=1, sha256=sha, size_bytes=len(data), made_on=a_id)
    dest = sb.workdir / 'w4-page.src'

    # 1. interrupted, timeout, refused MUST NOT fall back to legacy RPC
    for code in ('interrupted', 'timeout', 'refused'):
        async def fail_fetch(*_args, _code=code, **_kwargs):
            raise calls.CallError(_code, f'simulated {_code}')

        monkeypatch.setattr(blobs, 'fetch_blob', fail_fetch)
        ok = await files.fetch_page_version(page_obj, ver_obj, dest=dest, svc=sb)
        assert ok is False
        assert legacy_calls == []

    # 2. missing DOES fall back to legacy RPC and cleans up orphaned .part + _TRANSFERS
    part = blobs.part_path_for(dest, sha)
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b'stale-part')
    blobs._set_transfer(sha, state='interrupted', progress=10, total=len(data), device_id=a_id, device_name='A',
                        ref_table='artifact_versions', ref_id=vid, svc_id=id(sb))  # noqa: SLF001

    async def missing_fetch(*_args, **_kwargs):
        raise calls.CallError('missing', 'No blobs-v1 peer has it')

    monkeypatch.setattr(blobs, 'fetch_blob', missing_fetch)
    ok = await files.fetch_page_version(page_obj, ver_obj, dest=dest, svc=sb)
    assert ok is True
    assert len(legacy_calls) == 1
    assert dest.read_bytes() == data
    assert not part.exists()
    assert sha not in blobs._TRANSFERS  # noqa: SLF001
    assert ('artifact_versions', vid) not in blobs._REF_TRANSFERS  # noqa: SLF001

    # 3. produced_fetcher does NOT fall back to legacy RPC on interrupted/timeout/refused
    from cognitrix.produced_files.sources import SourceError

    rec_calls = []

    async def spy_receive(*args, **kwargs):
        rec_calls.append(args)
        return 0

    monkeypatch.setattr(files, '_receive', spy_receive)
    row = SimpleNamespace(id='pf-w4', name='clip.mp4', sha256=sha, size_bytes=len(data), kind='video')
    for code in ('interrupted', 'timeout', 'refused'):
        async def fail_pf(*_args, _code=code, **_kwargs):
            raise calls.CallError(_code, f'simulated {_code}')

        monkeypatch.setattr(blobs, 'fetch_blob', fail_pf)
        with pytest.raises(SourceError):
            await files.produced_fetcher(row, a_id)(sb.workdir / 'pf-w4.bin')
        assert rec_calls == []


async def test_w5_evict_to_budget_rechecks_pin_in_immediate_tx_preventing_toctou(tmp_path, template, monkeypatch):  # noqa: F811
    dm, sm = _make_service(tmp_path, template, 'Mirror', 'user-m', mirror=True)
    try:
        sm.home.save_group({'id': 'grp-1', 'owner': 'user-m', 'joined_at': int(time.time())})
        sm.engine = dm.engine
        other = 'peer-laptop'
        sid = _session(dm)

        data = b'R' * 1000
        sha = _sha(data)
        fid = _produced(dm, session_id=sid, name='raced.bin', sha256=sha, size_bytes=1000, made_on=other)
        key, path = _write_produced_copy(sm, dm.owner, fid, 'raced.bin', data)
        dm.run('UPDATE produced_files SET stored=1, storage_key=? WHERE id=?', key, fid)
        blobs.record_local_blob(sha, 1000, state='ready', ref_table='produced_files', ref_id=fid, svc=sm)

        # Simulate concurrent set_pinned arriving AFTER initial scan, right before candidate eviction.
        pinned_mid_flight = False
        orig_resolve = blobs._resolve_under  # noqa: SLF001

        def race_during_scan(base, k):
            nonlocal pinned_mid_flight
            res = orig_resolve(base, k)
            if not pinned_mid_flight and k == key:
                pinned_mid_flight = True
                # Real concurrent set_pinned call during evict_to_budget's scan phase!
                blobs.set_pinned('produced_files', fid, True, sha256=sha, size=1000, owner_id=dm.owner, svc=sm)
            return res

        monkeypatch.setattr(blobs, '_resolve_under', race_during_scan)
        evicted = blobs.evict_to_budget(sm, budget_bytes=100)
        assert pinned_mid_flight is True
        assert evicted == 0
        assert path.is_file()
        assert dm.one('SELECT stored FROM produced_files WHERE id=?', fid)['stored'] == 1
        sb_row = dm.one('SELECT state, pinned_offline FROM syncblobs WHERE sha256=?', sha)
        assert sb_row['pinned_offline'] == 1 and sb_row['state'] == 'ready'
    finally:
        await sm.stop()


async def test_w6_row_syncs_on_and_availability_batches_reuse_connection(tmp_path, template, monkeypatch):  # noqa: F811
    dm, sm = _make_service(tmp_path, template, 'Server', 'user-m', mirror=False)
    try:
        sm.home.save_group({'id': 'grp-1', 'owner': 'user-m', 'joined_at': int(time.time())})
        sm.engine = dm.engine
        sid = _session(dm)
        incog_sid = _session(dm, incognito=1)

        pfs = []
        pages = []
        for i in range(10):
            fid = _produced(dm, session_id=sid, name=f'f{i}.bin', made_on='peer-1', stored=0)
            pfs.append(SimpleNamespace(
                id=fid, owner_id=dm.owner, name=f'f{i}.bin', sha256='', size_bytes=10,
                made_on='peer-1', stored=False, storage_key='', source='sandbox', path='',
            ))
            pid = _page(dm, session_id=sid, title=f'Page {i}')
            vid = _version(dm, pid, 1, sha256='', size_bytes=10, made_on='peer-1')
            dm.run('UPDATE artifact_pages SET head_version_id=? WHERE id=?', vid, pid)
            pages.append(SimpleNamespace(id=pid, owner_id=dm.owner, head_version_id=vid, version=1, size_bytes=10))
        incog_fid = _produced(dm, session_id=incog_sid, name='secret.bin')

        # 1. row_syncs_on matches row_syncs and opens ZERO new connections on Engine._conn
        conn_opens = 0
        orig_conn = dm.engine._conn  # noqa: SLF001

        def count_conn():
            nonlocal conn_opens
            conn_opens += 1
            return orig_conn()

        monkeypatch.setattr(dm.engine, '_conn', count_conn)
        with blobs._open_db(sm) as conn:  # noqa: SLF001
            tables = blobs._tables(conn)  # noqa: SLF001
            for pf in pfs:
                assert dm.engine.row_syncs_on(conn, 'produced_files', pf.id, tables=tables, single=True) is True
            assert dm.engine.row_syncs_on(conn, 'produced_files', incog_fid, tables=tables, single=True) is False
        assert conn_opens == 0

        # 2. Availability batches and mirror collectors open ZERO extra Engine._conn connections
        pf_avails = blobs.produced_files_availability_batch(pfs, svc=sm)
        page_avails = blobs.pages_availability_batch(pages, svc=sm)
        assert len(pf_avails) == 10 and all(v['state'] == 'remote_offline' for v in pf_avails.values())
        assert len(page_avails) == 10 and all(v['state'] == 'remote_offline' for v in page_avails.values())
        assert conn_opens == 0

        # 3. row_syncs still delegates to row_syncs_on and works standalone
        assert dm.engine.row_syncs('produced_files', pfs[0].id) is True
        assert dm.engine.row_syncs('produced_files', incog_fid) is False
        assert conn_opens == 2
    finally:
        await sm.stop()


async def test_w8_bad_range_retries_from_zero_with_oversized_stale_part(two, monkeypatch, tmp_path):  # noqa: F811
    a, b, sa, sb = two
    sa.workdir = tmp_path / 'a-work'
    sb.workdir = tmp_path / 'b-work'
    monkeypatch.setattr(blobs, 'schedule_mirror', lambda _svc: None)
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)

    payload = b'exact-blob-content-100' * 10
    sha = _sha(payload)
    pid = _page(a, title='BadRange')
    vid = _version(a, pid, 1, sha256=sha, size_bytes=len(payload))
    _write_page_src(sa, pid, vid, payload)

    dest = sb.workdir / 'recovered.bin'
    part = blobs.part_path_for(dest, sha)
    part.parent.mkdir(parents=True, exist_ok=True)
    # Plant a stale .part LARGER than the actual blob, and pass expected_size=0 so peer returns bad_range!
    part.write_bytes(b'X' * (len(payload) + 500))

    seen_offsets: list[int] = []
    orig_call = sb.call

    async def spy_call(device_id, op_name, args=None, **kwargs):
        if op_name == 'blob_get':
            seen_offsets.append(int((args or {}).get('offset', 0)))
        return await orig_call(device_id, op_name, args, **kwargs)

    monkeypatch.setattr(sb, 'call', spy_call)

    got = await blobs.fetch_blob(sha, dest, expected_size=0, svc=sb)
    assert got == len(payload)
    assert seen_offsets == [len(payload) + 500, 0]
    assert dest.read_bytes() == payload
    assert not part.exists()


async def test_w9_unstored_local_sandbox_and_pc_files_not_reported_available_offline(tmp_path, template, monkeypatch):  # noqa: F811
    from cognitrix.common import sandbox_work

    dm, sm = _make_service(tmp_path, template, 'Desktop', 'user-m', mirror=False)
    try:
        sm.home.save_group({'id': 'grp-1', 'owner': 'user-m', 'joined_at': int(time.time())})
        sm.engine = dm.engine
        me = sm.home.identity().id

        sandbox_evicted = SimpleNamespace(
            id='pf-sb', owner_id=dm.owner, sha256='', size_bytes=50, made_on=me,
            stored=False, storage_key='', source='sandbox', path='/home/agent/out.csv',
        )
        pc_evicted = SimpleNamespace(
            id='pf-pc', owner_id=dm.owner, sha256='', size_bytes=50, made_on=me,
            stored=False, storage_key='', source='pc', path='C:/Users/me/out.csv',
        )
        host_file = tmp_path / 'real-server-file.txt'
        host_file.write_text('hello')
        server_present = SimpleNamespace(
            id='pf-srv', owner_id=dm.owner, sha256='', size_bytes=5, made_on=me,
            stored=False, storage_key='', source='server', path=str(host_file),
        )

        # Neither unstored sandbox nor unstored PC files are reported available_offline.
        monkeypatch.setattr(sandbox_work, 'sandbox_available', lambda: False)
        assert blobs.produced_file_availability(sandbox_evicted, svc=sm)['state'] == 'remote_offline'
        monkeypatch.setattr(sandbox_work, 'sandbox_available', lambda: True)
        assert blobs.produced_file_availability(sandbox_evicted, svc=sm)['state'] == 'remote_online'
        assert blobs.produced_file_availability(pc_evicted, svc=sm)['state'] == 'remote_offline'
        assert blobs.produced_file_availability(server_present, svc=sm)['state'] == 'available_offline'
    finally:
        await sm.stop()


async def test_w10_transfers_ttl_cap_and_cancel_mirror_cleanup(tmp_path, template, monkeypatch):  # noqa: F811
    dm, sm = _make_service(tmp_path, template, 'Desktop', 'user-m', mirror=False)
    try:
        sm.home.save_group({'id': 'grp-1', 'owner': 'user-m', 'joined_at': int(time.time())})
        sm.engine = dm.engine

        # 1. TTL expiry hides and prunes stale transfer entries
        stale_sha = '1' * 64
        blobs._set_transfer(stale_sha, state='interrupted', progress=50, total=100, device_id='p1', device_name='P',
                            ref_table='produced_files', ref_id='f-stale', svc_id=id(sm))  # noqa: SLF001
        blobs._TRANSFERS[stale_sha]['updated_at'] = time.monotonic() - (blobs.TRANSFER_TTL_S + 10)  # noqa: SLF001
        assert blobs._get_transfer(stale_sha, 'produced_files', 'f-stale') is None  # noqa: SLF001
        assert stale_sha not in blobs._TRANSFERS  # noqa: SLF001
        assert ('produced_files', 'f-stale') not in blobs._REF_TRANSFERS  # noqa: SLF001

        # 2. Max-size cap bounds _TRANSFERS and _REF_TRANSFERS
        monkeypatch.setattr(blobs, 'MAX_TRANSFERS', 5)
        for i in range(10):
            s = f'{i:064x}'
            blobs._set_transfer(s, state='interrupted', progress=1, total=10, device_id='p1', device_name='P',
                                ref_table='produced_files', ref_id=f'f-{i}', svc_id=id(sm))  # noqa: SLF001
        assert len(blobs._TRANSFERS) <= 5  # noqa: SLF001
        assert len(blobs._REF_TRANSFERS) <= 5  # noqa: SLF001

        # 3. cancel_mirror clears transfer entries owned by svc
        await blobs.cancel_mirror(sm)
        assert not [s for s, info in blobs._TRANSFERS.items() if info.get('svc_id') == id(sm)]  # noqa: SLF001
    finally:
        await sm.stop()


def test_s3_flush_enospc_still_closes_handle():
    import errno

    class FakeHandle:
        def __init__(self):
            self.closed = False
            self.close_calls = 0

        def flush(self):
            raise OSError(errno.ENOSPC, 'No space left on device')

        def close(self):
            self.close_calls += 1
            self.closed = True

    h = FakeHandle()
    blobs._flush_and_close_quietly(h)  # noqa: SLF001
    assert h.closed is True and h.close_calls == 1


async def test_availability_async_discovers_blob_cached_on_ordinary_non_mirror_peer(tmp_path, template):  # noqa: F811
    # 3 real non-mirror devices: OriginA, CacheC (ordinary peer), LaptopB
    da, sa = _make_service(tmp_path, template, 'OriginA', 'user-a', mirror=False)
    dc, sc = _make_service(tmp_path, template, 'CacheC', 'user-c', mirror=False)
    db, sb = _make_service(tmp_path, template, 'LaptopB', 'user-b', mirror=False)
    try:
        await _pair_any(sa, da.owner, sc, dc.owner)
        await _until(lambda: len(sa.channels) == 1 and len(sc.channels) == 1)
        await _pair_any(sc, dc.owner, sb, db.owner)
        await _until(lambda: len(sc.channels) == 2 and len(sb.channels) >= 1)
        a_id = sa.home.identity().id
        c_id = sc.home.identity().id

        # Origin A creates two synced produced files and one synced artifact page.
        cached_bytes = b'cached-on-ordinary-peer-' * 128
        cached_sha = _sha(cached_bytes)
        uncached_bytes = b'only-on-origin-a-' * 128
        uncached_sha = _sha(uncached_bytes)
        sid = _session(da)
        fid_cached = _produced(
            da, session_id=sid, name='cached.bin', sha256=cached_sha,
            size_bytes=len(cached_bytes), made_on=a_id,
        )
        key_a, _ = _write_produced_copy(sa, da.owner, fid_cached, 'cached.bin', cached_bytes)
        da.run('UPDATE produced_files SET stored=1, storage_key=? WHERE id=?', key_a, fid_cached)

        fid_missing = _produced(
            da, session_id=sid, name='missing.bin', sha256=uncached_sha,
            size_bytes=len(uncached_bytes), made_on=a_id,
        )
        key_m, _ = _write_produced_copy(sa, da.owner, fid_missing, 'missing.bin', uncached_bytes)
        da.run('UPDATE produced_files SET stored=1, storage_key=? WHERE id=?', key_m, fid_missing)

        page_bytes = b'# Cached page\n' + (b'x' * (3 * 1024 * 1024))
        page_sha = _sha(page_bytes)
        pid = _page(da, title='Big Report', size_bytes=len(page_bytes))
        vid = _version(da, pid, 1, sha256=page_sha, size_bytes=len(page_bytes), made_on=a_id)
        da.run('UPDATE artifact_pages SET head_version_id=? WHERE id=?', vid, pid)
        _write_page_src(sa, pid, vid, page_bytes)

        await _until(lambda: dc.one('SELECT id FROM produced_files WHERE id=?', fid_cached) is not None)
        await _until(lambda: db.one('SELECT id FROM produced_files WHERE id=?', fid_cached) is not None)
        await _until(lambda: db.one('SELECT id FROM produced_files WHERE id=?', fid_missing) is not None)
        await _until(lambda: dc.one('SELECT id FROM artifact_versions WHERE id=?', vid) is not None)
        await _until(lambda: db.one('SELECT id FROM artifact_versions WHERE id=?', vid) is not None)

        # Ordinary peer CacheC caches fid_cached and the page version on disk (NOT fid_missing).
        key_c, _ = _write_produced_copy(sc, dc.owner, fid_cached, 'cached.bin', cached_bytes)
        dc.run('UPDATE produced_files SET stored=1, storage_key=? WHERE id=?', key_c, fid_cached)
        _write_page_src(sc, pid, vid, page_bytes)
        assert blobs.resolve_authorized_sha(sc, cached_sha) is not None
        assert blobs.resolve_authorized_sha(sc, page_sha) is not None
        assert blobs.resolve_authorized_sha(sc, uncached_sha) is None

        # Take OriginA OFFLINE so only non-mirror peer CacheC remains connected to LaptopB.
        if a_id in sb.channels:
            await sb._close_channel(a_id, sb.channels[a_id])  # noqa: SLF001
        if a_id in sc.channels:
            await sc._close_channel(a_id, sc.channels[a_id])  # noqa: SLF001
        await sa.stop()

        row_cached = SimpleNamespace(
            id=fid_cached, owner_id=db.owner, name='cached.bin', sha256=cached_sha,
            size_bytes=len(cached_bytes), made_on=a_id, stored=False, storage_key='',
            source='sandbox', path='', kind='other',
        )
        row_missing = SimpleNamespace(
            id=fid_missing, owner_id=db.owner, name='missing.bin', sha256=uncached_sha,
            size_bytes=len(uncached_bytes), made_on=a_id, stored=False, storage_key='',
            source='sandbox', path='', kind='other',
        )
        page_b = SimpleNamespace(
            id=pid, owner_id=db.owner, head_version_id=vid, version=1, size_bytes=len(page_bytes),
        )

        # Async availability discovers ordinary peer CacheC for cached blobs,
        # while keeping uncached blobs remote_offline attributed to OriginA.
        avail_pf = await blobs.produced_file_availability_async(row_cached, svc=sb)
        assert avail_pf['state'] == 'remote_online'
        assert avail_pf['device_id'] == c_id
        assert avail_pf['device_name'] == 'CacheC'

        batch_pf = await blobs.produced_files_availability_batch_async([row_cached, row_missing], svc=sb)
        assert batch_pf[fid_cached]['state'] == 'remote_online'
        assert batch_pf[fid_cached]['device_id'] == c_id
        assert batch_pf[fid_missing]['state'] == 'remote_offline'
        assert batch_pf[fid_missing]['device_id'] == a_id

        avail_page = await blobs.page_availability_async(page_b, svc=sb)
        assert avail_page['state'] == 'remote_online'
        assert avail_page['device_id'] == c_id
        assert avail_page['device_name'] == 'CacheC'

        batch_page = await blobs.pages_availability_batch_async([page_b], svc=sb)
        assert batch_page[pid]['state'] == 'remote_online'
        assert batch_page[pid]['device_id'] == c_id
    finally:
        await asyncio.gather(sa.stop(), sc.stop(), sb.stop(), return_exceptions=True)


async def test_produced_file_availability_accounts_for_local_sandbox_and_paired_pc(tmp_path, template, monkeypatch):  # noqa: F811
    from cognitrix.common import sandbox_work
    from cognitrix.computer.paired import FILES
    from cognitrix.computer.paired.hub import Connection, hub

    monkeypatch.setattr(sandbox_work, 'sandbox_available', lambda: True)
    da, sa = _make_service(tmp_path, template, 'ServerA', 'user-a', mirror=False)
    db, sb = _make_service(tmp_path, template, 'LaptopB', 'user-b', mirror=False)
    try:
        await _pair_any(sa, da.owner, sb, db.owner)
        await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
        a_id = sa.home.identity().id
        b_id = sb.home.identity().id

        # Take LaptopB offline so ServerA is paired but has ZERO online group peers.
        await sa._close_channel(b_id, sa.channels[b_id])  # noqa: SLF001
        await sb.stop()
        assert len(sa.channels) == 0

        # Record a paired PC in ServerA's SQLite DB for offline-name resolution.
        da.run(
            "CREATE TABLE IF NOT EXISTS paired_devices (id TEXT PRIMARY KEY, name TEXT)",
        )
        da.run("INSERT OR REPLACE INTO paired_devices (id, name) VALUES (?, ?)", 'pc-studio', 'Studio PC')

        evicted_sandbox = SimpleNamespace(
            id='pf-local-sandbox', owner_id=da.owner, name='clip.mp4', sha256='a' * 64,
            size_bytes=4096, made_on=a_id, stored=False, storage_key='',
            source='sandbox', path='/workspace/clip.mp4', device_id='', kind='video',
        )
        evicted_pc = SimpleNamespace(
            id='pf-local-pc', owner_id=da.owner, name='render.mp4', sha256='b' * 64,
            size_bytes=8192, made_on=a_id, stored=False, storage_key='',
            source='pc', path='C:/work/render.mp4', device_id='pc-studio', kind='video',
        )
        remote_sandbox = SimpleNamespace(
            id='pf-remote-sandbox', owner_id=da.owner, name='other.mp4', sha256='c' * 64,
            size_bytes=2048, made_on=b_id, stored=False, storage_key='',
            source='sandbox', path='', device_id='', kind='video',
        )

        # 1. Local sandbox file with evicted cache is remote_online (Sandbox) when sandbox is available,
        #    and remote_offline (Sandbox) when sandbox is disabled.
        avail_sbx = await blobs.produced_file_availability_async(evicted_sandbox, svc=sa)
        assert avail_sbx['state'] == 'remote_online'
        assert avail_sbx['device_id'] == a_id
        assert avail_sbx['device_name'] == 'Sandbox'

        monkeypatch.setattr(sandbox_work, 'sandbox_available', lambda: False)
        avail_sbx_off = await blobs.produced_file_availability_async(evicted_sandbox, svc=sa)
        assert avail_sbx_off['state'] == 'remote_offline'
        assert avail_sbx_off['device_name'] == 'Sandbox'
        monkeypatch.setattr(sandbox_work, 'sandbox_available', lambda: True)

        # 2. Local PC file when hub is serving and paired PC is connected -> remote_online on Studio PC.
        monkeypatch.setattr(hub, 'serving', True)
        loop = asyncio.get_running_loop()
        conn_ok = Connection(
            device_id='pc-studio', user_id=da.owner, name='Studio PC',
            socket=None, loop=loop, powers=[FILES], paused=False,
        )
        hub.register(conn_ok)
        try:
            avail_pc_on = await blobs.produced_file_availability_async(evicted_pc, svc=sa)
            assert avail_pc_on['state'] == 'remote_online'
            assert avail_pc_on['device_id'] == 'pc-studio'
            assert avail_pc_on['device_name'] == 'Studio PC'

            # Paused paired PC -> remote_offline attributed to Studio PC.
            conn_ok.paused = True
            avail_pc_paused = await blobs.produced_file_availability_async(evicted_pc, svc=sa)
            assert avail_pc_paused['state'] == 'remote_offline'
            assert avail_pc_paused['device_id'] == 'pc-studio'
            assert avail_pc_paused['device_name'] == 'Studio PC'
        finally:
            hub.unregister(conn_ok)

        # 3. Disconnected paired PC while hub is serving -> remote_offline attributed to Studio PC
        #    (and remote-origin sandbox row stays remote_offline attributed to LaptopB).
        batch = await blobs.produced_files_availability_batch_async(
            [evicted_sandbox, evicted_pc, remote_sandbox], svc=sa,
        )
        assert batch['pf-local-sandbox']['state'] == 'remote_online'
        assert batch['pf-local-sandbox']['device_name'] == 'Sandbox'
        assert batch['pf-local-pc']['state'] == 'remote_offline'
        assert batch['pf-local-pc']['device_id'] == 'pc-studio'
        assert batch['pf-local-pc']['device_name'] == 'Studio PC'
        assert batch['pf-remote-sandbox']['state'] == 'remote_offline'
        assert batch['pf-remote-sandbox']['device_id'] == b_id
        assert batch['pf-remote-sandbox']['device_name'] == 'LaptopB'

        # 4. Non-serving process (hub.serving=False) does not falsely block local PC fetch as remote_offline.
        monkeypatch.setattr(hub, 'serving', False)
        avail_pc_nonserving = await blobs.produced_file_availability_async(evicted_pc, svc=sa)
        assert avail_pc_nonserving['state'] == 'remote_online'
        assert avail_pc_nonserving['device_id'] == 'pc-studio'
        assert avail_pc_nonserving['device_name'] == 'Studio PC'
    finally:
        await asyncio.gather(sa.stop(), sb.stop(), return_exceptions=True)


async def test_mirror_tick_applies_budget_to_eager_small_pages_without_thrashing(two, tmp_path, monkeypatch):  # noqa: F811
    """On a mirror whose latest small-page sources exceed its budget, mirror_tick
    must respect the budget window instead of downloading every small page via
    _pull_eager_small_pages() and immediately evicting/re-downloading them."""
    da, dm, sa, sm = two
    sa.workdir = tmp_path / 'a-work'
    sm.workdir = tmp_path / 'm-work'
    monkeypatch.setattr(blobs, 'MIN_MIRROR_BUDGET_MB', 1)
    monkeypatch.setattr(blobs, 'schedule_mirror', lambda _svc: None)
    sa.home.save_settings({'mirror': False, 'mirror_budget_mb': 10240})
    sm.home.save_settings({'mirror': True, 'mirror_budget_mb': 1})
    await _pair(sa, sm)
    await _until(lambda: len(sa.channels) == 1 and len(sm.channels) == 1)

    a_id = sa.home.identity().id
    page_size = 400 * 1024  # 400 KiB <= EAGER_PAGE_MAX_BYTES (2 MiB); 5 pages = 2.0 MiB > 1 MiB budget
    created_pages: list[tuple[str, str, bytes]] = []
    for idx in range(1, 6):
        payload = (f'page-{idx}-'.encode() * ((page_size // 7) + 1))[:page_size]
        sha = _sha(payload)
        pid = _page(da, title=f'Small Page {idx}', size_bytes=page_size)
        vid = _version(da, pid, 1, sha256=sha, size_bytes=page_size, made_on=a_id)
        da.run('UPDATE artifact_versions SET created=? WHERE id=?', f'2026-12-26 00:00:0{idx}', vid)
        da.run('UPDATE artifact_pages SET head_version_id=? WHERE id=?', vid, pid)
        _write_page_src(sa, pid, vid, payload)
        created_pages.append((pid, vid, payload))

    for _, vid, _ in created_pages:
        assert await _until(lambda v=vid: dm.one('SELECT id FROM artifact_versions WHERE id=?', v) is not None)

    # Tick 1: pulls ONLY the 2 newest small pages that fit inside the 1 MiB budget, with 0 evictions.
    stats1 = await blobs.mirror_tick(sm)
    assert stats1['pulled'] == 2
    assert stats1['evicted'] == 0
    present = [blobs._version_path(pid, vid, sm).is_file() for pid, vid, _ in created_pages]  # noqa: SLF001
    assert present == [False, False, False, True, True]

    # Tick 2: steady state -> 0 pulled, 0 evicted (no download-then-evict thrashing).
    stats2 = await blobs.mirror_tick(sm)
    assert stats2['pulled'] == 0
    assert stats2['evicted'] == 0

    # Tick 3: a 6th newer small page arrives -> pulls only page 6 and evicts only page 4 (oldest kept).
    payload6 = (b'page-6-' * ((page_size // 7) + 1))[:page_size]
    sha6 = _sha(payload6)
    pid6 = _page(da, title='Small Page 6', size_bytes=page_size)
    vid6 = _version(da, pid6, 1, sha256=sha6, size_bytes=page_size, made_on=a_id)
    da.run('UPDATE artifact_versions SET created=? WHERE id=?', '2026-12-26 00:00:06', vid6)
    da.run('UPDATE artifact_pages SET head_version_id=? WHERE id=?', vid6, pid6)
    _write_page_src(sa, pid6, vid6, payload6)
    created_pages.append((pid6, vid6, payload6))
    assert await _until(lambda: dm.one('SELECT id FROM artifact_versions WHERE id=?', vid6) is not None)

    stats3 = await blobs.mirror_tick(sm)
    assert stats3['pulled'] == 1
    assert stats3['evicted'] == 1
    present3 = [blobs._version_path(pid, vid, sm).is_file() for pid, vid, _ in created_pages]  # noqa: SLF001
    assert present3 == [False, False, False, False, True, True]

    # Tick 4: steady state again -> 0 pulled, 0 evicted (no LRU cascade).
    stats4 = await blobs.mirror_tick(sm)
    assert stats4['pulled'] == 0
    assert stats4['evicted'] == 0
