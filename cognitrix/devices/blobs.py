"""Unified content-addressed blob layer, resumable RPC, multi-peer fallback,
and Always-On Peer Mirror cache for synced artifacts and produced files.

Blobs are referenced strictly by rows owned by the group owner that pass
``Engine.row_syncs(...)``. Unreferenced, incognito, public-link, task-run, or
foreign-user hashes are never confirmed or served.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import inspect
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from cognitrix.db.sqlite_tuning import (
    SQLITE_CONNECT_TIMEOUT_SECONDS,
    apply_sqlite_pragmas,
)
from cognitrix.devices.calls import CallError, op

logger = logging.getLogger('cognitrix.devices.blobs')

BLOB_CHUNK = 512 * 1024
MAX_HAVE_SHAS = 128
IDLE_S = 60.0
HAVE_TIMEOUT_S = 10.0
EAGER_PAGE_MAX_BYTES = 2 * 1024 * 1024
THUMB_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_MIRROR_BUDGET_MB = 10240
MIN_MIRROR_BUDGET_MB = 256
MAX_MIRROR_BUDGET_MB = 1048576
THUMB_MISS_S = 60.0
TRANSFER_TTL_S = 3600.0
MAX_TRANSFERS = 2048

_SHA_RE = re.compile(r'^[0-9a-f]{64}$')
# Serializes set_pinned and evict_to_budget so a concurrent pin can never race an unlink.
_PIN_EVICT_LOCK = threading.Lock()

SYNCBLOBS_SCHEMA = (
    'CREATE TABLE IF NOT EXISTS syncblobs ('
    'sha256 TEXT PRIMARY KEY, '
    'size INTEGER NOT NULL DEFAULT 0, '
    "state TEXT NOT NULL DEFAULT 'ready', "
    'pinned_offline INTEGER NOT NULL DEFAULT 0, '
    'last_used REAL NOT NULL DEFAULT 0, '
    "kind TEXT NOT NULL DEFAULT '', "
    "ref_table TEXT NOT NULL DEFAULT '', "
    "ref_id TEXT NOT NULL DEFAULT '')",
    'CREATE INDEX IF NOT EXISTS syncblobs_ref ON syncblobs (ref_table, ref_id)',
    'CREATE TABLE IF NOT EXISTS syncpins ('
    "owner_id TEXT NOT NULL DEFAULT '', "
    'ref_table TEXT NOT NULL, '
    'ref_id TEXT NOT NULL, '
    'created REAL NOT NULL DEFAULT 0, '
    'PRIMARY KEY (owner_id, ref_table, ref_id))',
    'CREATE INDEX IF NOT EXISTS syncpins_ref ON syncpins (ref_table, ref_id)',
)

# Live and interrupted transfers: sha256 -> dict(state, progress, total, device_id, device_name, updated_at)
_TRANSFERS: dict[str, dict[str, Any]] = {}
# (ref_table, ref_id) -> sha256 for lookup when only ref is known
_REF_TRANSFERS: dict[tuple[str, str], str] = {}
# Ref-counted per-(sha, dest) fetch lock: [asyncio.Lock, waiter_count]
_FETCH_LOCKS: dict[tuple[str, str], list[Any]] = {}
# Per-service mirror tasks and rerun flags (keyed by id(svc))
_MIRROR_TASKS: dict[int, asyncio.Task] = {}
_MIRROR_RERUN: set[int] = set()
_MIRROR_LOCKS: dict[int, asyncio.Lock] = {}
# Recent thumbnail misses: (svc_id, file_id) -> monotonic timestamp
_THUMB_MISSES: dict[tuple[int, str], float] = {}


def is_valid_sha(sha: Any) -> bool:
    return isinstance(sha, str) and bool(_SHA_RE.fullmatch(sha))


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _sync(svc: Any = None):
    if svc is not None:
        return svc
    from cognitrix.devices import turns

    return turns.sync()


def _safe_id(value: str) -> str:
    return ''.join(ch for ch in str(value or '') if ch.isalnum() or ch in '-_')


def _pages_root(svc: Any = None) -> Path:
    custom = getattr(svc, 'workdir', None) if svc is not None else None
    if custom is not None:
        p = Path(custom) / 'artifacts'
        p.mkdir(parents=True, exist_ok=True)
        return p
    from cognitrix.artifact_pages import store

    return store.root_dir()


def _produced_root(svc: Any = None) -> Path:
    custom = getattr(svc, 'workdir', None) if svc is not None else None
    if custom is not None:
        p = Path(custom) / 'produced'
        p.mkdir(parents=True, exist_ok=True)
        return p
    from cognitrix.produced_files import storage

    return storage.root()


def _images_root(svc: Any = None) -> Path:
    custom = getattr(svc, 'workdir', None) if svc is not None else None
    if custom is not None:
        p = Path(custom) / 'artifacts' / 'images'
        p.mkdir(parents=True, exist_ok=True)
        return p
    from cognitrix import artifacts as artifact_store

    return artifact_store._root()  # noqa: SLF001


def _resolve_under(base: Path, key: str | None) -> Path | None:
    if not key:
        return None
    rel = Path(str(key))
    if rel.is_absolute() or '..' in rel.parts:
        return None
    root = base.resolve()
    target = (root / rel).resolve()
    if root not in target.parents:
        return None
    return target


def _version_path(page_id: str, version_id: str, svc: Any = None) -> Path | None:
    sp = _safe_id(page_id)
    sv = _safe_id(version_id)
    if not sp or not sv:
        return None
    return _pages_root(svc) / sp / f'{sv}.src'


def _legacy_version_path(page_id: str, number: int, svc: Any = None) -> Path | None:
    sp = _safe_id(page_id)
    if not sp:
        return None
    return _pages_root(svc) / sp / f'{int(number)}.src'


def ensure_table(conn: sqlite3.Connection) -> None:
    for stmt in SYNCBLOBS_SCHEMA:
        conn.execute(stmt)


@contextlib.contextmanager
def _open_db(svc: Any = None) -> Iterator[sqlite3.Connection | None]:
    """Open the SQLite database for ``svc`` (or active odbms SQLite DB)."""
    db_path = ''
    borrowed = None
    if svc is not None and getattr(svc, 'engine', None) is not None:
        db_path = str(svc.engine.db_path or '')
    elif svc is not None:
        with contextlib.suppress(Exception):
            db_path = str(svc.db_path() or '')
    if not db_path:
        try:
            from odbms import DBMS

            db = DBMS.Database
            if getattr(db, 'dbms', '') == 'sqlite':
                path = str((getattr(db, 'config', {}) or {}).get('database') or '')
                if path and path != ':memory:':
                    db_path = path
                else:
                    borrowed = getattr(db, '_conn', None)
        except Exception:
            pass
    if db_path:
        conn = sqlite3.connect(db_path, timeout=SQLITE_CONNECT_TIMEOUT_SECONDS, isolation_level=None)
        conn.row_factory = sqlite3.Row
        apply_sqlite_pragmas(conn)
        try:
            ensure_table(conn)
            yield conn
        finally:
            conn.close()
        return
    if borrowed is not None:
        prev_factory = getattr(borrowed, 'row_factory', None)
        borrowed.row_factory = sqlite3.Row
        ensure_table(borrowed)
        try:
            yield borrowed
        finally:
            borrowed.row_factory = prev_factory
        return
    yield None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r[1]) for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}


@contextlib.contextmanager
def _immediate_tx(conn: sqlite3.Connection) -> Iterator[None]:
    """Run a short ``BEGIN IMMEDIATE`` transaction unless ``conn`` is already in one."""
    started = False
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
        started = True
    try:
        yield
    except BaseException:
        if started and conn.in_transaction:
            conn.execute('ROLLBACK')
        raise
    else:
        if started and conn.in_transaction:
            conn.execute('COMMIT')


def _row_syncs(
    engine: Any,
    conn: sqlite3.Connection,
    table: str,
    row_id: str,
    *,
    tables: set[str] | None = None,
    single: bool | None = None,
) -> bool:
    """Reuse ``conn`` via ``Engine.row_syncs_on`` when available."""
    fn = getattr(engine, 'row_syncs_on', None)
    if callable(fn):
        return bool(fn(conn, table, row_id, tables=tables, single=single))
    return bool(engine.row_syncs(table, row_id))


def _single_person_for(engine: Any, conn: sqlite3.Connection) -> bool | None:
    fn = getattr(engine, '_single_person', None)
    return bool(fn(conn)) if callable(fn) else None


def _device_names_conn(conn: sqlite3.Connection | None, svc: Any) -> dict[str, str]:
    if conn is None or svc is None or getattr(svc, 'engine', None) is None:
        return {}
    from cognitrix.devices.tables import DEVICES_TABLE

    if DEVICES_TABLE not in _tables(conn):
        return {}
    out: dict[str, str] = {}
    for row in conn.execute(f'SELECT id, name FROM "{DEVICES_TABLE}"').fetchall():
        did = str(row['id'] or '')
        if did:
            out[did] = str(row['name'] or did)
    return out


def _resolve_device_name(svc: Any, device_id: str, device_names: dict[str, str] | None = None) -> str:
    if not device_id:
        return ''
    if device_names is not None:
        return device_names.get(device_id, device_id)
    return svc.device_name(device_id) if svc is not None else device_id


# ---------------------------------------------------------------------------
# Strict anti-probing authorization guard

def _resolve_authorized_sha_conn(
    conn: sqlite3.Connection,
    svc: Any,
    sha: str,
    *,
    tables: set[str] | None = None,
    col_cache: dict[str, set[str]] | None = None,
    single: bool | None = None,
    verify_host_hash: bool = False,
) -> Path | None:
    if not is_valid_sha(sha):
        return None
    engine = getattr(svc, 'engine', None)
    if engine is None:
        return None
    owner = str(engine.owner or '')
    if not owner:
        return None
    tables = tables if tables is not None else _tables(conn)
    col_cache = col_cache if col_cache is not None else {}
    if single is None:
        single = _single_person_for(engine, conn)

    def _cols(tbl: str) -> set[str]:
        if tbl not in col_cache:
            col_cache[tbl] = _table_columns(conn, tbl)
        return col_cache[tbl]

    # 1. artifact_versions (joined to artifact_pages for owner verification)
    if {'artifact_versions', 'artifact_pages'} <= tables and 'sha256' in _cols('artifact_versions'):
        rows = conn.execute(
            'SELECT av.id, av.page_id, av.number, av.size_bytes, ap.owner_id '
            'FROM artifact_versions av '
            'JOIN artifact_pages ap ON ap.id = av.page_id '
            'WHERE av.sha256 = ?',
            (sha,),
        ).fetchall()
        for row in rows:
            if str(row['owner_id'] or '') != owner:
                continue
            vid = str(row['id'])
            pid = str(row['page_id'])
            if not _row_syncs(engine, conn, 'artifact_versions', vid, tables=tables, single=single):
                continue
            path = _version_path(pid, vid, svc)
            if path is not None and path.is_file():
                return path
            legacy = _legacy_version_path(pid, int(row['number'] or 0), svc)
            if legacy is not None and legacy.is_file():
                with contextlib.suppress(OSError):
                    if file_sha256(legacy) == sha:
                        return legacy

    # 2. produced_files
    if 'produced_files' in tables and 'sha256' in _cols('produced_files'):
        rows = conn.execute(
            'SELECT id, owner_id, source, path, stored, storage_key, size_bytes '
            'FROM produced_files WHERE sha256 = ?',
            (sha,),
        ).fetchall()
        prod_root = _produced_root(svc)
        for row in rows:
            if str(row['owner_id'] or '') != owner:
                continue
            fid = str(row['id'])
            if not _row_syncs(engine, conn, 'produced_files', fid, tables=tables, single=single):
                continue
            if row['stored'] and row['storage_key']:
                stored = _resolve_under(prod_root, str(row['storage_key']))
                if stored is not None and stored.is_file():
                    return stored
            if str(row['source'] or '') == 'server' and row['path']:
                host_path = Path(str(row['path']))
                if host_path.is_file() and not host_path.is_symlink():
                    if not verify_host_hash:
                        return host_path
                    with contextlib.suppress(OSError):
                        if file_sha256(host_path) == sha:
                            return host_path

    # 3. artifacts (session image artifacts)
    if 'artifacts' in tables:
        art_cols = _cols('artifacts')
        sql_matched: set[str] = set()
        candidate_ids: list[str] = []
        if 'sha256' in art_cols:
            for r in conn.execute('SELECT id FROM artifacts WHERE sha256 = ?', (sha,)).fetchall():
                aid = str(r['id'])
                sql_matched.add(aid)
                candidate_ids.append(aid)
        for r in conn.execute(
            "SELECT ref_id FROM syncblobs WHERE sha256 = ? AND ref_table = 'artifacts' AND ref_id != ''",
            (sha,),
        ).fetchall():
            rid = str(r['ref_id'])
            if rid not in candidate_ids:
                candidate_ids.append(rid)
        img_root = _images_root(svc)
        for aid in candidate_ids:
            row = conn.execute(
                'SELECT id, user_id, run_id, storage_key FROM artifacts WHERE id = ?',
                (aid,),
            ).fetchone()
            if row is None:
                continue
            if row['run_id'] is not None or str(row['user_id'] or '') != owner:
                continue
            if not _row_syncs(engine, conn, 'artifacts', aid, tables=tables, single=single):
                continue
            img_path = _resolve_under(img_root, row['storage_key'])
            if img_path is not None and img_path.is_file():
                if aid in sql_matched:
                    return img_path
                with contextlib.suppress(OSError):
                    if file_sha256(img_path) == sha:
                        return img_path

    return None


def resolve_authorized_sha(svc: Any, sha: str, *, verify_host_hash: bool = False) -> Path | None:
    """Return the local file path for ``sha`` ONLY when ``sha`` is referenced
    by a row owned by the group owner in ``artifact_versions``, ``produced_files``,
    or ``artifacts`` that passes ``svc.engine.row_syncs(...)``.

    Never confirms or serves unreferenced, incognito, public-link, task-run,
    or foreign-user hashes.
    """
    if not is_valid_sha(sha) or svc is None or getattr(svc, 'engine', None) is None:
        return None
    with _open_db(svc) as conn:
        if conn is None:
            return None
        return _resolve_authorized_sha_conn(conn, svc, sha, verify_host_hash=verify_host_hash)


# ---------------------------------------------------------------------------
# Blob index helpers

def record_local_blob(
    sha256: str,
    size: int,
    *,
    state: str = 'ready',
    kind: str = '',
    ref_table: str = '',
    ref_id: str = '',
    pinned_offline: bool | None = None,
    svc: Any = None,
) -> None:
    if not sha256:
        return
    now = time.time()
    with _open_db(svc) as conn:
        if conn is None:
            return
        existing = conn.execute(
            'SELECT pinned_offline, kind, ref_table, ref_id FROM syncblobs WHERE sha256 = ?',
            (sha256,),
        ).fetchone()
        kind_val = kind or (str(existing['kind']) if existing else '')
        rt_val = ref_table or (str(existing['ref_table']) if existing else '')
        ri_val = ref_id or (str(existing['ref_id']) if existing else '')
        if pinned_offline is not None:
            pin_val = int(bool(pinned_offline))
        else:
            pin_val = int(
                bool(existing and existing['pinned_offline'])
                or (bool(rt_val and ri_val) and _is_pinned_conn(conn, sha256=sha256, ref_table=rt_val, ref_id=ri_val))
            )
        conn.execute(
            'INSERT OR REPLACE INTO syncblobs '
            '(sha256, size, state, pinned_offline, last_used, kind, ref_table, ref_id) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            (sha256, max(0, int(size or 0)), str(state), pin_val, now, kind_val, rt_val, ri_val),
        )


def touch_blob(sha256: str, svc: Any = None) -> None:
    if not sha256:
        return
    with _open_db(svc) as conn:
        if conn is None:
            return
        conn.execute('UPDATE syncblobs SET last_used = ? WHERE sha256 = ?', (time.time(), sha256))


def _sha_has_other_local_ref(
    conn: sqlite3.Connection,
    sha256: str,
    *,
    exclude_table: str = '',
    exclude_id: str = '',
    svc: Any = None,
) -> bool:
    if not sha256 or sha256.startswith('ref:'):
        return False
    tables = _tables(conn)
    if 'artifact_versions' in tables and 'sha256' in _table_columns(conn, 'artifact_versions'):
        for r in conn.execute('SELECT id, page_id FROM artifact_versions WHERE sha256 = ?', (sha256,)).fetchall():
            vid = str(r['id'])
            if exclude_table == 'artifact_versions' and vid == exclude_id:
                continue
            if exclude_table == 'artifact_pages' and str(r['page_id']) == exclude_id:
                continue
            vp = _version_path(str(r['page_id']), vid, svc)
            if vp is not None and vp.is_file():
                return True
    if 'produced_files' in tables and 'sha256' in _table_columns(conn, 'produced_files'):
        prod_root = _produced_root(svc)
        for r in conn.execute(
            'SELECT id, stored, storage_key, source, path FROM produced_files WHERE sha256 = ?',
            (sha256,),
        ).fetchall():
            fid = str(r['id'])
            if exclude_table == 'produced_files' and fid == exclude_id:
                continue
            if r['stored'] and r['storage_key']:
                sp = _resolve_under(prod_root, str(r['storage_key']))
                if sp is not None and sp.is_file():
                    return True
            if str(r['source'] or '') == 'server' and r['path'] and os.path.isfile(str(r['path'])):
                return True
    if 'artifacts' in tables and 'sha256' in _table_columns(conn, 'artifacts'):
        img_root = _images_root(svc)
        for r in conn.execute('SELECT id, storage_key FROM artifacts WHERE sha256 = ?', (sha256,)).fetchall():
            aid = str(r['id'])
            if exclude_table == 'artifacts' and aid == exclude_id:
                continue
            ip = _resolve_under(img_root, r['storage_key'])
            if ip is not None and ip.is_file():
                return True
    return False


def _sha_is_protected_by_syncpins(conn: sqlite3.Connection, sha256: str) -> bool:
    if not sha256 or sha256.startswith('ref:'):
        return False
    tables = _tables(conn)
    if 'syncpins' not in tables:
        return False
    pins = conn.execute('SELECT ref_table, ref_id FROM syncpins').fetchall()
    if not pins:
        return False
    pinned_pages = {str(r['ref_id']) for r in pins if r['ref_table'] == 'artifact_pages'}
    pinned_vers = {str(r['ref_id']) for r in pins if r['ref_table'] == 'artifact_versions'}
    pinned_pfs = {str(r['ref_id']) for r in pins if r['ref_table'] == 'produced_files'}
    if (pinned_pages or pinned_vers) and 'artifact_versions' in tables and 'sha256' in _table_columns(conn, 'artifact_versions'):
        for r in conn.execute('SELECT id, page_id FROM artifact_versions WHERE sha256 = ?', (sha256,)).fetchall():
            if str(r['page_id']) in pinned_pages or str(r['id']) in pinned_vers:
                return True
    if pinned_pfs and 'produced_files' in tables and 'sha256' in _table_columns(conn, 'produced_files'):
        for r in conn.execute('SELECT id FROM produced_files WHERE sha256 = ?', (sha256,)).fetchall():
            if str(r['id']) in pinned_pfs:
                return True
    return False


def forget_blob(
    *,
    sha256: str = '',
    ref_table: str = '',
    ref_id: str = '',
    force_unpin: bool = False,
    refresh: bool = False,
    svc: Any = None,
) -> None:
    ref_id_str = str(ref_id or '')
    shas_to_clear: set[str] = set()
    if sha256:
        shas_to_clear.add(sha256)
    if ref_table and ref_id_str:
        prior = _REF_TRANSFERS.pop((ref_table, ref_id_str), '')
        if prior:
            shas_to_clear.add(prior)

    with _open_db(svc) as conn:
        if conn is not None:
            if force_unpin and ref_table and ref_id_str:
                conn.execute(
                    'DELETE FROM syncpins WHERE ref_table = ? AND ref_id = ?',
                    (ref_table, ref_id_str),
                )
                conn.execute('DELETE FROM syncblobs WHERE sha256 = ?', (f'ref:{ref_table}:{ref_id_str}',))
            if sha256:
                still_pinned = _sha_is_protected_by_syncpins(conn, sha256)
                still_held = _sha_has_other_local_ref(
                    conn, sha256, exclude_table=ref_table, exclude_id=ref_id_str, svc=svc,
                )
                if not still_pinned and not still_held:
                    if force_unpin or refresh:
                        conn.execute('DELETE FROM syncblobs WHERE sha256 = ?', (sha256,))
                    else:
                        conn.execute('DELETE FROM syncblobs WHERE sha256 = ? AND pinned_offline = 0', (sha256,))
                elif refresh and still_pinned and not still_held:
                    conn.execute("UPDATE syncblobs SET state = 'missing' WHERE sha256 = ?", (sha256,))
            if ref_table and ref_id_str:
                rows = conn.execute(
                    'SELECT sha256 FROM syncblobs WHERE ref_table = ? AND ref_id = ?',
                    (ref_table, ref_id_str),
                ).fetchall()
                for r in rows:
                    s = str(r['sha256'] or '')
                    if not s:
                        continue
                    shas_to_clear.add(s)
                    if s.startswith('ref:'):
                        if force_unpin:
                            conn.execute('DELETE FROM syncblobs WHERE sha256 = ?', (s,))
                        elif not refresh:
                            conn.execute('DELETE FROM syncblobs WHERE sha256 = ? AND pinned_offline = 0', (s,))
                    else:
                        still_pinned = _sha_is_protected_by_syncpins(conn, s)
                        still_held = _sha_has_other_local_ref(
                            conn, s, exclude_table=ref_table, exclude_id=ref_id_str, svc=svc,
                        )
                        if not still_pinned and not still_held:
                            if force_unpin or refresh:
                                conn.execute('DELETE FROM syncblobs WHERE sha256 = ?', (s,))
                            else:
                                conn.execute('DELETE FROM syncblobs WHERE sha256 = ? AND pinned_offline = 0', (s,))
                        elif refresh and still_pinned and not still_held:
                            conn.execute("UPDATE syncblobs SET state = 'missing' WHERE sha256 = ?", (s,))

    for s in shas_to_clear:
        if not ref_table or not ref_id_str:
            for k in [k for k, v in _REF_TRANSFERS.items() if v == s]:
                _REF_TRANSFERS.pop(k, None)
        if not any(v == s for v in _REF_TRANSFERS.values()):
            _TRANSFERS.pop(s, None)


def _lookup_page_head_meta(conn: sqlite3.Connection, page_id: str) -> dict[str, Any]:
    tables = _tables(conn)
    if 'artifact_pages' not in tables:
        return {}
    page = conn.execute(
        'SELECT id, version, head_version_id, size_bytes FROM artifact_pages WHERE id = ?',
        (str(page_id),),
    ).fetchone()
    if page is None:
        return {}
    head_id = str(page['head_version_id'] or '')
    ver = None
    if 'artifact_versions' in tables:
        if head_id:
            ver = conn.execute(
                'SELECT id, number, sha256, size_bytes, made_on FROM artifact_versions WHERE id = ?',
                (head_id,),
            ).fetchone()
        if ver is None:
            ver = conn.execute(
                'SELECT id, number, sha256, size_bytes, made_on FROM artifact_versions '
                'WHERE page_id = ? ORDER BY number DESC, created DESC, id DESC LIMIT 1',
                (str(page_id),),
            ).fetchone()
    if ver is None:
        return {
            'version_id': head_id,
            'number': int(page['version'] or 1),
            'sha256': '',
            'size_bytes': int(page['size_bytes'] or 0),
            'made_on': '',
        }
    return {
        'version_id': str(ver['id']),
        'number': int(ver['number'] or page['version'] or 1),
        'sha256': str(ver['sha256'] or ''),
        'size_bytes': int(ver['size_bytes'] or page['size_bytes'] or 0),
        'made_on': str(ver['made_on'] or ''),
    }


def set_pinned(
    ref_table: str,
    ref_id: str,
    pinned: bool,
    *,
    sha256: str = '',
    size: int = 0,
    kind: str = '',
    owner_id: str = '',
    svc: Any = None,
) -> dict[str, Any]:
    """Set or clear per-device offline pinning for a synced item."""
    ref_table = str(ref_table or '')
    ref_id = str(ref_id or '')
    pin_owner = str(owner_id or '')
    pin_int = 1 if pinned else 0
    resolved_sha = str(sha256 or '')
    resolved_size = int(size or 0)
    resolved_kind = str(kind or '')
    local_ready = False

    with _PIN_EVICT_LOCK:
        with _open_db(svc) as conn:
            if conn is None:
                return {'pinned_offline': bool(pinned), 'ref_table': ref_table, 'ref_id': ref_id, 'sha256': resolved_sha}
            tables = _tables(conn)
            hash_candidate: Path | None = None
            if ref_table == 'produced_files' and 'produced_files' in tables and not resolved_sha:
                pf_cols = _table_columns(conn, 'produced_files')
                sha_sel = 'sha256' if 'sha256' in pf_cols else "'' AS sha256"
                row = conn.execute(
                    f'SELECT {sha_sel}, stored, storage_key, source, path FROM produced_files WHERE id = ?',
                    (ref_id,),
                ).fetchone()
                if row is not None and not str(row['sha256'] or ''):
                    stored = _resolve_under(_produced_root(svc), row['storage_key']) if row['stored'] else None
                    if stored is not None and stored.is_file():
                        hash_candidate = stored
                    elif str(row['source'] or '') == 'server' and row['path']:
                        hp = Path(str(row['path']))
                        if hp.is_file() and not hp.is_symlink():
                            hash_candidate = hp
            if hash_candidate is not None:
                with contextlib.suppress(OSError):
                    resolved_sha = file_sha256(hash_candidate)

            with _immediate_tx(conn):
                if ref_table == 'artifact_pages':
                    meta = _lookup_page_head_meta(conn, ref_id)
                    resolved_sha = resolved_sha or meta.get('sha256', '')
                    resolved_size = resolved_size or int(meta.get('size_bytes', 0) or 0)
                    resolved_kind = resolved_kind or 'artifact_page'
                    vid = meta.get('version_id', '')
                    num = int(meta.get('number', 1) or 1)
                    p = _version_path(ref_id, vid, svc) if vid else None
                    leg = _legacy_version_path(ref_id, num, svc)
                    local_ready = bool((p and p.is_file()) or (leg and leg.is_file()))
                elif ref_table == 'artifact_versions' and 'artifact_versions' in tables:
                    row = conn.execute(
                        'SELECT page_id, number, sha256, size_bytes FROM artifact_versions WHERE id = ?',
                        (ref_id,),
                    ).fetchone()
                    if row is not None:
                        resolved_sha = resolved_sha or str(row['sha256'] or '')
                        resolved_size = resolved_size or int(row['size_bytes'] or 0)
                        resolved_kind = resolved_kind or 'artifact_page'
                        p = _version_path(str(row['page_id']), ref_id, svc)
                        leg = _legacy_version_path(str(row['page_id']), int(row['number'] or 1), svc)
                        local_ready = bool((p and p.is_file()) or (leg and leg.is_file()))
                elif ref_table == 'produced_files' and 'produced_files' in tables:
                    pf_cols = _table_columns(conn, 'produced_files')
                    sha_sel = 'sha256' if 'sha256' in pf_cols else "'' AS sha256"
                    row = conn.execute(
                        f'SELECT {sha_sel}, size_bytes, kind, stored, storage_key, source, path '
                        'FROM produced_files WHERE id = ?',
                        (ref_id,),
                    ).fetchone()
                    if row is not None:
                        resolved_sha = resolved_sha or str(row['sha256'] or '')
                        resolved_size = resolved_size or int(row['size_bytes'] or 0)
                        resolved_kind = resolved_kind or str(row['kind'] or '')
                        stored = _resolve_under(_produced_root(svc), row['storage_key']) if row['stored'] else None
                        if stored is not None and stored.is_file():
                            local_ready = True
                        elif str(row['source'] or '') == 'server' and row['path']:
                            hp = Path(str(row['path']))
                            if hp.is_file() and not hp.is_symlink():
                                local_ready = True

                key = resolved_sha or f'ref:{ref_table}:{ref_id}'
                if pinned:
                    if ref_table and ref_id:
                        conn.execute(
                            'INSERT OR REPLACE INTO syncpins (owner_id, ref_table, ref_id, created) VALUES (?, ?, ?, ?)',
                            (pin_owner, ref_table, ref_id, time.time()),
                        )
                    existing = conn.execute('SELECT state, size FROM syncblobs WHERE sha256 = ?', (key,)).fetchone()
                    state = 'ready' if local_ready else (str(existing['state']) if existing else 'missing')
                    sz = resolved_size or (int(existing['size']) if existing else 0)
                    conn.execute(
                        'INSERT OR REPLACE INTO syncblobs '
                        '(sha256, size, state, pinned_offline, last_used, kind, ref_table, ref_id) '
                        'VALUES (?, ?, ?, 1, ?, ?, ?, ?)',
                        (key, sz, state, time.time(), resolved_kind, ref_table, ref_id),
                    )
                    if ref_table and ref_id:
                        conn.execute(
                            'UPDATE syncblobs SET pinned_offline = 1 WHERE ref_table = ? AND ref_id = ?',
                            (ref_table, ref_id),
                        )
                else:
                    if ref_table and ref_id:
                        if pin_owner:
                            conn.execute(
                                "DELETE FROM syncpins WHERE (owner_id = ? OR owner_id = '') AND ref_table = ? AND ref_id = ?",
                                (pin_owner, ref_table, ref_id),
                            )
                        else:
                            conn.execute(
                                'DELETE FROM syncpins WHERE ref_table = ? AND ref_id = ?',
                                (ref_table, ref_id),
                            )
                    conn.execute('UPDATE syncblobs SET pinned_offline = 0 WHERE sha256 = ?', (f'ref:{ref_table}:{ref_id}',))
                    if ref_table and ref_id:
                        for row in conn.execute(
                            'SELECT sha256 FROM syncblobs WHERE ref_table = ? AND ref_id = ? AND pinned_offline = 1',
                            (ref_table, ref_id),
                        ).fetchall():
                            s = str(row['sha256'] or '')
                            if s and not _sha_is_protected_by_syncpins(conn, s):
                                conn.execute('UPDATE syncblobs SET pinned_offline = 0 WHERE sha256 = ?', (s,))
                    if ref_table == 'artifact_pages' and 'artifact_versions' in tables:
                        for vr in conn.execute(
                            'SELECT id, sha256 FROM artifact_versions WHERE page_id = ?', (ref_id,),
                        ).fetchall():
                            s = str(vr['sha256'] or '')
                            if s and not _sha_is_protected_by_syncpins(conn, s):
                                conn.execute('UPDATE syncblobs SET pinned_offline = 0 WHERE sha256 = ?', (s,))
                    if resolved_sha and not _sha_is_protected_by_syncpins(conn, resolved_sha):
                        conn.execute('UPDATE syncblobs SET pinned_offline = 0 WHERE sha256 = ?', (resolved_sha,))
    return {'pinned_offline': bool(pin_int), 'ref_table': ref_table, 'ref_id': ref_id, 'sha256': resolved_sha}


def _is_pinned_conn(
    conn: sqlite3.Connection,
    *,
    sha256: str = '',
    ref_table: str = '',
    ref_id: str = '',
    owner_id: str = '',
) -> bool:
    if ref_table and ref_id:
        if owner_id:
            if conn.execute(
                "SELECT 1 FROM syncpins WHERE (owner_id = ? OR owner_id = '') "
                'AND ref_table = ? AND ref_id = ? LIMIT 1',
                (owner_id, ref_table, str(ref_id)),
            ).fetchone():
                return True
        elif conn.execute(
            'SELECT 1 FROM syncpins WHERE ref_table = ? AND ref_id = ? LIMIT 1',
            (ref_table, str(ref_id)),
        ).fetchone():
            return True
    if ref_table and ref_id and conn.execute(
        'SELECT 1 FROM syncblobs WHERE ref_table = ? AND ref_id = ? AND pinned_offline = 1 LIMIT 1',
        (ref_table, str(ref_id)),
    ).fetchone():
        return True
    if ref_table and ref_id and conn.execute(
        'SELECT 1 FROM syncblobs WHERE sha256 = ? AND pinned_offline = 1 LIMIT 1',
        (f'ref:{ref_table}:{ref_id}',),
    ).fetchone():
        return True
    if sha256 and not owner_id and conn.execute(
        'SELECT 1 FROM syncblobs WHERE sha256 = ? AND pinned_offline = 1 LIMIT 1',
        (sha256,),
    ).fetchone():
        return True
    if sha256 and owner_id and conn.execute(
        "SELECT 1 FROM syncblobs WHERE sha256 = ? AND pinned_offline = 1 "
        "AND ((ref_table = ? AND ref_id = ?) OR ref_table = '') LIMIT 1",
        (sha256, ref_table, str(ref_id)),
    ).fetchone():
        return True
    return False


def is_pinned(
    *,
    sha256: str = '',
    ref_table: str = '',
    ref_id: str = '',
    owner_id: str = '',
    conn: sqlite3.Connection | None = None,
    svc: Any = None,
) -> bool:
    if conn is not None:
        return _is_pinned_conn(conn, sha256=sha256, ref_table=ref_table, ref_id=ref_id, owner_id=owner_id)
    with _open_db(svc) as opened:
        if opened is None:
            return False
        return _is_pinned_conn(opened, sha256=sha256, ref_table=ref_table, ref_id=ref_id, owner_id=owner_id)


def _pinned_ref_ids_conn(
    conn: sqlite3.Connection,
    ref_table: str,
    *,
    owner_id: str = '',
) -> tuple[set[str], set[str]]:
    ids: set[str] = set()
    shas: set[str] = set()
    if owner_id:
        pin_rows = conn.execute(
            "SELECT ref_id FROM syncpins WHERE (owner_id = ? OR owner_id = '') AND ref_table = ?",
            (owner_id, ref_table),
        ).fetchall()
    else:
        pin_rows = conn.execute(
            'SELECT ref_id FROM syncpins WHERE ref_table = ?',
            (ref_table,),
        ).fetchall()
    for row in pin_rows:
        if row['ref_id']:
            ids.add(str(row['ref_id']))
    prefix = f'ref:{ref_table}:'
    for row in conn.execute(
        'SELECT sha256, ref_table, ref_id FROM syncblobs WHERE pinned_offline = 1'
    ).fetchall():
        sha = str(row['sha256'] or '')
        if sha and not sha.startswith('ref:') and not owner_id:
            shas.add(sha)
        if str(row['ref_table'] or '') == ref_table and row['ref_id']:
            ids.add(str(row['ref_id']))
            if sha and not sha.startswith('ref:'):
                shas.add(sha)
        elif sha.startswith(prefix):
            ids.add(sha[len(prefix):])
    return ids, shas


def pinned_ref_ids(
    ref_table: str,
    *,
    owner_id: str = '',
    conn: sqlite3.Connection | None = None,
    svc: Any = None,
) -> tuple[set[str], set[str]]:
    """Return ``(pinned_ref_ids, pinned_shas)`` for ``ref_table``."""
    if conn is not None:
        return _pinned_ref_ids_conn(conn, ref_table, owner_id=owner_id)
    with _open_db(svc) as opened:
        if opened is None:
            return set(), set()
        return _pinned_ref_ids_conn(opened, ref_table, owner_id=owner_id)


# ---------------------------------------------------------------------------
# RPC handlers: blob_have & blob_get

async def _call_send(send, event: dict[str, Any], *, compress: bool, accepts_compress: bool) -> None:
    if accepts_compress:
        await send(event, compress=compress)
    else:
        await send(event)


def _send_accepts_compress(send) -> bool:
    try:
        sig = inspect.signature(send)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == 'compress':
            return True
    return False


@op('blob_have')
async def _blob_have(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    svc = _sync()
    raw_shas = args.get('shas')
    if svc is None or svc.engine is None or not isinstance(raw_shas, list):
        return {'have': []}
    unique: list[str] = []
    seen: set[str] = set()
    for item in raw_shas[:MAX_HAVE_SHAS]:
        if is_valid_sha(item) and item not in seen:
            seen.add(item)
            unique.append(item)
    if not unique:
        return {'have': []}

    def check() -> list[str]:
        with _open_db(svc) as conn:
            if conn is None:
                return []
            tables = _tables(conn)
            col_cache: dict[str, set[str]] = {}
            single = _single_person_for(svc.engine, conn)
            return [
                sha for sha in unique
                if _resolve_authorized_sha_conn(
                    conn, svc, sha, tables=tables, col_cache=col_cache, single=single,
                ) is not None
            ]

    return {'have': await asyncio.to_thread(check)}


def _open_blob_at(path: Path, offset: int):
    handle = path.open('rb')
    try:
        if offset:
            handle.seek(offset)
    except BaseException:
        handle.close()
        raise
    return handle


def _write_and_flush(handle, piece: bytes) -> None:
    handle.write(piece)
    handle.flush()


def _flush_and_close_quietly(handle) -> None:
    if handle.closed:
        return
    try:
        with contextlib.suppress(OSError):
            handle.flush()
    finally:
        with contextlib.suppress(OSError):
            handle.close()


@op('blob_get')
async def _blob_get(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    from cognitrix.produced_files import storage

    svc = _sync()
    sha = args.get('sha')
    offset = args.get('offset', 0)
    length = args.get('length', 0)
    if not is_valid_sha(sha):
        raise CallError('missing', 'Blob not available.')
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise CallError('bad_request', 'Invalid blob offset.')
    if length is None:
        length = 0
    if isinstance(length, bool) or not isinstance(length, int) or length < 0:
        raise CallError('bad_request', 'Invalid blob length.')

    path = await asyncio.to_thread(resolve_authorized_sha, svc, sha, verify_host_hash=True)
    if path is None:
        raise CallError('missing', 'Blob not available.')
    try:
        total = (await asyncio.to_thread(path.stat)).st_size
    except OSError as exc:
        raise CallError('missing', 'Blob not available.') from exc
    if offset > total:
        raise CallError('bad_range', 'Requested offset is past end of blob.')

    max_bytes = max(storage.max_file_bytes(), 512 * 1024 * 1024)
    if total > max_bytes:
        raise CallError('refused', 'That file is too big to send.')
    remaining = total - offset if length == 0 else min(length, total - offset)

    channel = svc.channels.get(peer) if svc is not None else None
    compress = not bool(channel is not None and getattr(channel, 'supports_blobs', False))
    accepts_compress = _send_accepts_compress(send)

    try:
        handle = await asyncio.to_thread(_open_blob_at, path, offset)
    except OSError as exc:
        raise CallError('missing', 'Blob not available.') from exc

    sent = 0
    left = remaining
    try:
        while left > 0:
            try:
                piece = await asyncio.to_thread(handle.read, min(BLOB_CHUNK, left))
            except OSError as exc:
                raise CallError('interrupted', 'Could not read blob.') from exc
            if not piece:
                break
            left -= len(piece)
            sent += len(piece)
            await _call_send(
                send,
                {'d': base64.b64encode(piece).decode('ascii')},
                compress=compress,
                accepts_compress=accepts_compress,
            )
    finally:
        with contextlib.suppress(OSError):
            await asyncio.to_thread(handle.close)

    with contextlib.suppress(Exception):
        await asyncio.to_thread(touch_blob, sha, svc)
    return {'size': sent, 'total': total, 'sha': sha}


# ---------------------------------------------------------------------------
# Candidate peer ranking & resumable fetch_blob

def rank_peers(svc: Any, *, preferred: str = '', require_blobs: bool = True) -> list[str]:
    """Rank online peers: online mirror peers first, then ``preferred``
    (``made_on``/``runs_on``), then other online peers."""
    if svc is None or svc.engine is None:
        return []
    me = svc.home.identity().id
    members = {d['id'] for d in svc.engine.devices() if not d.get('removed_at')}
    online: list[str] = []
    for peer, channel in list(svc.channels.items()):
        if peer == me or peer not in members:
            continue
        if not getattr(channel, 'supports_calls', True):
            continue
        if require_blobs and not getattr(channel, 'supports_blobs', False):
            continue
        online.append(peer)

    def _is_mirror(peer: str) -> bool:
        fn = getattr(svc, 'is_peer_mirror', None)
        return bool(fn(peer)) if callable(fn) else False

    return sorted(online, key=lambda d: (not _is_mirror(d), d != preferred, d))


async def rank_peers_async(svc: Any, *, preferred: str = '', require_blobs: bool = True) -> list[str]:
    return await asyncio.to_thread(rank_peers, svc, preferred=preferred, require_blobs=require_blobs)


async def peers_having(svc: Any, sha: str, *, preferred: str = '') -> list[str]:
    """Return ranked online ``blobs-v1`` peers confirming they have ``sha`` on disk."""
    ranked = await rank_peers_async(svc, preferred=preferred, require_blobs=True)
    if not ranked:
        return []

    async def probe(peer: str) -> str | None:
        try:
            res = await svc.call(peer, 'blob_have', {'shas': [sha]}, timeout=HAVE_TIMEOUT_S)
        except Exception:  # noqa: BLE001
            return None
        have = res.get('have') if isinstance(res, dict) else None
        return peer if isinstance(have, list) and sha in have else None

    results = await asyncio.gather(*(probe(p) for p in ranked))
    return [p for p in results if p is not None]


async def peer_holders_for_shas(
    svc: Any,
    shas: Iterable[str],
    *,
    timeout: float = HAVE_TIMEOUT_S,
) -> dict[str, str]:
    """Return ``{sha: peer_id}`` for each sha confirmed on disk by at least one
    online ``blobs-v1`` peer (in ranked peer order)."""
    valid = list(dict.fromkeys(s for s in shas if is_valid_sha(s)))
    if not valid or svc is None or getattr(svc, 'engine', None) is None:
        return {}
    ranked = await rank_peers_async(svc, require_blobs=True)
    if not ranked:
        return {}
    holders: dict[str, str] = {}
    for i in range(0, len(valid), MAX_HAVE_SHAS):
        batch = [s for s in valid[i:i + MAX_HAVE_SHAS] if s not in holders]
        if not batch:
            continue

        async def _probe(peer: str, chunk: list[str]) -> tuple[str, list[str]]:
            try:
                res = await svc.call(peer, 'blob_have', {'shas': chunk}, timeout=timeout)
            except Exception:  # noqa: BLE001
                return peer, []
            have = res.get('have') if isinstance(res, dict) else None
            return peer, ([s for s in have if isinstance(s, str)] if isinstance(have, list) else [])

        results = await asyncio.gather(*(_probe(p, batch) for p in ranked))
        for peer, have in results:
            for s in have:
                if s not in holders:
                    holders[s] = peer
    return holders


async def shas_confirmed_on_peers(svc: Any, shas: Iterable[str]) -> set[str]:
    """Return the subset of ``shas`` confirmed on disk by at least one online
    ``blobs-v1`` peer via batched ``blob_have`` calls."""
    return set((await peer_holders_for_shas(svc, shas)).keys())


def part_path_for(dest: Path, sha: str) -> Path:
    return dest.with_name(f'.{dest.name}.{sha[:12]}.part')


def _prune_transfers(now: float | None = None) -> None:
    ts = time.monotonic() if now is None else now
    expired = [
        sha for sha, info in _TRANSFERS.items()
        if ts - float(info.get('updated_at') or 0.0) > TRANSFER_TTL_S
    ]
    for sha in expired:
        _TRANSFERS.pop(sha, None)
    if len(_TRANSFERS) > MAX_TRANSFERS:
        overflow = len(_TRANSFERS) - MAX_TRANSFERS
        oldest = sorted(_TRANSFERS.items(), key=lambda kv: float(kv[1].get('updated_at') or 0.0))[:overflow]
        for sha, _ in oldest:
            _TRANSFERS.pop(sha, None)
    stale_refs = [k for k, sha in _REF_TRANSFERS.items() if sha not in _TRANSFERS]
    for k in stale_refs:
        _REF_TRANSFERS.pop(k, None)
    if len(_REF_TRANSFERS) > MAX_TRANSFERS:
        overflow = len(_REF_TRANSFERS) - MAX_TRANSFERS
        for k in list(_REF_TRANSFERS)[:overflow]:
            _REF_TRANSFERS.pop(k, None)


def _get_transfer(sha: str, ref_table: str = '', ref_id: str = '') -> dict[str, Any] | None:
    transfer_sha = sha or (_REF_TRANSFERS.get((ref_table, ref_id), '') if ref_table and ref_id else '')
    if not transfer_sha:
        return None
    transfer = _TRANSFERS.get(transfer_sha)
    if transfer is None:
        if ref_table and ref_id:
            _REF_TRANSFERS.pop((ref_table, ref_id), None)
        return None
    updated = transfer.get('updated_at')
    if updated is not None and time.monotonic() - float(updated) > TRANSFER_TTL_S:
        _TRANSFERS.pop(transfer_sha, None)
        if ref_table and ref_id and _REF_TRANSFERS.get((ref_table, ref_id)) == transfer_sha:
            _REF_TRANSFERS.pop((ref_table, ref_id), None)
        return None
    return transfer


def _set_transfer(
    sha: str,
    *,
    state: str,
    progress: int,
    total: int,
    device_id: str,
    device_name: str,
    ref_table: str = '',
    ref_id: str = '',
    svc_id: int | None = None,
) -> None:
    now = time.monotonic()
    _TRANSFERS[sha] = {
        'state': state,
        'progress': int(progress),
        'total': int(total),
        'device_id': str(device_id or ''),
        'device_name': str(device_name or ''),
        'updated_at': now,
        'svc_id': svc_id,
    }
    if ref_table and ref_id:
        _REF_TRANSFERS[(ref_table, str(ref_id))] = sha
    _prune_transfers(now)


def _clear_transfer(sha: str, *, ref_table: str = '', ref_id: str = '') -> None:
    if sha:
        _TRANSFERS.pop(sha, None)
    if ref_table and ref_id:
        key = (ref_table, str(ref_id))
        if not sha or _REF_TRANSFERS.get(key) == sha:
            _REF_TRANSFERS.pop(key, None)


def _clear_transfers_for_service(svc: Any) -> None:
    key = id(svc)
    removed: set[str] = set()
    for sha, info in list(_TRANSFERS.items()):
        if info.get('svc_id') in (None, key):
            _TRANSFERS.pop(sha, None)
            removed.add(sha)
    for ref_key, sha in list(_REF_TRANSFERS.items()):
        if sha in removed or sha not in _TRANSFERS:
            _REF_TRANSFERS.pop(ref_key, None)


async def cleanup_after_legacy_fetch(
    dest: Path,
    sha: str = '',
    *,
    ref_table: str = '',
    ref_id: str = '',
) -> None:
    """Remove any orphaned ``.part`` file for ``dest`` and clear transfer state
    after a legacy RPC fallback succeeds."""
    shas: set[str] = set()
    if is_valid_sha(sha):
        shas.add(sha)
    if ref_table and ref_id:
        prior = _REF_TRANSFERS.get((ref_table, str(ref_id)), '')
        if prior:
            shas.add(prior)
    for candidate in shas:
        if is_valid_sha(candidate):
            part = part_path_for(dest, candidate)
            with contextlib.suppress(OSError):
                await asyncio.to_thread(part.unlink, missing_ok=True)
        _clear_transfer(candidate, ref_table=ref_table, ref_id=ref_id)
    if not shas and ref_table and ref_id:
        _clear_transfer('', ref_table=ref_table, ref_id=ref_id)


async def fetch_blob(
    sha: str,
    dest: Path,
    *,
    preferred: str = '',
    expected_size: int = 0,
    limit: int = 0,
    ref_table: str = '',
    ref_id: str = '',
    kind: str = '',
    svc: Any = None,
) -> int:
    """Resumably fetch ``sha`` into ``dest`` with multi-peer fallback and full
    SHA-256 verification before atomic ``os.replace``.

    - Persists ``.part`` across transient disconnects and resumes from ``.part`` size.
    - Deletes corrupt ``.part`` on SHA-256 mismatch.
    - Tracks live ``fetching`` / ``interrupted`` state + byte progress.
    - Ranks candidate peers: online mirror peers first, then ``preferred``, then
      any online peer confirming ``blob_have``.
    """
    from cognitrix.devices import files as group_files

    if not is_valid_sha(sha):
        raise CallError('bad_request', 'Invalid blob hash.')
    if group_files._serving.get():  # noqa: SLF001
        raise CallError('offline', 'Cannot fetch blobs while serving.')
    svc = _sync(svc)
    if svc is None or svc.engine is None:
        raise CallError('offline', 'This device is not in a device group.')

    lock_key = (sha, str(dest))
    entry = _FETCH_LOCKS.get(lock_key)
    if entry is None:
        entry = [asyncio.Lock(), 0]
        _FETCH_LOCKS[lock_key] = entry
    entry[1] += 1
    lock: asyncio.Lock = entry[0]

    try:
        async with lock:
            return await _fetch_blob_locked(
                svc,
                sha,
                dest,
                preferred=preferred,
                expected_size=expected_size,
                limit=limit,
                ref_table=ref_table,
                ref_id=ref_id,
                kind=kind,
            )
    finally:
        entry[1] -= 1
        if entry[1] <= 0 and _FETCH_LOCKS.get(lock_key) is entry:
            _FETCH_LOCKS.pop(lock_key, None)


def _reset_non_ready_blob_state(sha: str, state: str, *, svc: Any = None) -> None:
    if not sha:
        return
    with _open_db(svc) as conn:
        if conn is None:
            return
        conn.execute(
            "UPDATE syncblobs SET state = ? WHERE sha256 = ? AND state != 'ready'",
            (state, sha),
        )


async def _finalize_aborted_transfer(
    svc: Any,
    sha: str,
    part: Path,
    *,
    expected_size: int,
    peer: str,
    peer_name: str,
    ref_table: str,
    ref_id: str,
    kind: str,
    keep_part: bool,
) -> None:
    part_size = 0
    if keep_part and await asyncio.to_thread(part.is_file):
        with contextlib.suppress(OSError):
            part_size = (await asyncio.to_thread(part.stat)).st_size
    if keep_part and part_size > 0:
        _set_transfer(
            sha,
            state='interrupted',
            progress=part_size,
            total=expected_size,
            device_id=peer,
            device_name=peer_name,
            ref_table=ref_table,
            ref_id=ref_id,
            svc_id=id(svc) if svc is not None else None,
        )
        with contextlib.suppress(Exception):
            await asyncio.to_thread(
                record_local_blob, sha, expected_size, state='interrupted', kind=kind,
                ref_table=ref_table, ref_id=ref_id, svc=svc,
            )
    else:
        if not keep_part:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(part.unlink)
        _clear_transfer(sha, ref_table=ref_table, ref_id=ref_id)
        with contextlib.suppress(Exception):
            await asyncio.to_thread(_reset_non_ready_blob_state, sha, 'missing', svc=svc)


async def _fetch_blob_locked(
    svc: Any,
    sha: str,
    dest: Path,
    *,
    preferred: str,
    expected_size: int,
    limit: int,
    ref_table: str,
    ref_id: str,
    kind: str,
) -> int:
    if await asyncio.to_thread(dest.is_file):
        existing_sha = await asyncio.to_thread(file_sha256, dest)
        if existing_sha == sha:
            sz = (await asyncio.to_thread(dest.stat)).st_size
            await asyncio.to_thread(
                record_local_blob, sha, sz, state='ready', kind=kind, ref_table=ref_table, ref_id=ref_id, svc=svc,
            )
            _clear_transfer(sha, ref_table=ref_table, ref_id=ref_id)
            return sz

    candidates = await peers_having(svc, sha, preferred=preferred)
    if not candidates:
        online_any = await rank_peers_async(svc, preferred=preferred, require_blobs=False)
        if not online_any:
            raise CallError('offline', 'No other device is online.')
        raise CallError('missing', 'No online device has this blob.')

    await asyncio.to_thread(dest.parent.mkdir, parents=True, exist_ok=True)
    part = part_path_for(dest, sha)
    max_allowed = int(limit or 0)
    last_error: CallError | None = None

    for peer in candidates:
        peer_name = await asyncio.to_thread(svc.device_name, peer)
        retried_from_zero = False
        while True:
            offset = 0
            if await asyncio.to_thread(part.is_file):
                offset = (await asyncio.to_thread(part.stat)).st_size
                if (max_allowed > 0 and offset > max_allowed) or (expected_size > 0 and offset > expected_size):
                    with contextlib.suppress(OSError):
                        await asyncio.to_thread(part.unlink)
                    offset = 0

            _set_transfer(
                sha,
                state='fetching',
                progress=offset,
                total=expected_size,
                device_id=peer,
                device_name=peer_name,
                ref_table=ref_table,
                ref_id=ref_id,
                svc_id=id(svc),
            )
            await asyncio.to_thread(
                record_local_blob, sha, expected_size, state='fetching', kind=kind, ref_table=ref_table, ref_id=ref_id,
                svc=svc,
            )

            mode = 'ab' if offset > 0 else 'wb'
            handle = await asyncio.to_thread(part.open, mode)
            got = 0
            try:
                async def on_event(event: Any) -> None:
                    nonlocal got
                    data = event.get('d') if isinstance(event, dict) else None
                    if not isinstance(data, str):
                        return
                    try:
                        piece = base64.b64decode(data, validate=True)
                    except (ValueError, binascii.Error) as exc:
                        raise CallError('corrupt', 'Malformed blob chunk.') from exc
                    got += len(piece)
                    if max_allowed > 0 and offset + got > max_allowed:
                        raise CallError('refused', 'That file is too big.')
                    await asyncio.to_thread(_write_and_flush, handle, piece)
                    _set_transfer(
                        sha,
                        state='fetching',
                        progress=offset + got,
                        total=expected_size or (offset + got),
                        device_id=peer,
                        device_name=peer_name,
                        ref_table=ref_table,
                        ref_id=ref_id,
                        svc_id=id(svc),
                    )

                result = await svc.call(
                    peer,
                    'blob_get',
                    {'sha': sha, 'offset': offset, 'length': 0},
                    on_event=on_event,
                    timeout=IDLE_S,
                )
                try:
                    await asyncio.to_thread(handle.flush)
                finally:
                    if not handle.closed:
                        with contextlib.suppress(OSError):
                            await asyncio.to_thread(handle.close)

                size = result.get('size') if isinstance(result, dict) else None
                total = result.get('total') if isinstance(result, dict) else None
                returned_sha = result.get('sha') if isinstance(result, dict) else None
                if (
                    not isinstance(size, int) or isinstance(size, bool) or size != got
                    or not isinstance(total, int) or isinstance(total, bool) or offset + got != total
                    or returned_sha != sha
                ):
                    last_error = CallError('interrupted', 'The file arrived incomplete.')
                    await _finalize_aborted_transfer(
                        svc, sha, part, expected_size=total if isinstance(total, int) and not isinstance(total, bool) else expected_size,
                        peer=peer, peer_name=peer_name, ref_table=ref_table, ref_id=ref_id, kind=kind, keep_part=True,
                    )
                    break

                # Full SHA-256 verification before atomic commit.
                actual_sha = await asyncio.to_thread(file_sha256, part)
                if actual_sha != sha:
                    logger.warning('SHA-256 mismatch for blob %s from %s (got %s); deleting corrupt .part',
                                   sha[:12], peer, actual_sha[:12])
                    with contextlib.suppress(OSError):
                        await asyncio.to_thread(part.unlink)
                    if offset > 0 and not retried_from_zero:
                        retried_from_zero = True
                        continue
                    await _finalize_aborted_transfer(
                        svc, sha, part, expected_size=expected_size, peer=peer, peer_name=peer_name,
                        ref_table=ref_table, ref_id=ref_id, kind=kind, keep_part=False,
                    )
                    last_error = CallError('corrupt', 'Downloaded file failed SHA-256 verification.')
                    break

                await asyncio.to_thread(os.replace, part, dest)
                _clear_transfer(sha, ref_table=ref_table, ref_id=ref_id)
                await asyncio.to_thread(
                    record_local_blob, sha, total, state='ready', kind=kind, ref_table=ref_table, ref_id=ref_id, svc=svc,
                )
                return total

            except CallError as exc:
                await asyncio.to_thread(_flush_and_close_quietly, handle)
                last_error = exc
                if exc.code in ('offline', 'interrupted', 'timeout'):
                    await _finalize_aborted_transfer(
                        svc, sha, part, expected_size=expected_size, peer=peer, peer_name=peer_name,
                        ref_table=ref_table, ref_id=ref_id, kind=kind, keep_part=True,
                    )
                    break
                if exc.code == 'bad_range':
                    with contextlib.suppress(OSError):
                        await asyncio.to_thread(part.unlink)
                    if offset > 0 and not retried_from_zero:
                        offset = 0
                        retried_from_zero = True
                        continue
                    await _finalize_aborted_transfer(
                        svc, sha, part, expected_size=expected_size, peer=peer, peer_name=peer_name,
                        ref_table=ref_table, ref_id=ref_id, kind=kind, keep_part=False,
                    )
                    break
                if exc.code in ('refused', 'corrupt'):
                    await _finalize_aborted_transfer(
                        svc, sha, part, expected_size=expected_size, peer=peer, peer_name=peer_name,
                        ref_table=ref_table, ref_id=ref_id, kind=kind, keep_part=False,
                    )
                    if exc.code == 'refused':
                        raise
                    break
                await _finalize_aborted_transfer(
                    svc, sha, part, expected_size=expected_size, peer=peer, peer_name=peer_name,
                    ref_table=ref_table, ref_id=ref_id, kind=kind, keep_part=True,
                )
                break
            except BaseException:
                await asyncio.to_thread(_flush_and_close_quietly, handle)
                await _finalize_aborted_transfer(
                    svc, sha, part, expected_size=expected_size, peer=peer, peer_name=peer_name,
                    ref_table=ref_table, ref_id=ref_id, kind=kind, keep_part=True,
                )
                raise
            finally:
                if not handle.closed:
                    await asyncio.to_thread(_flush_and_close_quietly, handle)

    raise last_error or CallError('failed', 'Could not fetch blob from any online device.')


# ---------------------------------------------------------------------------
# Pre-click availability status

def _load_availability_cache(conn: sqlite3.Connection | None, svc: Any) -> dict[str, Any]:
    if conn is None:
        return {'pins': {}, 'blobs_by_sha': {}, 'blobs_by_ref': {}, 'device_names': {}, 'paired_pc_names': {}}
    pins: dict[tuple[str, str], set[str]] = {}
    for r in conn.execute('SELECT owner_id, ref_table, ref_id FROM syncpins').fetchall():
        rt, ri = str(r['ref_table'] or ''), str(r['ref_id'] or '')
        if rt and ri:
            pins.setdefault((rt, ri), set()).add(str(r['owner_id'] or ''))
    blobs_by_sha: dict[str, dict[str, Any]] = {}
    blobs_by_ref: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in conn.execute(
        'SELECT sha256, state, size, pinned_offline, ref_table, ref_id FROM syncblobs'
    ).fetchall():
        sha = str(r['sha256'] or '')
        rt = str(r['ref_table'] or '')
        ri = str(r['ref_id'] or '')
        entry = {
            'sha256': sha,
            'state': str(r['state'] or ''),
            'size': int(r['size'] or 0),
            'pinned_offline': int(r['pinned_offline'] or 0),
            'ref_table': rt,
            'ref_id': ri,
        }
        if sha:
            blobs_by_sha[sha] = entry
        if rt and ri:
            blobs_by_ref.setdefault((rt, ri), []).append(entry)
    paired_pc_names: dict[str, str] = {}
    with contextlib.suppress(sqlite3.Error):
        for r in conn.execute('SELECT id, name FROM paired_devices').fetchall():
            did = str(r['id'] or '')
            if did and r['name']:
                paired_pc_names[did] = str(r['name'])
    return {
        'pins': pins,
        'blobs_by_sha': blobs_by_sha,
        'blobs_by_ref': blobs_by_ref,
        'device_names': _device_names_conn(conn, svc),
        'paired_pc_names': paired_pc_names,
    }


def _is_pinned_from_cache(
    cache: dict[str, Any],
    *,
    sha256: str = '',
    ref_table: str = '',
    ref_id: str = '',
    owner_id: str = '',
) -> bool:
    pins = cache['pins']
    blobs_by_sha = cache['blobs_by_sha']
    blobs_by_ref = cache['blobs_by_ref']
    rid = str(ref_id or '')
    if ref_table and rid:
        owners = pins.get((ref_table, rid))
        if owners:
            if not owner_id or owner_id in owners or '' in owners:
                return True
        if any(b['pinned_offline'] for b in blobs_by_ref.get((ref_table, rid), ())):
            return True
        ref_blob = blobs_by_sha.get(f'ref:{ref_table}:{rid}')
        if ref_blob is not None and ref_blob['pinned_offline']:
            return True
    if sha256:
        b = blobs_by_sha.get(sha256)
        if b is not None and b['pinned_offline']:
            if not owner_id:
                return True
            if (b['ref_table'] == ref_table and b['ref_id'] == rid) or b['ref_table'] == '':
                return True
    return False


def _lookup_pages_head_meta_batch(conn: sqlite3.Connection, page_ids: list[str]) -> dict[str, dict[str, Any]]:
    tables = _tables(conn)
    if 'artifact_pages' not in tables or not page_ids:
        return {}
    uniq_ids = list(dict.fromkeys(str(pid) for pid in page_ids if pid))
    if not uniq_ids:
        return {}
    pages_by_id: dict[str, sqlite3.Row] = {}
    for i in range(0, len(uniq_ids), 500):
        chunk = uniq_ids[i:i + 500]
        marks = ', '.join('?' for _ in chunk)
        for row in conn.execute(
            f'SELECT id, version, head_version_id, size_bytes FROM artifact_pages WHERE id IN ({marks})',
            chunk,
        ).fetchall():
            pages_by_id[str(row['id'])] = row
    if not pages_by_id:
        return {}
    ver_by_id: dict[str, sqlite3.Row] = {}
    vers_by_page: dict[str, list[sqlite3.Row]] = {}
    if 'artifact_versions' in tables:
        found_ids = list(pages_by_id)
        for i in range(0, len(found_ids), 500):
            chunk = found_ids[i:i + 500]
            marks = ', '.join('?' for _ in chunk)
            for v in conn.execute(
                f'SELECT id, page_id, number, sha256, size_bytes, made_on, created '
                f'FROM artifact_versions WHERE page_id IN ({marks})',
                chunk,
            ).fetchall():
                vid = str(v['id'])
                ver_by_id[vid] = v
                vers_by_page.setdefault(str(v['page_id']), []).append(v)
    out: dict[str, dict[str, Any]] = {}
    for pid, page in pages_by_id.items():
        head_id = str(page['head_version_id'] or '')
        ver = ver_by_id.get(head_id) if head_id else None
        if ver is None:
            cand = vers_by_page.get(pid)
            if cand:
                ver = max(cand, key=lambda r: (int(r['number'] or 0), str(r['created'] or ''), str(r['id'])))
        if ver is None:
            out[pid] = {
                'version_id': head_id,
                'number': int(page['version'] or 1),
                'sha256': '',
                'size_bytes': int(page['size_bytes'] or 0),
                'made_on': '',
            }
        else:
            out[pid] = {
                'version_id': str(ver['id']),
                'number': int(ver['number'] or page['version'] or 1),
                'sha256': str(ver['sha256'] or ''),
                'size_bytes': int(ver['size_bytes'] or page['size_bytes'] or 0),
                'made_on': str(ver['made_on'] or ''),
            }
    return out


def _availability_conn(
    conn: sqlite3.Connection | None,
    ref_table: str,
    ref_id: str,
    *,
    sha256: str = '',
    made_on: str = '',
    local_exists: bool = False,
    size: int = 0,
    owner_id: str = '',
    online_mirrors: list[str] | None = None,
    cache: dict[str, Any] | None = None,
    svc: Any = None,
) -> dict[str, Any]:
    ref_table = str(ref_table or '')
    ref_id = str(ref_id or '')
    sha = str(sha256 or '')
    total = max(0, int(size or 0))
    if cache is not None:
        pinned = _is_pinned_from_cache(cache, sha256=sha, ref_table=ref_table, ref_id=ref_id, owner_id=owner_id)
        device_names: dict[str, str] | None = cache['device_names']
    else:
        pinned = _is_pinned_conn(conn, sha256=sha, ref_table=ref_table, ref_id=ref_id, owner_id=owner_id) if conn is not None else False
        device_names = _device_names_conn(conn, svc) if conn is not None else None

    me = svc.home.identity().id if svc is not None else ''
    my_name = svc.home.identity().name if svc is not None else ''

    if local_exists:
        return {
            'state': 'available_offline',
            'device_id': me,
            'device_name': my_name,
            'pinned_offline': pinned,
            'progress': total,
            'total': total,
        }

    transfer = _get_transfer(sha, ref_table, ref_id)
    if transfer is not None and transfer.get('state') in ('fetching', 'interrupted'):
        return {
            'state': transfer['state'],
            'device_id': str(transfer.get('device_id') or made_on or ''),
            'device_name': str(
                transfer.get('device_name') or (_resolve_device_name(svc, made_on, device_names) if made_on else '')
            ),
            'pinned_offline': pinned,
            'progress': int(transfer.get('progress') or 0),
            'total': int(transfer.get('total') or total),
        }

    if cache is not None:
        row = cache['blobs_by_sha'].get(sha) if sha else None
        if row is None and ref_table and ref_id:
            ref_rows = cache['blobs_by_ref'].get((ref_table, ref_id))
            row = ref_rows[0] if ref_rows else None
        if row is not None and row['state'] == 'interrupted':
            return {
                'state': 'interrupted',
                'device_id': str(made_on or ''),
                'device_name': _resolve_device_name(svc, made_on, device_names) if made_on else '',
                'pinned_offline': pinned,
                'progress': 0,
                'total': int(row['size'] or total),
            }
    elif conn is not None:
        row = None
        if sha:
            row = conn.execute('SELECT state, size FROM syncblobs WHERE sha256 = ?', (sha,)).fetchone()
        if row is None and ref_table and ref_id:
            row = conn.execute(
                'SELECT state, size FROM syncblobs WHERE ref_table = ? AND ref_id = ? LIMIT 1',
                (ref_table, ref_id),
            ).fetchone()
        if row is not None and str(row['state'] or '') == 'interrupted':
            return {
                'state': 'interrupted',
                'device_id': str(made_on or ''),
                'device_name': _resolve_device_name(svc, made_on, device_names) if made_on else '',
                'pinned_offline': pinned,
                'progress': 0,
                'total': int(row['size'] or total),
            }

    source_dev = str(made_on or '')
    if svc is not None and svc.engine is not None:
        if source_dev and source_dev in svc.channels:
            return {
                'state': 'remote_online',
                'device_id': source_dev,
                'device_name': _resolve_device_name(svc, source_dev, device_names),
                'pinned_offline': pinned,
                'progress': 0,
                'total': total,
            }
        mirrors = online_mirrors if online_mirrors is not None else [
            d for d in svc.channels if getattr(svc, 'is_peer_mirror', lambda _x: False)(d)
        ]
        if mirrors:
            m = sorted(mirrors)[0]
            return {
                'state': 'remote_online',
                'device_id': m,
                'device_name': _resolve_device_name(svc, m, device_names),
                'pinned_offline': pinned,
                'progress': 0,
                'total': total,
            }
        return {
            'state': 'remote_offline',
            'device_id': source_dev,
            'device_name': _resolve_device_name(svc, source_dev, device_names) if source_dev else '',
            'pinned_offline': pinned,
            'progress': 0,
            'total': total,
        }

    return {
        'state': 'remote_offline',
        'device_id': source_dev,
        'device_name': '',
        'pinned_offline': pinned,
        'progress': 0,
        'total': total,
    }


def availability_for(
    ref_table: str,
    ref_id: str,
    *,
    sha256: str = '',
    made_on: str = '',
    local_exists: bool = False,
    size: int = 0,
    owner_id: str = '',
    svc: Any = None,
) -> dict[str, Any]:
    """Return pre-click availability status:
    ``{state, device_id, device_name, pinned_offline, progress, total}``
    where ``state`` is one of ``available_offline``, ``remote_online``,
    ``remote_offline``, ``fetching``, or ``interrupted``.
    """
    svc = _sync(svc)
    with _open_db(svc) as conn:
        return _availability_conn(
            conn,
            ref_table,
            ref_id,
            sha256=sha256,
            made_on=made_on,
            local_exists=local_exists,
            size=size,
            owner_id=owner_id,
            svc=svc,
        )


def _is_paired(svc: Any) -> bool:
    return bool(svc is not None and getattr(svc, 'engine', None) is not None)


def _page_availability_conn(
    conn: sqlite3.Connection | None,
    page: Any,
    svc: Any,
    online_mirrors: list[str],
    *,
    cache: dict[str, Any] | None = None,
    head_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    pid = str(getattr(page, 'id', '') or '')
    owner_id = str(getattr(page, 'owner_id', '') or '')
    head_id = str(getattr(page, 'head_version_id', '') or '')
    version_num = int(getattr(page, 'version', 1) or 1)
    size = int(getattr(page, 'size_bytes', 0) or 0)
    sha = ''
    made_on = ''

    meta = head_meta if head_meta is not None else (_lookup_page_head_meta(conn, pid) if conn is not None else {})
    if meta:
        head_id = meta.get('version_id') or head_id
        version_num = int(meta.get('number') or version_num)
        sha = meta.get('sha256') or ''
        made_on = meta.get('made_on') or ''
        size = int(meta.get('size_bytes') or size)

    local_exists = False
    if head_id:
        vp = _version_path(pid, head_id, svc)
        if vp is not None and vp.is_file():
            local_exists = True
    if not local_exists:
        lp = _legacy_version_path(pid, version_num, svc)
        if lp is not None and lp.is_file():
            local_exists = True

    avail = _availability_conn(
        conn,
        'artifact_pages',
        pid,
        sha256=sha,
        made_on=made_on,
        local_exists=local_exists,
        size=size,
        owner_id=owner_id,
        online_mirrors=online_mirrors,
        cache=cache,
        svc=svc,
    )
    if not avail['pinned_offline'] and head_id:
        if cache is not None:
            if _is_pinned_from_cache(cache, sha256=sha, ref_table='artifact_versions', ref_id=head_id, owner_id=owner_id):
                avail['pinned_offline'] = True
        elif conn is not None and _is_pinned_conn(
            conn, sha256=sha, ref_table='artifact_versions', ref_id=head_id, owner_id=owner_id,
        ):
            avail['pinned_offline'] = True
    return avail


def page_availability(page: Any, *, svc: Any = None) -> dict[str, Any] | None:
    """Compute pre-click availability for an ``ArtifactPage``.

    Returns ``None`` on unpaired single-device installs so sync badges and Pin
    Offline controls stay hidden until the person pairs devices.
    """
    svc = _sync(svc)
    if not _is_paired(svc):
        return None
    online_mirrors = [d for d in svc.channels if getattr(svc, 'is_peer_mirror', lambda _x: False)(d)]
    with _open_db(svc) as conn:
        cache = _load_availability_cache(conn, svc)
        return _page_availability_conn(conn, page, svc, online_mirrors, cache=cache)


def pages_availability_batch(pages: list[Any], *, svc: Any = None) -> dict[str, dict[str, Any] | None]:
    """Compute pre-click availability for a list of ``ArtifactPage`` objects in one DB connection."""
    svc = _sync(svc)
    if not pages or not _is_paired(svc):
        return {str(getattr(p, 'id', '') or ''): None for p in pages}
    online_mirrors = [d for d in svc.channels if getattr(svc, 'is_peer_mirror', lambda _x: False)(d)]
    out: dict[str, dict[str, Any] | None] = {}
    with _open_db(svc) as conn:
        cache = _load_availability_cache(conn, svc)
        meta_by_page = (
            _lookup_pages_head_meta_batch(conn, [str(getattr(p, 'id', '') or '') for p in pages])
            if conn is not None
            else {}
        )
        for page in pages:
            pid = str(getattr(page, 'id', '') or '')
            out[pid] = _page_availability_conn(
                conn, page, svc, online_mirrors, cache=cache, head_meta=meta_by_page.get(pid, {}),
            )
    return out


def _lookup_paired_pc_name(
    conn: sqlite3.Connection | None,
    device_id: str,
    svc: Any,
    cache: dict[str, Any] | None = None,
) -> str:
    if not device_id:
        return ''
    if device_id.startswith('group:'):
        peer = device_id[len('group:'):]
        device_names = cache.get('device_names') if cache is not None else None
        return _resolve_device_name(svc, peer, device_names) if peer else ''
    if cache is not None:
        names = cache.get('paired_pc_names')
        if isinstance(names, dict) and device_id in names:
            return str(names[device_id] or '')
    if conn is not None:
        with contextlib.suppress(sqlite3.Error):
            r = conn.execute('SELECT name FROM paired_devices WHERE id = ? LIMIT 1', (device_id,)).fetchone()
            if r is not None and r['name']:
                return str(r['name'])
    return ''


def _produced_file_availability_conn(
    conn: sqlite3.Connection | None,
    row: Any,
    svc: Any,
    prod_root: Path,
    online_mirrors: list[str],
    *,
    cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    fid = str(getattr(row, 'id', '') or '')
    owner_id = str(getattr(row, 'owner_id', '') or '')
    sha = str(getattr(row, 'sha256', '') or '')
    made_on = str(getattr(row, 'made_on', '') or '')
    size = int(getattr(row, 'size_bytes', 0) or 0)
    source = str(getattr(row, 'source', '') or '')
    path = str(getattr(row, 'path', '') or '')
    pc_device_id = str(getattr(row, 'device_id', '') or '')
    me = svc.home.identity().id if svc is not None else ''
    is_local_origin = (not made_on) or (bool(me) and made_on == me)

    local_exists = False
    if getattr(row, 'stored', False) and getattr(row, 'storage_key', ''):
        stored = _resolve_under(prod_root, str(row.storage_key))
        local_exists = bool(stored is not None and stored.is_file())
    if not local_exists and is_local_origin and source == 'server' and path:
        local_exists = os.path.isfile(path)

    if not local_exists and is_local_origin and source == 'sandbox' and path:
        from cognitrix.common.sandbox_work import sandbox_available

        if sandbox_available():
            pinned = (
                _is_pinned_from_cache(cache, sha256=sha, ref_table='produced_files', ref_id=fid, owner_id=owner_id)
                if cache is not None
                else (
                    _is_pinned_conn(conn, sha256=sha, ref_table='produced_files', ref_id=fid, owner_id=owner_id)
                    if conn is not None
                    else False
                )
            )
            return {
                'state': 'remote_online',
                'device_id': me,
                'device_name': 'Sandbox',
                'pinned_offline': pinned,
                'progress': 0,
                'total': max(0, size),
            }
        avail = _availability_conn(
            conn,
            'produced_files',
            fid,
            sha256=sha,
            made_on=made_on,
            local_exists=False,
            size=size,
            owner_id=owner_id,
            online_mirrors=online_mirrors if is_valid_sha(sha) else [],
            cache=cache,
            svc=svc,
        )
        if avail.get('state') == 'remote_offline':
            avail['device_id'] = me
            avail['device_name'] = 'Sandbox'
        return avail

    if not local_exists and is_local_origin and source == 'pc' and path and pc_device_id:
        from cognitrix.computer.paired import FILES
        from cognitrix.computer.paired.hub import hub

        pc_conn = hub.get(pc_device_id)
        if pc_conn is not None:
            pc_reachable = (not pc_conn.paused) and (FILES in pc_conn.powers)
            pc_name = str(pc_conn.name or '')
        else:
            # When the paired-PC hub is not serving in this process, do not
            # assume the PC is offline — allow explicit fetch/relay attempts.
            pc_reachable = not hub.serving
            pc_name = _lookup_paired_pc_name(conn, pc_device_id, svc, cache)

        if pc_reachable:
            pinned = (
                _is_pinned_from_cache(cache, sha256=sha, ref_table='produced_files', ref_id=fid, owner_id=owner_id)
                if cache is not None
                else (
                    _is_pinned_conn(conn, sha256=sha, ref_table='produced_files', ref_id=fid, owner_id=owner_id)
                    if conn is not None
                    else False
                )
            )
            return {
                'state': 'remote_online',
                'device_id': pc_device_id,
                'device_name': pc_name,
                'pinned_offline': pinned,
                'progress': 0,
                'total': max(0, size),
            }

        # Paired PC is offline/paused/no-files: fall back to group peers only
        # when a valid SHA-256 exists for CAS recovery; otherwise report the
        # paired PC itself as remote_offline.
        avail = _availability_conn(
            conn,
            'produced_files',
            fid,
            sha256=sha,
            made_on=made_on,
            local_exists=False,
            size=size,
            owner_id=owner_id,
            online_mirrors=online_mirrors if is_valid_sha(sha) else [],
            cache=cache,
            svc=svc,
        )
        if avail.get('state') == 'remote_offline':
            avail['device_id'] = pc_device_id
            avail['device_name'] = pc_name
        return avail

    return _availability_conn(
        conn,
        'produced_files',
        fid,
        sha256=sha,
        made_on=made_on,
        local_exists=local_exists,
        size=size,
        owner_id=owner_id,
        online_mirrors=online_mirrors if (not is_local_origin or is_valid_sha(sha)) else [],
        cache=cache,
        svc=svc,
    )


def produced_file_availability(row: Any, *, svc: Any = None) -> dict[str, Any] | None:
    """Compute pre-click availability for a ``ProducedFile``.

    Returns ``None`` on unpaired single-device installs.
    """
    svc = _sync(svc)
    if not _is_paired(svc):
        return None
    online_mirrors = [d for d in svc.channels if getattr(svc, 'is_peer_mirror', lambda _x: False)(d)]
    prod_root = _produced_root(svc)
    with _open_db(svc) as conn:
        cache = _load_availability_cache(conn, svc)
        return _produced_file_availability_conn(conn, row, svc, prod_root, online_mirrors, cache=cache)


def produced_files_availability_batch(rows: list[Any], *, svc: Any = None) -> dict[str, dict[str, Any] | None]:
    """Compute pre-click availability for a list of ``ProducedFile`` rows in one DB connection."""
    svc = _sync(svc)
    if not rows or not _is_paired(svc):
        return {str(getattr(r, 'id', '') or ''): None for r in rows}
    online_mirrors = [d for d in svc.channels if getattr(svc, 'is_peer_mirror', lambda _x: False)(d)]
    prod_root = _produced_root(svc)
    out: dict[str, dict[str, Any] | None] = {}
    with _open_db(svc) as conn:
        cache = _load_availability_cache(conn, svc)
        for row in rows:
            out[str(getattr(row, 'id', '') or '')] = _produced_file_availability_conn(
                conn, row, svc, prod_root, online_mirrors, cache=cache,
            )
    return out


def _device_names_for_svc(svc: Any) -> dict[str, str]:
    with _open_db(svc) as conn:
        return _device_names_conn(conn, svc) if conn is not None else {}


def _lookup_page_shas(page_ids: list[str], svc: Any) -> dict[str, str]:
    if not page_ids:
        return {}
    with _open_db(svc) as conn:
        if conn is None:
            return {}
        meta = _lookup_pages_head_meta_batch(conn, page_ids)
        return {pid: str(info.get('sha256') or '') for pid, info in meta.items()}


async def _upgrade_remote_offline_from_peers(
    svc: Any,
    items: list[tuple[dict[str, Any] | None, str]],
) -> None:
    """When the originating device is offline and no mirror is online, check
    whether any connected ordinary ``blobs-v1`` peer already caches the blob."""
    if not _is_paired(svc) or not items:
        return
    offline = [
        (avail, sha)
        for avail, sha in items
        if isinstance(avail, dict) and avail.get('state') == 'remote_offline' and is_valid_sha(sha)
    ]
    if not offline:
        return
    holders = await peer_holders_for_shas(svc, [sha for _, sha in offline], timeout=min(HAVE_TIMEOUT_S, 2.0))
    if not holders:
        return
    device_names = await asyncio.to_thread(_device_names_for_svc, svc)
    for avail, sha in offline:
        peer = holders.get(sha)
        if peer:
            avail['state'] = 'remote_online'
            avail['device_id'] = peer
            avail['device_name'] = _resolve_device_name(svc, peer, device_names)


async def availability_for_async(
    ref_table: str,
    ref_id: str,
    *,
    sha256: str = '',
    made_on: str = '',
    local_exists: bool = False,
    size: int = 0,
    owner_id: str = '',
    svc: Any = None,
) -> dict[str, Any]:
    avail = await asyncio.to_thread(
        availability_for,
        ref_table,
        ref_id,
        sha256=sha256,
        made_on=made_on,
        local_exists=local_exists,
        size=size,
        owner_id=owner_id,
        svc=svc,
    )
    if avail.get('state') == 'remote_offline':
        await _upgrade_remote_offline_from_peers(_sync(svc), [(avail, str(sha256 or ''))])
    return avail


async def page_availability_async(page: Any, *, svc: Any = None) -> dict[str, Any] | None:
    avail = (
        await asyncio.to_thread(page_availability, page)
        if svc is None
        else await asyncio.to_thread(page_availability, page, svc=svc)
    )
    if isinstance(avail, dict) and avail.get('state') == 'remote_offline':
        active = _sync(svc)
        pid = str(getattr(page, 'id', '') or '')
        shas = await asyncio.to_thread(_lookup_page_shas, [pid], active) if pid else {}
        await _upgrade_remote_offline_from_peers(active, [(avail, shas.get(pid, ''))])
    return avail


async def pages_availability_batch_async(
    pages: list[Any], *, svc: Any = None,
) -> dict[str, dict[str, Any] | None]:
    if not pages:
        return {}
    avails = (
        await asyncio.to_thread(pages_availability_batch, pages)
        if svc is None
        else await asyncio.to_thread(pages_availability_batch, pages, svc=svc)
    )
    offline_pids = [
        pid for pid, a in avails.items()
        if isinstance(a, dict) and a.get('state') == 'remote_offline'
    ]
    if offline_pids:
        active = _sync(svc)
        if _is_paired(active):
            shas = await asyncio.to_thread(_lookup_page_shas, offline_pids, active)
            await _upgrade_remote_offline_from_peers(
                active,
                [(avails[pid], shas.get(pid, '')) for pid in offline_pids],
            )
    return avails


async def produced_file_availability_async(row: Any, *, svc: Any = None) -> dict[str, Any] | None:
    avail = (
        await asyncio.to_thread(produced_file_availability, row)
        if svc is None
        else await asyncio.to_thread(produced_file_availability, row, svc=svc)
    )
    if isinstance(avail, dict) and avail.get('state') == 'remote_offline':
        sha = str(getattr(row, 'sha256', '') or '')
        await _upgrade_remote_offline_from_peers(_sync(svc), [(avail, sha)])
    return avail


async def produced_files_availability_batch_async(
    rows: list[Any], *, svc: Any = None,
) -> dict[str, dict[str, Any] | None]:
    if not rows:
        return {}
    avails = (
        await asyncio.to_thread(produced_files_availability_batch, rows)
        if svc is None
        else await asyncio.to_thread(produced_files_availability_batch, rows, svc=svc)
    )
    offline_items = [
        (avails.get(str(getattr(r, 'id', '') or '')), str(getattr(r, 'sha256', '') or ''))
        for r in rows
        if isinstance(avails.get(str(getattr(r, 'id', '') or '')), dict)
        and avails[str(getattr(r, 'id', '') or '')].get('state') == 'remote_offline'
    ]
    if offline_items:
        await _upgrade_remote_offline_from_peers(_sync(svc), offline_items)
    return avails


# ---------------------------------------------------------------------------
# Eager background mirroring & Always-On Mirror LRU eviction

def schedule_mirror(svc: Any) -> None:
    """Coalesced background trigger for ``mirror_tick(svc)``."""
    if svc is None or getattr(svc, 'engine', None) is None or getattr(svc, '_closing', False):
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    key = id(svc)
    existing = _MIRROR_TASKS.get(key)
    if existing is not None and not existing.done():
        _MIRROR_RERUN.add(key)
        return

    async def runner() -> None:
        try:
            while True:
                _MIRROR_RERUN.discard(key)
                if getattr(svc, '_closing', False) or getattr(svc, 'engine', None) is None:
                    return
                try:
                    await mirror_tick(svc)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    logger.debug('Background blob mirror tick failed', exc_info=True)
                if key not in _MIRROR_RERUN:
                    return
                await asyncio.sleep(0.05)
        finally:
            if _MIRROR_TASKS.get(key) is asyncio.current_task():
                _MIRROR_TASKS.pop(key, None)
            _MIRROR_RERUN.discard(key)

    _MIRROR_TASKS[key] = asyncio.create_task(runner())


def schedule_mirror_if_running() -> None:
    svc = _sync()
    if svc is not None:
        schedule_mirror(svc)


async def cancel_mirror(svc: Any) -> None:
    key = id(svc)
    _MIRROR_RERUN.discard(key)
    task = _MIRROR_TASKS.pop(key, None)
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(BaseException):
            await task
    _MIRROR_LOCKS.pop(key, None)
    for k in [k for k in _THUMB_MISSES if k[0] == key]:
        _THUMB_MISSES.pop(k, None)
    _clear_transfers_for_service(svc)


def _mirror_lock(svc: Any) -> asyncio.Lock:
    key = id(svc)
    lock = _MIRROR_LOCKS.get(key)
    if lock is None:
        lock = _MIRROR_LOCKS[key] = asyncio.Lock()
    return lock


async def mirror_tick(svc: Any) -> dict[str, int]:
    """One mirroring pass:

    1. Non-mirror devices: eagerly pull latest ``ArtifactVersion`` sources
       ``<= 2 MiB``, ``ProducedFile`` thumbnails, and any locally
       ``pinned_offline=1`` items.
    2. Always-On Mirror devices (``svc.mirror_enabled()``): pull ``ProducedFile``
       thumbnails and locally ``pinned_offline=1`` items, then pull synced blobs
       (``ArtifactVersion``, ``ProducedFile``, ``Artifact``) within the single
       ``mirror_budget_mb`` window (so latest small pages obey the same budget
       and cannot download-then-evict thrash), then enforce LRU eviction
       respecting ``pinned_offline`` and deprioritizing sole-holder ``made_on``
       blobs.
    """
    stats = {'pulled': 0, 'thumbs': 0, 'evicted': 0}
    if svc is None or getattr(svc, 'engine', None) is None:
        return stats
    async with _mirror_lock(svc):
        if svc.engine is None:
            return stats
        is_mirror = bool(svc.mirror_enabled()) if callable(getattr(svc, 'mirror_enabled', None)) else False
        budget_mb = int(svc.mirror_budget_mb()) if callable(getattr(svc, 'mirror_budget_mb', None)) else DEFAULT_MIRROR_BUDGET_MB
        budget_bytes = max(MIN_MIRROR_BUDGET_MB, min(MAX_MIRROR_BUDGET_MB, budget_mb)) * 1024 * 1024

        if svc.channels:
            if not is_mirror:
                stats['pulled'] += await _pull_eager_small_pages(svc)
            stats['thumbs'] += await _pull_produced_thumbs(svc)
        stats['pulled'] += await _pull_pinned_items(svc)

        if is_mirror:
            confirmed: set[str] = set()
            probed_shas: set[str] = set()
            window_shas: set[str] = set()
            if svc.channels:
                local_unpinned_shas = await asyncio.to_thread(_collect_local_origin_unpinned_shas, svc)
                if local_unpinned_shas:
                    probed_shas.update(local_unpinned_shas)
                    confirmed = await shas_confirmed_on_peers(svc, local_unpinned_shas)
                pulled_now, window_shas = await _pull_mirror_all(
                    svc, budget_bytes, peer_confirmed_shas=confirmed,
                )
                stats['pulled'] += pulled_now
            else:
                _, _, window_shas = await asyncio.to_thread(
                    _collect_mirror_plan, svc, budget_bytes, peer_confirmed_shas=confirmed,
                )

            evicted_now, sole_over = await asyncio.to_thread(
                _evict_to_budget_report,
                svc,
                budget_bytes,
                peer_confirmed_shas=confirmed,
                preferred_shas=window_shas,
            )
            stats['evicted'] += evicted_now
            if sole_over and svc.channels:
                extra = [s for s in sole_over if s not in probed_shas]
                if extra:
                    more_confirmed = await shas_confirmed_on_peers(svc, extra)
                    if more_confirmed:
                        confirmed |= more_confirmed
                        evicted_more, _ = await asyncio.to_thread(
                            _evict_to_budget_report,
                            svc,
                            budget_bytes,
                            peer_confirmed_shas=confirmed,
                            preferred_shas=window_shas,
                        )
                        stats['evicted'] += evicted_more
    return stats


def _collect_latest_small_versions(svc: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    with _open_db(svc) as conn:
        if conn is None:
            return items
        tables = _tables(conn)
        if not ({'artifact_pages', 'artifact_versions'} <= tables):
            return items
        owner = str(svc.engine.owner or '')
        single = _single_person_for(svc.engine, conn)
        pages = conn.execute(
            'SELECT id, version, head_version_id FROM artifact_pages WHERE owner_id = ?',
            (owner,),
        ).fetchall()
        page_ids = [str(p['id']) for p in pages]
        meta_by_page = _lookup_pages_head_meta_batch(conn, page_ids)
        for pid in page_ids:
            meta = meta_by_page.get(pid) or {}
            vid = meta.get('version_id') or ''
            sha = meta.get('sha256') or ''
            size = int(meta.get('size_bytes') or 0)
            if not vid or size > EAGER_PAGE_MAX_BYTES:
                continue
            if not _row_syncs(svc.engine, conn, 'artifact_versions', vid, tables=tables, single=single):
                continue
            dest = _version_path(pid, vid, svc)
            if dest is None or dest.is_file():
                continue
            items.append({
                'page_id': pid,
                'version_id': vid,
                'number': int(meta.get('number') or 1),
                'sha256': sha,
                'size_bytes': size,
                'made_on': meta.get('made_on') or '',
                'dest': dest,
            })
    return items


async def _pull_eager_small_pages(svc: Any) -> int:
    from cognitrix.devices import files as group_files

    pulled = 0
    items = await asyncio.to_thread(_collect_latest_small_versions, svc)
    for item in items:
        if getattr(svc, '_closing', False) or getattr(svc, 'engine', None) is None or not svc.channels:
            break
        try:
            if is_valid_sha(item['sha256']):
                await fetch_blob(
                    item['sha256'],
                    item['dest'],
                    preferred=item['made_on'],
                    expected_size=item['size_bytes'],
                    limit=EAGER_PAGE_MAX_BYTES,
                    ref_table='artifact_versions',
                    ref_id=item['version_id'],
                    kind='artifact_page',
                    svc=svc,
                )
                pulled += 1
                continue
        except CallError as exc:
            if exc.code != 'missing':
                continue
            logger.debug('Blob fetch failed for page version %s: %s', item['version_id'], exc.message)
        # Fallback for legacy peers without blobs-v1 or versions lacking sha256
        if await group_files.fetch_page_version_legacy(
            item['page_id'], item['version_id'], item['number'], item['made_on'], item['dest'],
            sha=item['sha256'], limit=EAGER_PAGE_MAX_BYTES, svc=svc,
        ):
            pulled += 1
    return pulled


def _collect_missing_thumbs(svc: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    me = svc.home.identity().id
    owner = str(svc.engine.owner or '')
    now = time.monotonic()
    svc_id = id(svc)
    with _open_db(svc) as conn:
        if conn is None:
            return items
        tables = _tables(conn)
        if 'produced_files' not in tables:
            return items
        single = _single_person_for(svc.engine, conn)
        rows = conn.execute(
            'SELECT id, owner_id, name, made_on, thumb_key FROM produced_files WHERE owner_id = ?',
            (owner,),
        ).fetchall()
        prod_root = _produced_root(svc)
        for row in rows:
            fid = str(row['id'])
            made_on = str(row['made_on'] or '')
            if not made_on or made_on == me:
                continue
            if not _row_syncs(svc.engine, conn, 'produced_files', fid, tables=tables, single=single):
                continue
            if row['thumb_key']:
                tp = _resolve_under(prod_root, str(row['thumb_key']))
                if tp is not None and tp.is_file():
                    continue
            missed = _THUMB_MISSES.get((svc_id, fid))
            if missed is not None and now - missed < THUMB_MISS_S:
                continue
            items.append({'id': fid, 'owner_id': owner, 'made_on': made_on})
    return items


async def _pull_produced_thumbs(svc: Any) -> int:
    from cognitrix.devices import files as group_files
    from cognitrix.produced_files import storage

    pulled = 0
    svc_id = id(svc)
    items = await asyncio.to_thread(_collect_missing_thumbs, svc)
    if not items:
        return 0
    prod_root = await asyncio.to_thread(_produced_root, svc)
    for item in items:
        fid = item['id']
        thumb_key = f'{storage.folder_key(item["owner_id"], fid)}/thumb.jpg'
        dest = await asyncio.to_thread(_resolve_under, prod_root, thumb_key)
        if dest is None:
            continue
        ok = await group_files.fetch_produced_thumb_into(fid, item['made_on'], dest, svc=svc)
        if ok:
            _THUMB_MISSES.pop((svc_id, fid), None)
            await asyncio.to_thread(_update_produced_local, svc, fid, {'thumb_key': thumb_key})
            pulled += 1
        else:
            if len(_THUMB_MISSES) > 4096:
                _THUMB_MISSES.clear()
            _THUMB_MISSES[(svc_id, fid)] = time.monotonic()
    return pulled


_PRODUCED_LOCAL_COLS = frozenset({'stored', 'storage_key', 'thumb_key'})


def _update_produced_local(svc: Any, file_id: str, fields: dict[str, Any]) -> None:
    """Update local-only columns on ``produced_files`` (never triggers sync traffic)."""
    clean = {k: v for k, v in fields.items() if k in _PRODUCED_LOCAL_COLS}
    if not clean:
        return
    with _open_db(svc) as conn:
        if conn is None:
            return
        sets = ', '.join(f'"{k}" = ?' for k in clean)
        conn.execute(f'UPDATE produced_files SET {sets} WHERE id = ?', [*clean.values(), str(file_id)])


def _collect_pinned_missing(svc: Any) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    owner = str(svc.engine.owner or '')
    with _open_db(svc) as conn:
        if conn is None:
            return tasks
        tables = _tables(conn)
        single = _single_person_for(svc.engine, conn)
        prod_root = _produced_root(svc)
        pinned_pairs: list[tuple[str, str]] = []
        for pr in conn.execute(
            "SELECT ref_table, ref_id FROM syncpins WHERE owner_id = '' OR owner_id = ?",
            (owner,),
        ).fetchall():
            pinned_pairs.append((str(pr['ref_table'] or ''), str(pr['ref_id'] or '')))
        for pr in conn.execute(
            'SELECT sha256, ref_table, ref_id FROM syncblobs WHERE pinned_offline = 1'
        ).fetchall():
            rt = str(pr['ref_table'] or '')
            ri = str(pr['ref_id'] or '')
            if rt and ri:
                pinned_pairs.append((rt, ri))
        seen: set[tuple[str, str]] = set()
        for rt, ri in pinned_pairs:
            if not rt or not ri or (rt, ri) in seen:
                continue
            seen.add((rt, ri))
            if rt == 'artifact_pages' and {'artifact_pages', 'artifact_versions'} <= tables:
                meta = _lookup_page_head_meta(conn, ri)
                vid = meta.get('version_id') or ''
                if not vid or not _row_syncs(svc.engine, conn, 'artifact_versions', vid, tables=tables, single=single):
                    continue
                dest = _version_path(ri, vid, svc)
                if dest is not None and not dest.is_file():
                    tasks.append({
                        'kind': 'artifact_version',
                        'page_id': ri,
                        'version_id': vid,
                        'number': int(meta.get('number') or 1),
                        'sha256': meta.get('sha256') or '',
                        'size_bytes': int(meta.get('size_bytes') or 0),
                        'made_on': meta.get('made_on') or '',
                        'dest': dest,
                    })
            elif rt == 'artifact_versions' and {'artifact_pages', 'artifact_versions'} <= tables:
                row = conn.execute(
                    'SELECT av.id, av.page_id, av.number, av.sha256, av.size_bytes, av.made_on, ap.owner_id '
                    'FROM artifact_versions av JOIN artifact_pages ap ON ap.id = av.page_id WHERE av.id = ?',
                    (ri,),
                ).fetchone()
                if row is None or str(row['owner_id'] or '') != owner \
                        or not _row_syncs(svc.engine, conn, 'artifact_versions', ri, tables=tables, single=single):
                    continue
                dest = _version_path(str(row['page_id']), ri, svc)
                if dest is not None and not dest.is_file():
                    tasks.append({
                        'kind': 'artifact_version',
                        'page_id': str(row['page_id']),
                        'version_id': ri,
                        'number': int(row['number'] or 1),
                        'sha256': str(row['sha256'] or ''),
                        'size_bytes': int(row['size_bytes'] or 0),
                        'made_on': str(row['made_on'] or ''),
                        'dest': dest,
                    })
            elif rt == 'produced_files' and 'produced_files' in tables:
                pf_cols = _table_columns(conn, 'produced_files')
                sha_sel = 'sha256' if 'sha256' in pf_cols else "'' AS sha256"
                row = conn.execute(
                    f'SELECT id, owner_id, name, {sha_sel}, size_bytes, kind, made_on, stored, storage_key, source, path '
                    'FROM produced_files WHERE id = ? AND owner_id = ?',
                    (ri, owner),
                ).fetchone()
                if row is None:
                    continue
                me = svc.home.identity().id
                made_on = str(row['made_on'] or '')
                is_local_origin = (not made_on) or (bool(me) and made_on == me)
                source = str(row['source'] or '')
                path = str(row['path'] or '')
                if not is_local_origin and not _row_syncs(svc.engine, conn, 'produced_files', ri, tables=tables, single=single):
                    continue
                if row['stored'] and row['storage_key']:
                    p = _resolve_under(prod_root, str(row['storage_key']))
                    if p is not None and p.is_file():
                        continue
                if is_local_origin and source == 'server' and path and os.path.isfile(path):
                    continue
                tasks.append({
                    'kind': 'produced_file',
                    'id': ri,
                    'owner_id': owner,
                    'name': str(row['name'] or 'file'),
                    'sha256': str(row['sha256'] or ''),
                    'size_bytes': int(row['size_bytes'] or 0),
                    'file_kind': str(row['kind'] or ''),
                    'made_on': made_on,
                    'source': source,
                    'path': path,
                    'is_local_origin': is_local_origin,
                })
    return tasks


async def _pull_pinned_local_produced_file(svc: Any, item: dict[str, Any]) -> bool:
    """Cache a pinned locally originated sandbox or paired-PC file through
    ``produced_files.service.local_path`` without requiring group peers."""
    from cognitrix.produced_files import service
    from cognitrix.produced_files.models import ProducedFile

    app_db = service._sqlite_db_path()  # noqa: SLF001
    svc_db = str(getattr(getattr(svc, 'engine', None), 'db_path', '') or '')
    if app_db and svc_db and os.path.realpath(app_db) != os.path.realpath(svc_db):
        return False
    fid = str(item['id'])
    try:
        row = await ProducedFile.get(fid)
    except Exception:  # noqa: BLE001
        logger.debug('Could not load pinned produced file %s', fid, exc_info=True)
        return False
    if row is None or str(getattr(row, 'owner_id', '') or '') != str(item.get('owner_id') or ''):
        return False
    try:
        path = await service.local_path(row)
    except Exception:  # noqa: BLE001
        logger.debug('Local pinned pull failed for produced file %s', fid, exc_info=True)
        return False
    return bool(path is not None and await asyncio.to_thread(path.is_file))


async def _pull_pinned_items(svc: Any) -> int:
    from cognitrix.artifact_pages import store
    from cognitrix.devices import files as group_files
    from cognitrix.produced_files import storage

    pulled = 0
    items = await asyncio.to_thread(_collect_pinned_missing, svc)
    if not items:
        return 0
    prod_root = await asyncio.to_thread(_produced_root, svc)
    for item in items:
        if getattr(svc, '_closing', False) or getattr(svc, 'engine', None) is None:
            break
        if item['kind'] == 'artifact_version':
            if not svc.channels:
                continue
            try:
                if is_valid_sha(item['sha256']):
                    await fetch_blob(
                        item['sha256'],
                        item['dest'],
                        preferred=item['made_on'],
                        expected_size=item['size_bytes'],
                        limit=store.MAX_BYTES,
                        ref_table='artifact_versions',
                        ref_id=item['version_id'],
                        kind='artifact_page',
                        svc=svc,
                    )
                    pulled += 1
                    continue
            except CallError as exc:
                if exc.code != 'missing':
                    continue
            if await group_files.fetch_page_version_legacy(
                item['page_id'], item['version_id'], item['number'], item['made_on'], item['dest'],
                sha=item['sha256'], svc=svc,
            ):
                pulled += 1
        elif item['kind'] == 'produced_file':
            if item.get('is_local_origin') and item.get('source') in ('sandbox', 'pc') and item.get('path'):
                if await _pull_pinned_local_produced_file(svc, item):
                    pulled += 1
                    continue
            if not svc.channels:
                continue
            key = f"{storage.folder_key(item['owner_id'], item['id'])}/file/{storage.safe_name(item['name'])}"
            dest = await asyncio.to_thread(_resolve_under, prod_root, key)
            if dest is None:
                continue
            ok = await _pull_one_produced_file(svc, item, key, dest)
            if ok:
                pulled += 1
    return pulled


async def _pull_one_produced_file(svc: Any, item: dict[str, Any], key: str, dest: Path, *, max_bytes: int = 0) -> int:
    from cognitrix.devices import files as group_files
    from cognitrix.produced_files import storage

    sha = str(item.get('sha256') or '')
    limit = storage.max_file_bytes()
    if max_bytes > 0:
        limit = min(limit, max_bytes)
    if is_valid_sha(sha):
        try:
            got = await fetch_blob(
                sha,
                dest,
                preferred=str(item.get('made_on') or ''),
                expected_size=int(item.get('size_bytes') or 0),
                limit=limit,
                ref_table='produced_files',
                ref_id=str(item['id']),
                kind=str(item.get('file_kind') or ''),
                svc=svc,
            )
            await asyncio.to_thread(_update_produced_local, svc, str(item['id']), {'stored': 1, 'storage_key': key})
            return got or 1
        except CallError as exc:
            if exc.code != 'missing':
                return 0
            logger.debug('Blob fetch failed for produced file %s: %s', item['id'], exc.message)

    # Legacy RPC fallback when peer lacks blobs-v1 or row lacks sha256
    for peer in await rank_peers_async(svc, preferred=str(item.get('made_on') or ''), require_blobs=False):
        try:
            got = await group_files.receive_from_service(
                svc, peer, 'produced_file', {'id': str(item['id'])}, dest, limit,
            )
            await cleanup_after_legacy_fetch(dest, sha, ref_table='produced_files', ref_id=str(item['id']))
            digest = await asyncio.to_thread(file_sha256, dest)
            await asyncio.to_thread(
                record_local_blob, digest, got, state='ready', kind=str(item.get('file_kind') or ''),
                ref_table='produced_files', ref_id=str(item['id']), svc=svc,
            )
            await asyncio.to_thread(_update_produced_local, svc, str(item['id']), {'stored': 1, 'storage_key': key})
            return got or 1
        except CallError:
            continue
    return 0


def _artifact_origin_conn(conn: sqlite3.Connection, artifact_id: str, tables: set[str]) -> str:
    """Return the originating device id for an ``artifacts`` row from ``syncstate``/``synclog``,
    or ``''`` when the row has no sync metadata (created locally)."""
    if not artifact_id:
        return ''
    if 'syncstate' in tables:
        row = conn.execute(
            "SELECT fields FROM syncstate WHERE tbl = 'artifacts' AND row_id = ?",
            (artifact_id,),
        ).fetchone()
        if row is not None and row['fields']:
            with contextlib.suppress(ValueError, TypeError):
                fields = json.loads(row['fields'])
                if isinstance(fields, dict):
                    for col in ('storage_key', 'sha256', 'created_at', 'session_id'):
                        entry = fields.get(col)
                        if isinstance(entry, list) and len(entry) >= 3 and entry[2]:
                            return str(entry[2])
                    for entry in fields.values():
                        if isinstance(entry, list) and len(entry) >= 3 and entry[2]:
                            return str(entry[2])
    if 'synclog' in tables:
        row = conn.execute(
            "SELECT origin FROM synclog WHERE tbl = 'artifacts' AND row_id = ? ORDER BY seq ASC LIMIT 1",
            (artifact_id,),
        ).fetchone()
        if row is not None and row['origin']:
            return str(row['origin'])
    return ''


def _all_pinned_sets_conn(conn: sqlite3.Connection) -> tuple[set[str], set[str], set[str], set[str], set[str]]:
    pinned_pages, page_shas = _pinned_ref_ids_conn(conn, 'artifact_pages')
    pinned_vers, ver_shas = _pinned_ref_ids_conn(conn, 'artifact_versions')
    pinned_pfs, pf_shas = _pinned_ref_ids_conn(conn, 'produced_files')
    pinned_arts, art_shas = _pinned_ref_ids_conn(conn, 'artifacts')
    return pinned_pages, pinned_vers, pinned_pfs, pinned_arts, (page_shas | ver_shas | pf_shas | art_shas)


def _scan_ready_blobs_conn(conn: sqlite3.Connection, svc: Any) -> tuple[list[dict[str, Any]], int]:
    """Scan ``syncblobs WHERE state = 'ready'`` and resolve every synced,
    owner-owned on-disk reference across ``artifact_versions``, ``produced_files``,
    and ``artifacts``. Returns ``(entries, total_disk_bytes)``."""
    me = svc.home.identity().id
    owner = str(svc.engine.owner or '')
    tables = _tables(conn)
    single = _single_person_for(svc.engine, conn)
    rows = conn.execute(
        "SELECT sha256, size, state, pinned_offline, last_used, kind, ref_table, ref_id "
        "FROM syncblobs WHERE state = 'ready'"
    ).fetchall()
    if not rows:
        return [], 0

    pinned_pages, pinned_vers, pinned_pfs, pinned_arts, pinned_shas = _all_pinned_sets_conn(conn)
    entries: list[dict[str, Any]] = []
    total = 0
    prod_root = _produced_root(svc)
    img_root = _images_root(svc)
    ver_cols = _table_columns(conn, 'artifact_versions') if 'artifact_versions' in tables else set()
    pf_cols = _table_columns(conn, 'produced_files') if 'produced_files' in tables else set()
    art_cols = _table_columns(conn, 'artifacts') if 'artifacts' in tables else set()
    ver_created_sel = 'av.created' if 'created' in ver_cols else "'' AS created"
    pf_created_sel = 'created' if 'created' in pf_cols else "'' AS created"
    pf_sha_sel = 'sha256' if 'sha256' in pf_cols else "'' AS sha256"
    art_created_sel = 'created_at' if 'created_at' in art_cols else "'' AS created_at"
    art_run_sel = 'run_id' if 'run_id' in art_cols else 'NULL AS run_id'

    for row in rows:
        sha = str(row['sha256'] or '')
        if not sha or sha.startswith('ref:'):
            continue
        rt = str(row['ref_table'] or '')
        ri = str(row['ref_id'] or '')
        pinned = bool(row['pinned_offline']) or sha in pinned_shas
        paths: list[Path] = []
        pf_ids_to_clear: list[str] = []
        ver_ids: list[str] = []
        page_ids: list[str] = []
        art_ids: list[str] = []
        recency_keys: list[tuple[str, str]] = []
        is_local_origin = False

        if {'artifact_versions', 'artifact_pages'} <= tables:
            vrows = list(conn.execute(
                f'SELECT av.id, av.page_id, av.number, av.made_on, av.sha256, {ver_created_sel}, ap.owner_id '
                'FROM artifact_versions av '
                'JOIN artifact_pages ap ON ap.id = av.page_id '
                'WHERE av.sha256 = ?',
                (sha,),
            ).fetchall())
            seen_vids = {str(vr['id']) for vr in vrows}
            if rt == 'artifact_versions' and ri and ri not in seen_vids:
                extra_vr = conn.execute(
                    f'SELECT av.id, av.page_id, av.number, av.made_on, av.sha256, {ver_created_sel}, ap.owner_id '
                    'FROM artifact_versions av '
                    'JOIN artifact_pages ap ON ap.id = av.page_id '
                    'WHERE av.id = ?',
                    (ri,),
                ).fetchone()
                if extra_vr is not None and (not extra_vr['sha256'] or str(extra_vr['sha256']) == sha):
                    vrows.append(extra_vr)
            for vr in vrows:
                if str(vr['owner_id'] or '') != owner:
                    continue
                vid, pid = str(vr['id']), str(vr['page_id'])
                if not _row_syncs(svc.engine, conn, 'artifact_versions', vid, tables=tables, single=single):
                    continue
                vp = _version_path(pid, vid, svc)
                if vp is not None and vp.is_file():
                    paths.append(vp)
                    ver_ids.append(vid)
                    page_ids.append(pid)
                    recency_keys.append((str(vr['created'] or ''), vid))
                    if pid in pinned_pages or vid in pinned_vers:
                        pinned = True
                    made_on = str(vr['made_on'] or '')
                    if not made_on or made_on == me:
                        is_local_origin = True

        if 'produced_files' in tables:
            prows = []
            if 'sha256' in pf_cols:
                prows.extend(conn.execute(
                    f'SELECT id, owner_id, made_on, sha256, stored, storage_key, thumb_key, {pf_created_sel} '
                    'FROM produced_files WHERE sha256 = ?',
                    (sha,),
                ).fetchall())
            seen_fids = {str(pr['id']) for pr in prows}
            if rt == 'produced_files' and ri and ri not in seen_fids:
                extra_pr = conn.execute(
                    f'SELECT id, owner_id, made_on, {pf_sha_sel}, stored, storage_key, thumb_key, {pf_created_sel} '
                    'FROM produced_files WHERE id = ?',
                    (ri,),
                ).fetchone()
                if extra_pr is not None and (not extra_pr['sha256'] or str(extra_pr['sha256']) == sha):
                    prows.append(extra_pr)
            for pr in prows:
                if str(pr['owner_id'] or '') != owner:
                    continue
                fid = str(pr['id'])
                if not _row_syncs(svc.engine, conn, 'produced_files', fid, tables=tables, single=single):
                    continue
                if pr['stored'] and pr['storage_key']:
                    sp = _resolve_under(prod_root, str(pr['storage_key']))
                    if sp is not None and sp.is_file():
                        paths.append(sp)
                        pf_ids_to_clear.append(fid)
                        recency_keys.append((str(pr['created'] or ''), fid))
                        if fid in pinned_pfs:
                            pinned = True
                        made_on = str(pr['made_on'] or '')
                        if not made_on or made_on == me:
                            is_local_origin = True

        if 'artifacts' in tables:
            art_rows = []
            if 'sha256' in art_cols:
                art_rows.extend(conn.execute(
                    f'SELECT id, user_id, {art_run_sel}, storage_key, {art_created_sel} '
                    'FROM artifacts WHERE sha256 = ?',
                    (sha,),
                ).fetchall())
            if rt == 'artifacts' and ri:
                ar = conn.execute(
                    f'SELECT id, user_id, {art_run_sel}, storage_key, {art_created_sel} '
                    'FROM artifacts WHERE id = ?',
                    (ri,),
                ).fetchone()
                if ar is not None:
                    art_rows.append(ar)
            seen_aids: set[str] = set()
            for ar in art_rows:
                aid = str(ar['id'] or '')
                if aid and aid in seen_aids:
                    continue
                if aid:
                    seen_aids.add(aid)
                if ar['run_id'] is not None or str(ar['user_id'] or '') != owner:
                    continue
                if not _row_syncs(svc.engine, conn, 'artifacts', aid, tables=tables, single=single):
                    continue
                if ar['storage_key']:
                    ip = _resolve_under(img_root, str(ar['storage_key']))
                    if ip is not None and ip.is_file():
                        paths.append(ip)
                        art_ids.append(aid)
                        recency_keys.append((str(ar['created_at'] or ''), aid))
                        if aid in pinned_arts:
                            pinned = True
                        origin = _artifact_origin_conn(conn, aid, tables)
                        if not origin or origin == me:
                            is_local_origin = True

        uniq_paths = list(dict.fromkeys(paths))
        if not uniq_paths:
            continue
        disk_size = 0
        for p in uniq_paths:
            with contextlib.suppress(OSError):
                disk_size += p.stat().st_size
        size = disk_size or int(row['size'] or 0)
        total += size
        created_key, sort_id_key = max(recency_keys) if recency_keys else ('', '')
        entries.append({
            'sha': sha,
            'size': size,
            'pinned': pinned,
            'is_local_origin': is_local_origin,
            'last_used': float(row['last_used'] or 0.0),
            'created': created_key,
            'sort_id': sort_id_key,
            'paths': uniq_paths,
            'pf_ids': list(dict.fromkeys(pf_ids_to_clear)),
            'ver_ids': list(dict.fromkeys(ver_ids)),
            'page_ids': list(dict.fromkeys(page_ids)),
            'art_ids': list(dict.fromkeys(art_ids)),
        })

    return entries, total


def _collect_local_origin_unpinned_shas(svc: Any) -> list[str]:
    """Return valid SHAs of locally-present, unpinned, synced local-origin blobs
    so ``mirror_tick`` can probe peer confirmation once and keep selection and
    eviction aligned."""
    if svc is None or getattr(svc, 'engine', None) is None:
        return []
    with _open_db(svc) as conn:
        if conn is None:
            return []
        entries, _ = _scan_ready_blobs_conn(conn, svc)
        return [e['sha'] for e in entries if not e['pinned'] and e['is_local_origin'] and is_valid_sha(e['sha'])]


def _collect_mirror_plan(
    svc: Any,
    budget_bytes: int,
    *,
    peer_confirmed_shas: set[str] | frozenset[str] | None = None,
) -> tuple[list[dict[str, Any]], int, set[str]]:
    """Collect synced blobs missing locally on a mirror device that fit inside the
    newest ``budget_bytes`` window (preventing infinite download-then-evict thrashing).

    Reserves on-disk space in ``used`` for every local blob eviction cannot drop
    (pinned blobs of any size, including > ``budget_bytes``, and unconfirmed
    sole-holder local-origin blobs). Returns ``(missing_items, remaining_budget_bytes, window_shas)``.
    """
    all_entries: list[dict[str, Any]] = []
    owner = str(svc.engine.owner or '')
    me = svc.home.identity().id
    confirmed = set(peer_confirmed_shas or ())
    with _open_db(svc) as conn:
        if conn is None:
            return [], budget_bytes, set()
        tables = _tables(conn)
        single = _single_person_for(svc.engine, conn)
        pinned_pages, pinned_vers, pinned_pfs, pinned_arts, pinned_shas = _all_pinned_sets_conn(conn)

        ref_to_sha: dict[tuple[str, str], str] = {}
        for srow in conn.execute(
            "SELECT sha256, ref_table, ref_id FROM syncblobs "
            "WHERE state = 'ready' AND ref_table != '' AND ref_id != ''"
        ).fetchall():
            s = str(srow['sha256'] or '')
            if s and not s.startswith('ref:'):
                ref_to_sha.setdefault((str(srow['ref_table']), str(srow['ref_id'])), s)

        # 1. All synced ArtifactVersions
        if {'artifact_pages', 'artifact_versions'} <= tables:
            rows = conn.execute(
                'SELECT av.id, av.page_id, av.number, av.sha256, av.size_bytes, av.made_on, av.created '
                'FROM artifact_versions av '
                'JOIN artifact_pages ap ON ap.id = av.page_id '
                'WHERE ap.owner_id = ?',
                (owner,),
            ).fetchall()
            for row in rows:
                vid = str(row['id'])
                pid = str(row['page_id'])
                if not _row_syncs(svc.engine, conn, 'artifact_versions', vid, tables=tables, single=single):
                    continue
                dest = _version_path(pid, vid, svc)
                if dest is None:
                    continue
                sha = str(row['sha256'] or '') or ref_to_sha.get(('artifact_versions', vid), '')
                size = int(row['size_bytes'] or 0)
                local = dest.is_file()
                actual_size = size
                if local:
                    with contextlib.suppress(OSError):
                        actual_size = dest.stat().st_size
                pinned = pid in pinned_pages or vid in pinned_vers or bool(sha and sha in pinned_shas)
                made_on = str(row['made_on'] or '')
                is_local_origin = not made_on or made_on == me
                if not local and (pinned or actual_size > budget_bytes):
                    continue
                all_entries.append({
                    'kind': 'artifact_version',
                    'page_id': pid,
                    'version_id': vid,
                    'number': int(row['number'] or 1),
                    'sha256': sha,
                    'size_bytes': actual_size,
                    'made_on': made_on,
                    'created': str(row['created'] or ''),
                    'sort_id': vid,
                    'dest': dest,
                    'local': local,
                    'pinned': pinned,
                    'is_local_origin': is_local_origin,
                })

        # 2. All synced ProducedFiles
        if 'produced_files' in tables:
            pf_cols = _table_columns(conn, 'produced_files')
            sha_sel = 'sha256' if 'sha256' in pf_cols else "'' AS sha256"
            rows = conn.execute(
                f'SELECT id, owner_id, name, {sha_sel}, size_bytes, kind, made_on, stored, storage_key, source, path, created '
                'FROM produced_files WHERE owner_id = ?',
                (owner,),
            ).fetchall()
            prod_root = _produced_root(svc)
            for row in rows:
                fid = str(row['id'])
                if not _row_syncs(svc.engine, conn, 'produced_files', fid, tables=tables, single=single):
                    continue
                sha = str(row['sha256'] or '') or ref_to_sha.get(('produced_files', fid), '')
                size = int(row['size_bytes'] or 0)
                local = False
                dest: Path | None = None
                actual_size = size
                if row['stored'] and row['storage_key']:
                    p = _resolve_under(prod_root, str(row['storage_key']))
                    if p is not None and p.is_file():
                        local = True
                        dest = p
                        with contextlib.suppress(OSError):
                            actual_size = p.stat().st_size
                elif str(row['source'] or '') == 'server' and row['path'] and os.path.isfile(str(row['path'])):
                    continue
                pinned = fid in pinned_pfs or bool(sha and sha in pinned_shas)
                made_on = str(row['made_on'] or '')
                is_local_origin = not made_on or made_on == me
                if not local and (pinned or actual_size > budget_bytes):
                    continue
                all_entries.append({
                    'kind': 'produced_file',
                    'id': fid,
                    'owner_id': owner,
                    'name': str(row['name'] or 'file'),
                    'sha256': sha,
                    'size_bytes': actual_size,
                    'file_kind': str(row['kind'] or ''),
                    'made_on': made_on,
                    'created': str(row['created'] or ''),
                    'sort_id': fid,
                    'dest': dest,
                    'local': local,
                    'pinned': pinned,
                    'is_local_origin': is_local_origin,
                })

        # 3. All synced Artifacts (chat images)
        if 'artifacts' in tables:
            art_cols = _table_columns(conn, 'artifacts')
            sha_sel = 'sha256' if 'sha256' in art_cols else "'' AS sha256"
            rows = conn.execute(
                f'SELECT id, session_id, storage_key, size_bytes, {sha_sel}, created_at '
                'FROM artifacts WHERE user_id = ? AND run_id IS NULL',
                (owner,),
            ).fetchall()
            img_root = _images_root(svc)
            for row in rows:
                aid = str(row['id'])
                if not _row_syncs(svc.engine, conn, 'artifacts', aid, tables=tables, single=single):
                    continue
                dest = _resolve_under(img_root, row['storage_key'])
                if dest is None:
                    continue
                sha = str(row['sha256'] or '') or ref_to_sha.get(('artifacts', aid), '')
                size = int(row['size_bytes'] or 0)
                local = dest.is_file()
                actual_size = size
                if local:
                    with contextlib.suppress(OSError):
                        actual_size = dest.stat().st_size
                pinned = aid in pinned_arts or bool(sha and sha in pinned_shas)
                origin = _artifact_origin_conn(conn, aid, tables)
                is_local_origin = not origin or origin == me
                if not local and (pinned or actual_size > budget_bytes):
                    continue
                all_entries.append({
                    'kind': 'artifact',
                    'id': aid,
                    'session_id': str(row['session_id'] or ''),
                    'sha256': sha,
                    'size_bytes': actual_size,
                    'created': str(row['created_at'] or ''),
                    'sort_id': aid,
                    'dest': dest,
                    'local': local,
                    'pinned': pinned,
                    'is_local_origin': is_local_origin,
                })

    protected_shas: set[str] = set()
    for e in all_entries:
        if not e['local']:
            continue
        sha = e['sha256']
        sole_unconfirmed = bool(e['is_local_origin'] and (not sha or sha not in confirmed))
        e['protected'] = bool(e['pinned'] or sole_unconfirmed)
        if e['protected'] and sha:
            protected_shas.add(sha)

    used = 0
    seen_protected_paths: set[Path] = set()
    evictable: list[dict[str, Any]] = []
    for e in all_entries:
        sha = e['sha256']
        is_protected = bool(e.get('protected') or (e['local'] and sha and sha in protected_shas))
        if is_protected:
            dest = e.get('dest')
            if dest is None or dest not in seen_protected_paths:
                if dest is not None:
                    seen_protected_paths.add(dest)
                used += max(0, int(e['size_bytes'] or 0))
        elif not e['pinned']:
            evictable.append(e)

    evictable.sort(key=lambda e: (e['created'], e['sort_id']), reverse=True)
    missing: list[dict[str, Any]] = []
    window_shas: set[str] = set()
    remaining = max(0, budget_bytes - used)
    kept_local = 0
    for e in evictable:
        sz = max(0, int(e['size_bytes'] or 0))
        if sz > remaining:
            continue
        remaining -= sz
        if e['sha256']:
            window_shas.add(e['sha256'])
        if e['local']:
            kept_local += sz
        else:
            missing.append(e)
    return missing, max(0, budget_bytes - used - kept_local), window_shas


def _collect_mirror_missing(
    svc: Any,
    budget_bytes: int,
    *,
    peer_confirmed_shas: set[str] | frozenset[str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Collect synced blobs missing locally on a mirror device that fit inside the
    newest ``budget_bytes`` window. Returns ``(missing_items, remaining_budget_bytes)``.
    """
    missing, remaining_budget, _ = _collect_mirror_plan(
        svc, budget_bytes, peer_confirmed_shas=peer_confirmed_shas,
    )
    return missing, remaining_budget


async def _pull_mirror_all(
    svc: Any,
    budget_bytes: int,
    *,
    peer_confirmed_shas: set[str] | frozenset[str] | None = None,
) -> tuple[int, set[str]]:
    from cognitrix.artifact_pages import store
    from cognitrix.devices import files as group_files
    from cognitrix.media.staging import MAX_UPLOAD_FILE_BYTES
    from cognitrix.produced_files import storage

    pulled = 0
    items, remaining_budget, window_shas = await asyncio.to_thread(
        _collect_mirror_plan, svc, budget_bytes, peer_confirmed_shas=peer_confirmed_shas,
    )
    if not items:
        return 0, window_shas
    prod_root = await asyncio.to_thread(_produced_root, svc)

    # Pull oldest-to-newest within the selected budget window so syncblobs.last_used
    # stays aligned with recency order and LRU eviction drops the oldest mirrored
    # item first when a newer item later arrives.
    for item in reversed(items):
        if getattr(svc, '_closing', False) or getattr(svc, 'engine', None) is None or not svc.channels:
            break
        if remaining_budget <= 0:
            break
        item_cap = min(budget_bytes, remaining_budget)
        if item['kind'] == 'artifact_version':
            try:
                if is_valid_sha(item['sha256']):
                    got = await fetch_blob(
                        item['sha256'],
                        item['dest'],
                        preferred=item['made_on'],
                        expected_size=item['size_bytes'],
                        limit=min(store.MAX_BYTES, item_cap),
                        ref_table='artifact_versions',
                        ref_id=item['version_id'],
                        kind='artifact_page',
                        svc=svc,
                    )
                    remaining_budget = max(0, remaining_budget - got)
                    window_shas.add(item['sha256'])
                    pulled += 1
                    continue
            except CallError as exc:
                if exc.code != 'missing':
                    continue
            got = await group_files.fetch_page_version_legacy(
                item['page_id'], item['version_id'], item['number'], item['made_on'], item['dest'],
                sha=item['sha256'], limit=min(store.MAX_BYTES, item_cap), svc=svc,
            )
            if got > 0:
                remaining_budget = max(0, remaining_budget - got)
                with contextlib.suppress(OSError):
                    digest = await asyncio.to_thread(file_sha256, item['dest'])
                    if digest:
                        window_shas.add(digest)
                pulled += 1
        elif item['kind'] == 'produced_file':
            key = f"{storage.folder_key(item['owner_id'], item['id'])}/file/{storage.safe_name(item['name'])}"
            dest = await asyncio.to_thread(_resolve_under, prod_root, key)
            if dest is None:
                continue
            got = await _pull_one_produced_file(svc, item, key, dest, max_bytes=item_cap)
            if got > 0:
                remaining_budget = max(0, remaining_budget - got)
                if item['sha256']:
                    window_shas.add(item['sha256'])
                else:
                    with contextlib.suppress(OSError):
                        digest = await asyncio.to_thread(file_sha256, dest)
                        if digest:
                            window_shas.add(digest)
                pulled += 1
        elif item['kind'] == 'artifact':
            limit = min(max(int(item['size_bytes'] or 0), MAX_UPLOAD_FILE_BYTES) * 2, item_cap)
            done = False
            skip_legacy = False
            if is_valid_sha(item['sha256']):
                try:
                    got = await fetch_blob(
                        item['sha256'],
                        item['dest'],
                        expected_size=item['size_bytes'],
                        limit=limit,
                        ref_table='artifacts',
                        ref_id=item['id'],
                        kind='artifact_image',
                        svc=svc,
                    )
                    remaining_budget = max(0, remaining_budget - got)
                    window_shas.add(item['sha256'])
                    done = True
                    pulled += 1
                except CallError as exc:
                    if exc.code != 'missing':
                        skip_legacy = True
            if not done and not skip_legacy:
                for peer in await rank_peers_async(svc, require_blobs=False):
                    try:
                        got = await group_files.receive_from_service(
                            svc, peer, 'artifact_file', {'id': item['id'], 'variant': 'original'}, item['dest'], limit,
                        )
                        await cleanup_after_legacy_fetch(
                            item['dest'], item['sha256'], ref_table='artifacts', ref_id=item['id'],
                        )
                        digest = await asyncio.to_thread(file_sha256, item['dest'])
                        await asyncio.to_thread(
                            record_local_blob, digest, got, state='ready', kind='artifact_image',
                            ref_table='artifacts', ref_id=item['id'], svc=svc,
                        )
                        remaining_budget = max(0, remaining_budget - got)
                        if digest:
                            window_shas.add(digest)
                        pulled += 1
                        break
                    except CallError:
                        continue
    return pulled, window_shas


def _candidate_is_pinned_conn(
    conn: sqlite3.Connection,
    sha: str,
    *,
    pf_ids: list[str],
    ver_ids: list[str],
    page_ids: list[str],
    art_ids: Iterable[str] = (),
) -> bool:
    if _is_pinned_conn(conn, sha256=sha):
        return True
    for fid in pf_ids:
        if _is_pinned_conn(conn, sha256=sha, ref_table='produced_files', ref_id=fid):
            return True
    for vid in ver_ids:
        if _is_pinned_conn(conn, sha256=sha, ref_table='artifact_versions', ref_id=vid):
            return True
    for pid in page_ids:
        if _is_pinned_conn(conn, sha256=sha, ref_table='artifact_pages', ref_id=pid):
            return True
    for aid in art_ids:
        if _is_pinned_conn(conn, sha256=sha, ref_table='artifacts', ref_id=aid):
            return True
    return False


def _evict_to_budget_report(
    svc: Any,
    budget_bytes: int,
    *,
    peer_confirmed_shas: set[str] | frozenset[str] | None = None,
    preferred_shas: set[str] | frozenset[str] | None = None,
) -> tuple[int, list[str]]:
    """Evict oldest unpinned cached synced blobs LRU past ``budget_bytes``.

    Returns ``(evicted_count, remaining_unconfirmed_sole_shas_if_still_over_budget)``.
    """
    if svc is None or getattr(svc, 'engine', None) is None:
        return 0, []
    confirmed = set(peer_confirmed_shas or ())
    preferred = set(preferred_shas or ())
    evicted = 0

    with _open_db(svc) as conn:
        if conn is None:
            return 0, []
        entries, total = _scan_ready_blobs_conn(conn, svc)
        if not entries or total <= budget_bytes:
            return 0, []

        for e in entries:
            e['sole_unconfirmed'] = bool(e['is_local_origin'] and e['sha'] not in confirmed)

        # EXCLUDE sole-holder blobs completely unless another peer is confirmed to hold the SHA.
        # Confirmed local-origin blobs compete on equal footing by recency/LRU, with ties broken
        # oldest-first by (created, sort_id) instead of sha; items outside the selected mirror
        # window are dropped ahead of window items so reads of an older cached blob can't thrash.
        candidates = [e for e in entries if not e['pinned'] and not e['sole_unconfirmed']]
        candidates.sort(
            key=lambda e: (1 if e['sha'] in preferred else 0, e['last_used'], e['created'], e['sort_id'], e['sha'])
        )

        for item in candidates:
            if total <= budget_bytes:
                break
            with _PIN_EVICT_LOCK:
                with _immediate_tx(conn):
                    if _candidate_is_pinned_conn(
                        conn,
                        item['sha'],
                        pf_ids=item['pf_ids'],
                        ver_ids=item['ver_ids'],
                        page_ids=item['page_ids'],
                        art_ids=item['art_ids'],
                    ):
                        continue
                    for p in item['paths']:
                        with contextlib.suppress(OSError):
                            p.unlink()
                    for fid in item['pf_ids']:
                        # Local columns only -> zero sync tombstones or peer deletions; keep thumb_key intact.
                        conn.execute(
                            "UPDATE produced_files SET stored = 0, storage_key = '' WHERE id = ?",
                            (fid,),
                        )
                    if not _sha_has_other_local_ref(conn, item['sha'], svc=svc):
                        conn.execute('DELETE FROM syncblobs WHERE sha256 = ? AND pinned_offline = 0', (item['sha'],))
            total -= item['size']
            evicted += 1

        remaining_sole = (
            [e['sha'] for e in entries if not e['pinned'] and e['sole_unconfirmed']]
            if total > budget_bytes
            else []
        )

    return evicted, remaining_sole


def evict_to_budget(
    svc: Any,
    budget_bytes: int,
    *,
    peer_confirmed_shas: set[str] | frozenset[str] | None = None,
) -> int:
    """Evict oldest unpinned cached blobs LRU past ``budget_bytes``.

    - NEVER emits sync tombstones (only deletes local disk copies and clears
      local-only columns such as ``produced_files.stored/storage_key``).
    - NEVER evicts ``pinned_offline = 1`` blobs (including versions whose parent
      ``ArtifactPage`` is pinned), serialized against ``set_pinned``.
    - NEVER evicts sole-holder blobs (``made_on == me``/empty, or local
      ``artifacts`` chat images) unless another peer is confirmed to hold the SHA.
    """
    evicted, _ = _evict_to_budget_report(svc, budget_bytes, peer_confirmed_shas=peer_confirmed_shas)
    return evicted
