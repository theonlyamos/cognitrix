"""Publishing, reading, sharing and listing artifact pages.

Who may do what:

- the owner (the person whose agent made the page) does everything;
- people it's shared with as ``edit`` may comment, send comments to the
  agent and have their own agents update it;
- people it's shared with as ``view`` may open it and comment;
- anyone with the public link may open it, nothing else.

Sources are files under ``<workdir>/artifacts/<page id>/<version>.src``.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import secrets
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cognitrix.app_settings import get as app_setting
from cognitrix.artifact_pages import documents
from cognitrix.artifact_pages.models import (
    EVERYONE,
    FORMATS,
    POWERS,
    ROLE_EDIT,
    ROLE_VIEW,
    SHARE_ROLES,
    ArtifactComment,
    ArtifactConsent,
    ArtifactData,
    ArtifactPage,
    ArtifactVersion,
)

MAX_BYTES = 5 * 1024 * 1024
"""Largest page source (one version)."""
MAX_TITLE = 120
MAX_NOTE = 300
MAX_VERSIONS_KEPT = 100
"""Older version files are removed past this; their rows stay for the history."""
MAX_PAGES_PER_USER = 500

ROLE_OWNER = 'owner'
_UNSET = object()


class PageError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def now() -> str:
    return datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%S')


def public_links_allowed() -> bool:
    """Public links are on unless the server turns them off."""
    return app_setting('COGNITRIX_ARTIFACT_PUBLIC_LINKS', '').strip().lower() not in ('off', '0', 'false', 'no')


def root_dir() -> Path:
    from cognitrix.config import settings

    path = Path(settings.workdir) / 'artifacts'
    path.mkdir(parents=True, exist_ok=True)
    return path


def _safe_id(value: str) -> str:
    return ''.join(ch for ch in str(value or '') if ch.isalnum() or ch in '-_')


def page_dir(page_id: str) -> Path:
    safe = _safe_id(page_id)
    if not safe:
        raise PageError('bad_id', 'Not an artifact id', 404)
    return root_dir() / safe


def _version_file(page_id: str, number: int) -> Path:
    return page_dir(page_id) / f'{int(number)}.src'


def version_source_path(page_id: str, version_id: str) -> Path:
    safe = _safe_id(version_id)
    if not safe:
        raise PageError('bad_id', 'Not a version id', 404)
    return page_dir(page_id) / f'{safe}.src'


_version_id_file = version_source_path


def _this_device() -> str:
    try:
        from cognitrix.devices.files import this_device

        return str(this_device() or '')
    except Exception:
        return ''


def _sqlite_db() -> tuple[str | None, Any]:
    """Return (db_path, raw_conn) when odbms is backed by SQLite, else (None, None)."""
    try:
        from odbms import DBMS

        db = DBMS.Database
        if getattr(db, 'dbms', '') == 'sqlite':
            path = str((getattr(db, 'config', {}) or {}).get('database') or '')
            if path and path != ':memory:':
                return path, None
            return None, getattr(db, '_conn', None)
    except Exception:
        pass
    return None, None


def _in_sync_tables(table: str, row_id: str) -> bool | None:
    """True if ``(table, row_id)`` is present in SQLite ``syncstate`` or ``synclog``."""
    db_path, raw_conn = _sqlite_db()
    if not db_path and raw_conn is None:
        return None
    conn = None
    try:
        conn = sqlite3.connect(db_path, timeout=5.0) if db_path else raw_conn
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'syncstate' in tables and conn.execute(
            'SELECT 1 FROM syncstate WHERE tbl=? AND row_id=? LIMIT 1', (table, str(row_id)),
        ).fetchone():
            return True
        if 'synclog' in tables and conn.execute(
            'SELECT 1 FROM synclog WHERE tbl=? AND row_id=? LIMIT 1', (table, str(row_id)),
        ).fetchone():
            return True
        return False
    except Exception:
        return None
    finally:
        if db_path and conn is not None:
            conn.close()


def _version_may_be_synced(version: ArtifactVersion) -> bool:
    """True when overwriting this version's `.src` in place could serve stale
    bytes to paired devices that already cached or are exporting it."""
    if version.made_on or _this_device():
        return True
    return bool(_in_sync_tables('artifact_versions', str(version.id)))


async def _is_private_session(session_id: str) -> bool:
    """True when ``session_id`` belongs to an incognito or public-link chat."""
    if not session_id:
        return False
    try:
        from cognitrix.sessions.base import Session

        session = await Session.get(str(session_id))
    except Exception:
        return False
    if session is None:
        return False
    return bool(
        getattr(session, 'incognito', False)
        or getattr(session, 'public_link_id', '')
        or getattr(session, 'visitor_key', '')
    )


def _non_sqlite_index_path(page_id: str) -> Path:
    return page_dir(page_id) / '.versions.json'


def _record_non_sqlite_version(page_id: str, number: int, version_id: str) -> None:
    """Record (number -> [version_ids]) on disk only for non-SQLite DBs so sync
    ``read_source`` can still resolve older version_id files without a sync SQLite driver."""
    db_path, raw_conn = _sqlite_db()
    if db_path or raw_conn is not None:
        return
    try:
        index_path = _non_sqlite_index_path(page_id)
        data: dict[str, list[str]] = {}
        if index_path.is_file():
            loaded = json.loads(index_path.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                data = {str(k): list(v) for k, v in loaded.items() if isinstance(v, list)}
        key = str(int(number))
        ids = [vid for vid in data.get(key, []) if vid != version_id]
        ids.insert(0, str(version_id))
        data[key] = ids
        tmp = index_path.with_name(f'.versions.{secrets.token_hex(4)}.tmp')
        tmp.write_text(json.dumps(data, separators=(',', ':')), encoding='utf-8')
        tmp.replace(index_path)
    except Exception:
        pass


def _lookup_version_ids_sync(page_id: str, number: int) -> list[str]:
    """Synchronously find ArtifactVersion ids for ``(page_id, number)``, newest first."""
    db_path, raw_conn = _sqlite_db()
    if db_path or raw_conn is not None:
        conn = None
        try:
            conn = sqlite3.connect(db_path, timeout=5.0) if db_path else raw_conn
            rows = conn.execute(
                'SELECT id FROM artifact_versions WHERE page_id = ? AND number = ? '
                'ORDER BY created DESC, id DESC',
                (str(page_id), int(number)),
            ).fetchall()
            return [str(r[0]) for r in rows if r and r[0]]
        except Exception:
            return []
        finally:
            if db_path and conn is not None:
                conn.close()
    try:
        index_path = _non_sqlite_index_path(page_id)
        if index_path.is_file():
            loaded = json.loads(index_path.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                ids = loaded.get(str(int(number)))
                if isinstance(ids, list):
                    return [str(v) for v in ids if v]
    except Exception:
        pass
    return []


def _lookup_version_number_sync(page_id: str, version_id: str) -> int | None:
    """Synchronously look up the integer version number of ``version_id`` on ``page_id``."""
    db_path, raw_conn = _sqlite_db()
    if db_path or raw_conn is not None:
        conn = None
        try:
            conn = sqlite3.connect(db_path, timeout=5.0) if db_path else raw_conn
            row = conn.execute(
                'SELECT number FROM artifact_versions WHERE page_id = ? AND id = ? LIMIT 1',
                (str(page_id), str(version_id)),
            ).fetchone()
            return int(row[0]) if row and row[0] is not None else None
        except Exception:
            return None
        finally:
            if db_path and conn is not None:
                conn.close()
    try:
        index_path = _non_sqlite_index_path(page_id)
        if index_path.is_file():
            loaded = json.loads(index_path.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                for num_str, ids in loaded.items():
                    if isinstance(ids, list) and str(version_id) in ids:
                        return int(num_str)
    except Exception:
        pass
    return None


# ------------------------------------------------------------------ access

def shares(page: ArtifactPage) -> dict[str, str]:
    raw = page.shared_with if isinstance(page.shared_with, dict) else {}
    return {str(k): str(v) for k, v in raw.items() if str(v) in SHARE_ROLES and str(k)}


def role_of(page: ArtifactPage, user_key: str | None) -> str | None:
    """'owner', 'edit', 'view', or None for someone who can't open it (public links aside)."""
    if not user_key:
        return None
    if str(page.owner_id) == str(user_key):
        return ROLE_OWNER
    given = shares(page)
    roles = {given.get(str(user_key)), given.get(EVERYONE)}
    if ROLE_EDIT in roles:
        return ROLE_EDIT
    return ROLE_VIEW if ROLE_VIEW in roles else None


def can_edit(role: str | None) -> bool:
    return role in (ROLE_OWNER, ROLE_EDIT)


def access_label(page: ArtifactPage) -> str:
    if page.public and public_links_allowed():
        return 'public'
    given = shares(page)
    if EVERYONE in given:
        return 'workspace'
    return 'people' if given else 'private'


async def get_page(page_id: str) -> ArtifactPage | None:
    if not page_id:
        return None
    try:
        return await ArtifactPage.get(str(page_id))
    except Exception:
        return None


async def page_for(page_id: str, user_key: str | None) -> tuple[ArtifactPage, str]:
    """The page and the caller's role, or a 404 that doesn't reveal the page exists."""
    page = await get_page(page_id)
    role = role_of(page, user_key) if page is not None else None
    if page is None or role is None:
        raise PageError('not_found', 'Artifact not found', 404)
    return page, role


async def page_by_public_token(token: str) -> ArtifactPage | None:
    if not token or len(token) < 16 or not public_links_allowed():
        return None
    rows = await ArtifactPage.find({'public_token': str(token)}) or []
    page = rows[0] if rows else None
    return page if page is not None and page.public else None


def has_frozen_share_id(page: ArtifactPage, role: str | None) -> bool:
    """True when a view-only/public caller is pinned to an explicit ``share_version_id``."""
    return (
        not can_edit(role)
        and int(page.share_version or 0) > 0
        and bool(str(getattr(page, 'share_version_id', '') or ''))
    )


def viewer_version(page: ArtifactPage, role: str | None) -> int:
    """The version someone sees by default: owners and editors the newest,
    everyone else the one the owner chose to share (or the newest)."""
    if can_edit(role) or not page.share_version:
        return page.version
    if str(getattr(page, 'share_version_id', '') or ''):
        return int(page.share_version)
    return min(page.share_version, page.version)


def _fallback_viewer_version(page: ArtifactPage, role: str | None) -> int:
    """Fallback viewer version number when no persisted ``share_version_id`` row exists."""
    if can_edit(role) or not page.share_version:
        return int(page.version or 0)
    return min(int(page.share_version), int(page.version or 0))


async def viewer_version_row(
    page: ArtifactPage,
    role: str | None,
    *,
    rows: list[ArtifactVersion] | None = None,
) -> ArtifactVersion | None:
    """The canonical ArtifactVersion row for a viewer:
    the persisted ``page.share_version_id`` when view-only sharing is frozen
    (independently of ``page.version`` so a sync convergence to a lower-numbered
    head cannot swap frozen viewer/public content; fails closed to ``None`` if
    that frozen row is missing or belongs to another page), ``page.head_version_id``
    when ``shown == page.version``, else the canonical (newest ``(created, id)``)
    row for ``shown``."""
    pid = str(page.id)
    frozen_id = (
        str(getattr(page, 'share_version_id', '') or '')
        if (not can_edit(role) and int(page.share_version or 0) > 0)
        else ''
    )
    if frozen_id:
        if rows is not None:
            return next(
                (v for v in rows if str(v.id) == frozen_id and str(v.page_id) == pid and int(v.number) >= 1),
                None,
            )
        cand = await ArtifactVersion.get(frozen_id)
        if cand is not None and str(cand.page_id) == pid and int(cand.number) >= 1:
            return cand
        return None
    shown = _fallback_viewer_version(page, role)
    head_id = str(page.head_version_id or '')
    if rows is not None:
        if shown == int(page.version or 0) and head_id:
            found = next((v for v in rows if str(v.id) == head_id), None)
            if found is not None:
                return found
        matching = [v for v in rows if int(v.number) == shown]
        if not matching:
            return None
        return sorted(matching, key=lambda r: (str(r.created or ''), str(r.id)), reverse=True)[0]
    if shown == int(page.version or 0) and head_id:
        cand = await ArtifactVersion.get(head_id)
        if cand is not None and str(cand.page_id) == pid:
            return cand
    matching = await ArtifactVersion.find({'page_id': pid, 'number': shown}) or []
    if not matching:
        return None
    return sorted(matching, key=lambda r: (str(r.created or ''), str(r.id)), reverse=True)[0]


async def viewer_version_resolved(
    page: ArtifactPage,
    role: str | None,
    *,
    rows: list[ArtifactVersion] | None = None,
) -> tuple[int, ArtifactVersion | None]:
    """Authoritative ``(version_number, ArtifactVersion | None)`` for ``role``.
    When frozen on ``share_version_id``, returns that saved row and its own
    ``number`` regardless of whether sync lowered ``page.version``; when that
    frozen row is missing or orphaned, fails closed with
    ``(int(page.share_version), None)``."""
    row = await viewer_version_row(page, role, rows=rows)
    if row is not None:
        return int(row.number), row
    if has_frozen_share_id(page, role):
        return int(page.share_version), None
    return _fallback_viewer_version(page, role), None


# ------------------------------------------------------------------ publish

def _clean_title(title: str) -> str:
    text = ' '.join(str(title or '').split())[:MAX_TITLE]
    if not text:
        raise PageError('missing_title', 'Give the artifact a short title')
    return text


def _clean_format(fmt: str) -> str:
    value = str(fmt or 'html').strip().lower()
    value = {'md': 'markdown', 'htm': 'html'}.get(value, value)
    if value not in FORMATS:
        raise PageError('bad_format', "format is 'html', 'markdown', 'sheet' or 'whiteboard'")
    return value


def _clean_powers(powers: Any) -> list[str]:
    if isinstance(powers, str):
        powers = [p.strip() for p in powers.replace(';', ',').split(',')]
    if not isinstance(powers, list | tuple):
        return []
    out: list[str] = []
    for p in powers:
        p = str(p or '').strip().lower()
        p = {'storage': 'data', 'save': 'data', 'downloads': 'download', 'agent': 'ask',
             'connected_apps': 'apps', 'connectors': 'apps'}.get(p, p)
        if p in POWERS and p not in out:
            out.append(p)
    return out


def _write_source(page_id: str, key: str | int, content: bytes) -> Path:
    folder = page_dir(page_id)
    folder.mkdir(parents=True, exist_ok=True)
    safe = _safe_id(str(key))
    if not safe:
        raise PageError('bad_id', 'Not a version id', 400)
    target = folder / f'{safe}.src'
    tmp = folder / f'.{safe}.tmp'
    tmp.write_bytes(content)
    tmp.replace(target)
    return target


async def _prune(
    page_id: str,
    newest: int = 0,
    keep: int = 0,
    *,
    head_version_id: str = '',
    share_version_id: str = '',
) -> None:
    """Drop sources older than the last ``MAX_VERSIONS_KEPT`` versions,
    always preserving ``head_version_id``, ``share_version_id``, and ``keep`` (``share_version``).
    Supports both collision-free ``<version_id>.src`` and legacy ``<number>.src``."""
    rows = await ArtifactVersion.find({'page_id': str(page_id)}) or []
    ordered = sorted(rows, key=lambda r: (int(r.number), str(r.created or ''), str(r.id)), reverse=True)
    keep_rows = ordered[:MAX_VERSIONS_KEPT]
    keep_ids: set[str] = {str(r.id) for r in keep_rows}
    keep_numbers: set[int] = {int(r.number) for r in keep_rows}
    for pinned_vid in (head_version_id, share_version_id):
        if pinned_vid:
            keep_ids.add(str(pinned_vid))
            for r in ordered:
                if str(r.id) == str(pinned_vid):
                    keep_numbers.add(int(r.number))
    if keep:
        keep_numbers.add(int(keep))
        for r in ordered:
            if int(r.number) == int(keep):
                keep_ids.add(str(r.id))
    for r in ordered[MAX_VERSIONS_KEPT:]:
        vid = str(r.id)
        if vid in keep_ids:
            continue
        _version_id_file(page_id, vid).unlink(missing_ok=True)
        try:
            from cognitrix.devices import blobs

            blobs.forget_blob(ref_table='artifact_versions', ref_id=vid)
        except Exception:
            pass
        if int(r.number) not in keep_numbers:
            _version_file(page_id, int(r.number)).unlink(missing_ok=True)
    # Also prune any legacy numeric <number>.src files past MAX_VERSIONS_KEPT.
    top_number = max(int(newest or 0), max((int(r.number) for r in ordered), default=0))
    oldest_kept = top_number - MAX_VERSIONS_KEPT
    if oldest_kept > 0:
        folder = page_dir(page_id)
        if folder.is_dir():
            for path in folder.glob('*.src'):
                if path.stem.isdigit():
                    num = int(path.stem)
                    if num <= oldest_kept and num not in keep_numbers and num != int(keep or 0):
                        path.unlink(missing_ok=True)


async def publish(
    *,
    user_key: str,
    title: str,
    content: str,
    fmt: str = 'html',
    page_id: str = '',
    note: str = '',
    powers: Any = None,
    agent_id: str = '',
    session_id: str = '',
    task_id: str = '',
    run_id: str = '',
    from_task: str = '',
) -> tuple[ArtifactPage, bool]:
    """Create a page or add a version to one. Returns (page, created).

    ``from_task`` records a task as where the content came from (on the
    version only) without making the page one that task keeps fresh: a
    person turning a task's document into a page."""
    if not user_key:
        raise PageError('no_owner', 'Artifacts need a signed-in person to belong to')
    text = str(content or '')
    if not text.strip():
        raise PageError('empty', 'The artifact has no content')
    raw = text.encode('utf-8')
    if len(raw) > MAX_BYTES:
        raise PageError('too_big', f'The page is {len(raw) // 1024} KB; the limit is {MAX_BYTES // (1024 * 1024)} MB. '
                        'Use SVG or CSS instead of embedded images, or summarise the data.')
    clean_title = _clean_title(title)
    clean_format = _clean_format(fmt)
    if clean_format in documents.DATA_FORMATS:
        try:
            raw = documents.normalize(clean_format, text).encode('utf-8')
        except documents.DocumentError as exc:
            raise PageError('bad_content', f'That {clean_format} could not be read: {exc}')
    clean_powers = _clean_powers(powers) if powers is not None else None
    stamp = now()

    page: ArtifactPage | None = None
    if page_id:
        page = await get_page(page_id)
        if page is None or not can_edit(role_of(page, user_key)):
            raise PageError('not_found', f'No artifact {page_id} that you can update. Leave artifact_id empty to make a new one.')
    else:
        # The same task or chat publishing a page with the same title updates
        # it, so a status board a schedule refreshes stays one link.
        for field, value in (('task_id', task_id), ('session_id', session_id)):
            if page is not None or not value:
                continue
            rows = await ArtifactPage.find({'owner_id': user_key, field: value}) or []
            page = next((r for r in rows if r.title.lower() == clean_title.lower()), None)

    if page is not None and session_id and await _is_private_session(session_id):
        # An incognito or public-link chat may only update a page created in a
        # private session that has never been synced; never an already-existing
        # synced or sync-eligible page (which would leak onto the sync bus).
        page_is_private = bool(page.session_id) and (
            page.session_id == session_id or await _is_private_session(page.session_id)
        )
        already_synced = bool(_in_sync_tables('artifact_pages', str(page.id)))
        if already_synced or not page_is_private:
            raise PageError(
                'private_session',
                'An incognito or public-link chat cannot update a synced artifact. '
                'Leave artifact_id empty to make a new one.',
                403,
            )

    if page is not None and page.format != clean_format and (
            page.format in documents.DATA_FORMATS or clean_format in documents.DATA_FORMATS):
        if page_id:
            raise PageError('format_change', f'This artifact is a {page.format}; publish it as a {page.format}, '
                            'or leave artifact_id empty to make a new one.')
        page = None  # Same title, different kind: a new artifact.

    digest = hashlib.sha256(raw).hexdigest()
    made_on = _this_device()
    if page is None:
        mine = await ArtifactPage.find({'owner_id': user_key}) or []
        if len(mine) >= MAX_PAGES_PER_USER:
            raise PageError('too_many', f'You have {MAX_PAGES_PER_USER} artifacts. Delete some on the Artifacts page first.')
        page = ArtifactPage(
            owner_id=user_key, agent_id=agent_id, session_id=session_id, task_id=task_id,
            title=clean_title, format=clean_format, version=1, size_bytes=len(raw),
            powers=clean_powers or [], created=stamp, updated=stamp,
        )
        await page.save()
        ver = ArtifactVersion(
            page_id=str(page.id), number=1, size_bytes=len(raw), sha256=digest,
            note=str(note or '')[:MAX_NOTE], agent_id=agent_id, session_id=session_id,
            task_id=task_id or from_task, run_id=run_id, parent_version_id='',
            made_on=made_on, created=stamp,
        )
        await ver.save()
        _write_source(str(page.id), str(ver.id), raw)
        _record_non_sqlite_version(str(page.id), 1, str(ver.id))
        await ArtifactPage.update_one({'id': str(page.id)}, {'head_version_id': str(ver.id)})
        page.head_version_id = str(ver.id)
        try:
            from cognitrix.devices import blobs

            blobs.record_local_blob(
                digest, len(raw), state='ready', kind='artifact_page',
                ref_table='artifact_versions', ref_id=str(ver.id),
            )
        except Exception:
            pass
        return page, True

    number = int(page.version or 0) + 1
    parent_version_id = str(page.head_version_id or '')
    if not parent_version_id:
        prior = await ArtifactVersion.find({'page_id': str(page.id), 'number': int(page.version or 0)}) or []
        if prior:
            prior_sorted = sorted(prior, key=lambda r: (str(r.created or ''), str(r.id)), reverse=True)
            parent_version_id = str(prior_sorted[0].id)
    ver = ArtifactVersion(
        page_id=str(page.id), number=number, size_bytes=len(raw), sha256=digest,
        note=str(note or '')[:MAX_NOTE], agent_id=agent_id, session_id=session_id,
        task_id=task_id or from_task, run_id=run_id, parent_version_id=parent_version_id,
        made_on=made_on, created=stamp,
    )
    await ver.save()
    _write_source(str(page.id), str(ver.id), raw)
    _record_non_sqlite_version(str(page.id), number, str(ver.id))
    try:
        from cognitrix.devices import blobs

        blobs.record_local_blob(
            digest, len(raw), state='ready', kind='artifact_page',
            ref_table='artifact_versions', ref_id=str(ver.id),
        )
    except Exception:
        pass
    changes: dict[str, Any] = {
        'head_version_id': str(ver.id),
        'version': number, 'title': clean_title, 'format': clean_format,
        'size_bytes': len(raw), 'updated': stamp,
        # A page a task publishes is "live": kept fresh by that task. A chat
        # taking it over again makes it an ordinary page.
        'task_id': task_id or '',
    }
    if clean_powers is not None:
        changes['powers'] = clean_powers
    if session_id and not page.session_id:
        changes['session_id'] = session_id
    await ArtifactPage.update_one({'id': str(page.id)}, changes)
    for key, value in changes.items():
        setattr(page, key, value)
    await _prune(
        str(page.id),
        number,
        keep=int(page.share_version or 0),
        head_version_id=str(page.head_version_id or ''),
        share_version_id=str(getattr(page, 'share_version_id', '') or ''),
    )
    return page, False


EDIT_MERGE_SECONDS = 120


async def save_edit(
    page: ArtifactPage,
    *,
    user_key: str,
    name: str,
    content: str,
    base_version: int,
    base_version_id: str = '',
) -> ArtifactPage:
    """A person's edit to a sheet or whiteboard.

    ``base_version`` (and optional ``base_version_id``) is the version their
    editor started from: if an agent, someone else, or a synced peer saved
    since (even at the same version number), the edit is refused (409) so it
    can't silently wipe that change. Saves by the same person within a couple
    of minutes go into the same version, so typing doesn't make hundreds."""
    if page.format not in documents.DATA_FORMATS:
        raise PageError('not_editable', 'Only sheets and whiteboards are edited here', 400)
    if not can_edit(role_of(page, user_key)):
        raise PageError('read_only', 'You can look at this but not change it', 403)
    base_vid = str(base_version_id or '').strip()
    head_vid = str(page.head_version_id or '').strip()
    if int(base_version) != int(page.version) or (base_vid and head_vid and base_vid != head_vid):
        raise PageError('stale', f'This changed since you opened it (now version {page.version}). '
                        'Reload to see the change, then edit again.', 409)
    try:
        raw = documents.normalize(page.format, str(content or '')).encode('utf-8')
    except documents.DocumentError as exc:
        raise PageError('bad_content', str(exc))
    if len(raw) > MAX_BYTES:
        raise PageError('too_big', 'This is too large to save', 413)
    note = f'Edited by {name}'[:MAX_NOTE]
    last: ArtifactVersion | None = None
    if page.head_version_id:
        cand = await ArtifactVersion.get(page.head_version_id)
        if cand is not None and str(cand.page_id) == str(page.id):
            last = cand
    if last is None:
        rows = await ArtifactVersion.find({'page_id': str(page.id), 'number': int(page.version)}) or []
        if rows:
            last = sorted(rows, key=lambda r: (str(r.created or ''), str(r.id)), reverse=True)[0]
    if (
        last is not None
        and last.note == note
        and not last.agent_id
        and not last.task_id
        and _seconds_since(last.created) < EDIT_MERGE_SECONDS
        and not _version_may_be_synced(last)
    ):
        target_key: str | int = str(last.id)
        if not _version_id_file(str(page.id), str(last.id)).is_file() and _version_file(str(page.id), int(page.version)).is_file():
            target_key = int(page.version)
        _write_source(str(page.id), target_key, raw)
        stamp = now()
        await ArtifactVersion.update_one({'id': str(last.id)}, {'size_bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest(),
                                                                 'created': stamp})
        await ArtifactPage.update_one({'id': str(page.id)}, {'size_bytes': len(raw), 'updated': stamp})
        page.size_bytes, page.updated = len(raw), stamp
        return page
    updated, _ = await publish(user_key=user_key, title=page.title, content=raw.decode('utf-8'), fmt=page.format,
                               page_id=str(page.id), note=note, session_id='', task_id='')
    if page.task_id:
        # A person's edit doesn't end a task keeping the page fresh.
        await ArtifactPage.update_one({'id': str(page.id)}, {'task_id': page.task_id})
        updated.task_id = page.task_id
    return updated


def _seconds_since(stamp: str) -> float:
    try:
        when = datetime.fromisoformat(str(stamp).replace(' ', 'T').replace('Z', '+00:00'))
    except ValueError:
        return float('inf')
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return (datetime.now(UTC) - when).total_seconds()


def read_source(page: ArtifactPage, number: int | None = None, *, version_id: str = '') -> str:
    pid = str(page.id)
    vid = str(version_id or '').strip()
    if vid:
        row_num = _lookup_version_number_sync(pid, vid)
        if vid.isdigit() and row_num is None:
            raise PageError('no_version', f'Version {vid} does not exist', 404)
        path = _version_id_file(pid, vid)
        if path.is_file():
            return path.read_text(encoding='utf-8', errors='replace')
        if row_num is None:
            raise PageError('no_version', f'Version {vid} does not exist', 404)
        sibling_ids = _lookup_version_ids_sync(pid, row_num)
        if len(sibling_ids) <= 1 and row_num >= 1:
            legacy = _version_file(pid, row_num)
            if legacy.is_file():
                return legacy.read_text(encoding='utf-8', errors='replace')
        raise PageError('version_gone', f'Version {row_num} is too old and was removed', 404)

    resolved = int(number or page.version)
    if resolved < 1 or resolved > int(page.version):
        raise PageError('no_version', f'Version {resolved} does not exist', 404)
    if resolved == int(page.version) and page.head_version_id:
        return read_source(page, version_id=page.head_version_id)
    candidates = _lookup_version_ids_sync(pid, resolved)
    if candidates:
        candidate_path = _version_id_file(pid, candidates[0])
        if candidate_path.is_file():
            return candidate_path.read_text(encoding='utf-8', errors='replace')
    if len(candidates) <= 1:
        legacy = _version_file(pid, resolved)
        if legacy.is_file():
            return legacy.read_text(encoding='utf-8', errors='replace')
    raise PageError('version_gone', f'Version {resolved} is too old and was removed', 404)


async def read_source_async(page: ArtifactPage, number: int | None = None, *, version_id: str = '') -> str:
    """Read a page version's source, lazily fetching it from a paired mirror or
    peer via ``devices/files.fetch_page_version()`` when missing locally."""
    try:
        return read_source(page, number, version_id=version_id)
    except PageError as exc:
        vid = str(version_id or '').strip()
        resolved = int(number or page.version)
        head_delegated = not vid and resolved == int(page.version) and bool(page.head_version_id)
        if exc.code != 'version_gone' and not ((vid or head_delegated) and exc.code == 'no_version'):
            raise
        pid = str(page.id)
        target_vid = vid
        if not target_vid:
            resolved = int(number or page.version)
            if resolved == int(page.version) and page.head_version_id:
                target_vid = str(page.head_version_id)
            else:
                candidates = _lookup_version_ids_sync(pid, resolved)
                if candidates:
                    target_vid = candidates[0]
                else:
                    rows = await ArtifactVersion.find({'page_id': pid, 'number': resolved}) or []
                    if rows:
                        target_vid = str(
                            sorted(rows, key=lambda r: (str(r.created or ''), str(r.id)), reverse=True)[0].id
                        )
        ver: ArtifactVersion | None = None
        if target_vid:
            cand = await ArtifactVersion.get(target_vid)
            if cand is not None and str(cand.page_id) == pid:
                ver = cand
        if ver is None:
            raise
        from cognitrix.devices import files as group_files

        if await group_files.fetch_page_version(page, ver):
            return read_source(page, number, version_id=str(ver.id))
        if ver.made_on and ver.made_on != _this_device():
            from cognitrix.devices import turns

            raise PageError(
                'remote_offline',
                f'This version is on {turns.name_of(ver.made_on)}, which is offline.',
                503,
            ) from exc
        raise


async def restore(page: ArtifactPage, number: int, user_key: str, *, version_id: str = '') -> ArtifactPage:
    """Publish an older version again as the newest."""
    source = await read_source_async(page, number, version_id=version_id)
    updated, _ = await publish(user_key=user_key, title=page.title, content=source, fmt=page.format,
                               page_id=str(page.id), note=f'Restored version {number}',
                               agent_id=page.agent_id, session_id=page.session_id)
    return updated


async def delete_page(page: ArtifactPage) -> None:
    pid = str(page.id)
    ver_rows: list[ArtifactVersion] = []
    with contextlib.suppress(Exception):
        ver_rows = list(await ArtifactVersion.find({'page_id': pid}) or [])
    for model in (ArtifactVersion, ArtifactComment, ArtifactConsent, ArtifactData):
        try:
            await model.delete_many({'page_id': pid})
        except Exception:
            pass
    await ArtifactPage.delete_many({'id': pid})
    shutil.rmtree(page_dir(pid), ignore_errors=True)

    def _cleanup_blobs() -> None:
        from cognitrix.devices import blobs

        with contextlib.suppress(Exception):
            blobs.forget_blob(ref_table='artifact_pages', ref_id=pid, force_unpin=True)
        for ver in ver_rows:
            with contextlib.suppress(Exception):
                blobs.forget_blob(
                    sha256=str(ver.sha256 or ''),
                    ref_table='artifact_versions',
                    ref_id=str(ver.id),
                    force_unpin=True,
                )

    with contextlib.suppress(Exception):
        await asyncio.to_thread(_cleanup_blobs)


async def versions(page: ArtifactPage) -> list[ArtifactVersion]:
    rows = await ArtifactVersion.find({'page_id': str(page.id)}) or []
    return sorted(rows, key=lambda r: (int(r.number), str(r.created or ''), str(r.id)), reverse=True)


# ------------------------------------------------------------------ sharing

async def set_sharing(page: ArtifactPage, *, people: dict[str, str] | None = None,
                      everyone: str | None = None, public: bool | None = None,
                      share_version: int | None = None,
                      share_version_id: str | None = None) -> ArtifactPage:
    changes: dict[str, Any] = {}
    if people is not None or everyone is not None:
        given = {k: v for k, v in shares(page).items()}
        if people is not None:
            given = {k: v for k, v in given.items() if k == EVERYONE}
            for key, role in people.items():
                if role not in SHARE_ROLES:
                    raise PageError('bad_role', "A role is 'view' or 'edit'")
                if key and key != page.owner_id:
                    given[key] = role
        if everyone is not None:
            given.pop(EVERYONE, None)
            if everyone:
                if everyone not in SHARE_ROLES:
                    raise PageError('bad_role', "A role is 'view' or 'edit'")
                given[EVERYONE] = everyone
        changes['shared_with'] = given
    if public is not None:
        if public and not public_links_allowed():
            raise PageError('public_off', 'Public links are turned off on this server')
        changes['public'] = bool(public)
        if public and not page.public_token:
            changes['public_token'] = secrets.token_urlsafe(24)
    if share_version is not None:
        number = int(share_version)
        if number < 0:
            raise PageError('no_version', f'Version {number} does not exist')
        if number == 0:
            changes['share_version'] = 0
            changes['share_version_id'] = ''
        else:
            wanted_vid = str(share_version_id or '').strip() if share_version_id is not None else ''
            if wanted_vid:
                ver = await ArtifactVersion.get(wanted_vid)
                if ver is None or str(ver.page_id) != str(page.id) or int(ver.number) != number:
                    raise PageError('no_version', f'Version {number} does not exist')
                changes['share_version'] = number
                changes['share_version_id'] = str(ver.id)
            else:
                # Preserve the already-frozen version ID if the owner re-saves sharing
                # settings while staying frozen on the same version number. Never
                # silently re-bind a missing/orphaned existing_vid to a sibling or head.
                existing_vid = (
                    str(getattr(page, 'share_version_id', '') or '')
                    if int(page.share_version or 0) == number
                    else ''
                )
                resolved_vid = ''
                if existing_vid:
                    cand = await ArtifactVersion.get(existing_vid)
                    if cand is not None and str(cand.page_id) == str(page.id) and int(cand.number) == number:
                        resolved_vid = str(cand.id)
                    else:
                        resolved_vid = existing_vid
                else:
                    if number == int(page.version or 0) and page.head_version_id:
                        cand = await ArtifactVersion.get(str(page.head_version_id))
                        if cand is not None and str(cand.page_id) == str(page.id) and int(cand.number) == number:
                            resolved_vid = str(cand.id)
                    if not resolved_vid:
                        rows = await ArtifactVersion.find({'page_id': str(page.id), 'number': number}) or []
                        if rows:
                            resolved_vid = str(
                                sorted(rows, key=lambda r: (str(r.created or ''), str(r.id)), reverse=True)[0].id
                            )
                    if not resolved_vid and number > int(page.version or 0):
                        raise PageError('no_version', f'Version {number} does not exist')
                changes['share_version'] = number
                changes['share_version_id'] = resolved_vid
    elif share_version_id is not None:
        wanted_vid = str(share_version_id or '').strip()
        if wanted_vid:
            ver = await ArtifactVersion.get(wanted_vid)
            if ver is None or str(ver.page_id) != str(page.id) or int(ver.number) < 1:
                raise PageError('no_version', 'Version does not exist')
            changes['share_version'] = int(ver.number)
            changes['share_version_id'] = str(ver.id)
    if changes:
        await ArtifactPage.update_one({'id': str(page.id)}, changes)
        for key, value in changes.items():
            setattr(page, key, value)
    return page


# ------------------------------------------------------------------ listing

async def visible_pages(user_key: str) -> list[tuple[ArtifactPage, str]]:
    out: list[tuple[ArtifactPage, str]] = []
    for page in await ArtifactPage.all() or []:
        role = role_of(page, user_key)
        if role:
            out.append((page, role))
    out.sort(key=lambda item: item[0].updated or item[0].created, reverse=True)
    return out


async def open_comment_counts() -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in await ArtifactComment.find({'thread_id': ''}) or []:
        if not row.resolved:
            counts[row.page_id] = counts.get(row.page_id, 0) + 1
    return counts


async def names() -> tuple[dict[str, str], dict[str, str]]:
    """Display names for people (by user key) and agents (by id)."""
    from cognitrix.agents import Agent
    from cognitrix.agents.access import owner_key
    from cognitrix.models import User

    people: dict[str, str] = {}
    try:
        for user in await User.all() or []:
            people[owner_key(user)] = str(getattr(user, 'name', '') or getattr(user, 'email', '') or 'Someone')
    except Exception:
        pass
    agents: dict[str, str] = {}
    try:
        # Names only: building every agent whole (each with all its tools)
        # took most of the time this list needed.
        for agent in await Agent.find_columns(None, ('name',)):
            agents[str(agent['id'])] = str(agent.get('name') or '')
    except Exception:
        pass
    return people, agents


async def task_info(task_id: str) -> dict[str, Any] | None:
    if not task_id:
        return None
    try:
        from cognitrix.tasks.base import Task

        task = await Task.get(task_id)
    except Exception:
        task = None
    if task is None:
        return None
    schedule = ''
    if getattr(task, 'schedule_enabled', False):
        if task.schedule_interval:
            minutes = max(1, int(task.schedule_interval) // 60)
            schedule = f'every {minutes} min' if minutes < 60 else f'every {minutes // 60} h'
        elif task.schedule_cron:
            schedule = f'cron {task.schedule_cron}'
        elif task.schedule_at:
            schedule = f'once at {task.schedule_at} UTC'
    return {
        'id': str(task.id), 'title': task.title, 'schedule': schedule,
        'next_run_at': getattr(task, 'next_run_at', None) if getattr(task, 'schedule_enabled', False) else None,
    }


async def origin_info(page: ArtifactPage) -> dict[str, Any] | None:
    """Where the page came from, for its owner: the chat that made it (with
    its title) or, failing that, the task whose run made its first version."""
    if page.session_id:
        try:
            from cognitrix.sessions.base import Session

            chat = await Session.get(page.session_id)
        except Exception:
            chat = None
        if chat is not None:
            title = str(getattr(chat, 'title', '') or getattr(chat, 'auto_title', '') or getattr(chat, 'name', '') or '').strip()
            if not title:
                # The same title the chat list shows: its first message.
                for message in getattr(chat, 'chat', None) or []:
                    if str(message.get('role', '')).lower() == 'user' and message.get('content'):
                        line = str(message['content']).strip().splitlines()[0]
                        title = line[:60] + ('…' if len(line) > 60 else '')
                        break
            return {'kind': 'chat', 'id': str(chat.id), 'title': title or 'Untitled chat'}
    rows = await ArtifactVersion.find({'page_id': str(page.id)}) or []
    for row in sorted(rows, key=lambda r: (int(r.number), str(r.created or ''), str(r.id))):
        if row.task_id:
            info = await task_info(row.task_id)
            if info:
                return {'kind': 'task', 'id': info['id'], 'title': info['title']}
            break
    return None


def project(page: ArtifactPage, role: str | None, *, people: dict[str, str], agents: dict[str, str],
            comments: int = 0, availability: Any = _UNSET,
            shown_version: int | None = None) -> dict[str, Any]:
    if role == ROLE_OWNER:
        if availability is _UNSET:
            from cognitrix.devices import blobs

            avail = blobs.page_availability(page)
        else:
            avail = availability
    else:
        avail = None
    shown = int(shown_version) if shown_version is not None else viewer_version(page, role)
    visible_head = (
        page.head_version_id
        if (can_edit(role) or (not page.share_version and int(shown) == int(page.version or 0)))
        else ''
    )
    out: dict[str, Any] = {
        'id': str(page.id),
        'title': page.title,
        'format': page.format,
        'version': page.version,
        'head_version_id': visible_head,
        'viewer_version': shown,
        'size_bytes': page.size_bytes,
        'role': role,
        'owner': {'id': page.owner_id, 'name': people.get(page.owner_id, 'Someone')},
        'agent': {'id': page.agent_id, 'name': agents.get(page.agent_id, '')} if page.agent_id else None,
        'session_id': page.session_id if role == ROLE_OWNER else '',
        'task_id': page.task_id if can_edit(role) else '',
        'live': bool(page.task_id),
        'access': access_label(page),
        'pinned': bool(page.pinned) if role == ROLE_OWNER else False,
        'pinned_offline': bool(avail['pinned_offline']) if role == ROLE_OWNER and isinstance(avail, dict) else False,
        'powers': list(page.powers or []),
        'open_comments': comments,
        'created': page.created,
        'updated': page.updated,
    }
    if role == ROLE_OWNER and avail is not None:
        out['availability'] = avail
    return out


# ------------------------------------------------------------------ consent & data

async def consent(page: ArtifactPage, user_key: str) -> ArtifactConsent | None:
    rows = await ArtifactConsent.find({'page_id': str(page.id), 'user_id': user_key}) or []
    return rows[0] if rows else None


async def set_consent(page: ArtifactPage, user_key: str, allowed: list[str]) -> list[str]:
    allowed = [p for p in allowed if p in (page.powers or [])]
    row = await consent(page, user_key)
    if row is None:
        await ArtifactConsent(page_id=str(page.id), user_id=user_key, allowed=allowed, created=now()).save()
    else:
        await ArtifactConsent.update_one({'id': str(row.id)}, {'allowed': allowed})
    return allowed


async def allowed_powers(page: ArtifactPage, user_key: str) -> list[str]:
    row = await consent(page, user_key)
    granted = set(row.allowed if row else [])
    return [p for p in (page.powers or []) if p in granted]


MAX_DATA_KEYS = 200
MAX_DATA_VALUE = 100 * 1024
MAX_DATA_TOTAL = 2 * 1024 * 1024


def _data_owner(user_key: str, scope: str) -> str:
    return user_key if scope == 'mine' else ''


async def data_get(page: ArtifactPage, user_key: str, scope: str, key: str | None) -> Any:
    rows = await ArtifactData.find({'page_id': str(page.id), 'user_id': _data_owner(user_key, scope)}) or []
    if key is None:
        return {r.key: r.value for r in rows}
    row = next((r for r in rows if r.key == key), None)
    return row.value if row else None


async def data_set(page: ArtifactPage, user_key: str, scope: str, key: str, value: str | None) -> None:
    key = str(key or '')[:200]
    if not key:
        raise PageError('bad_key', 'A key is needed')
    owner = _data_owner(user_key, scope)
    rows = await ArtifactData.find({'page_id': str(page.id), 'user_id': owner}) or []
    row = next((r for r in rows if r.key == key), None)
    if value is None:
        if row is not None:
            await ArtifactData.delete_many({'id': str(row.id)})
        return
    if len(value.encode('utf-8')) > MAX_DATA_VALUE:
        raise PageError('too_big', f'A value can be at most {MAX_DATA_VALUE // 1024} KB')
    total = sum(len((r.value or '').encode('utf-8')) for r in rows if r is not row) + len(value.encode('utf-8'))
    if total > MAX_DATA_TOTAL:
        raise PageError('too_big', 'This page has saved as much data as it may')
    if row is None:
        if len(rows) >= MAX_DATA_KEYS:
            raise PageError('too_many', f'A page can save at most {MAX_DATA_KEYS} values')
        await ArtifactData(page_id=str(page.id), user_id=owner, key=key, value=value, updated=now()).save()
    else:
        await ArtifactData.update_one({'id': str(row.id)}, {'value': value, 'updated': now()})


# ------------------------------------------------------------------ files agents wrote

DOC_EXTENSIONS = {
    '.md': 'text/markdown', '.markdown': 'text/markdown', '.txt': 'text/plain', '.html': 'text/html',
    '.htm': 'text/html', '.csv': 'text/csv', '.tsv': 'text/tab-separated-values', '.json': 'application/json',
    '.svg': 'image/svg+xml', '.xml': 'application/xml', '.yaml': 'text/yaml', '.yml': 'text/yaml',
    '.pdf': 'application/pdf', '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    '.pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    '.rtf': 'application/rtf', '.tex': 'text/x-tex',
}
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_FILES_PER_USER = 1000


async def record_written_file(*, owner_id: str, path: str, agent_id: str = '', session_id: str = '',
                              task_id: str = '') -> None:
    """Remember a document an agent wrote, so it shows on the Artifacts page.
    Code and config files aren't listed; only document-like files."""
    from cognitrix.artifact_pages.models import ArtifactFile

    if not owner_id or not path:
        return
    file = Path(path)
    mime = DOC_EXTENSIONS.get(file.suffix.lower())
    if mime is None:
        return
    try:
        size = file.stat().st_size
    except OSError:
        return
    stamp = now()
    rows = await ArtifactFile.find({'owner_id': owner_id, 'path': str(file)}) or []
    if rows:
        # The latest writer owns the row: its chat and task replace the old ones
        # together, so a file rewritten from another project moves there.
        origin = {'agent_id': agent_id, 'session_id': session_id, 'task_id': task_id} \
            if session_id or task_id else {'agent_id': agent_id or rows[0].agent_id}
        await ArtifactFile.update_one({'id': str(rows[0].id)}, {'size_bytes': size, 'updated': stamp, **origin})
        return
    if len(await ArtifactFile.find({'owner_id': owner_id}) or []) >= MAX_FILES_PER_USER:
        return
    await ArtifactFile(owner_id=owner_id, agent_id=agent_id, session_id=session_id, task_id=task_id,
                       path=str(file), name=file.name, mime_type=mime, size_bytes=size,
                       created=stamp, updated=stamp).save()


WRITTEN_PREFIX = 'Written to file: '


def written_path(tool_name: str | None, result: Any) -> str | None:
    """The file a successful Write call created or replaced, from its result text."""
    if str(tool_name or '').strip().lower() != 'write' or not isinstance(result, str):
        return None
    first = result.strip().splitlines()[0] if result.strip() else ''
    if not first.startswith(WRITTEN_PREFIX):
        return None
    return first[len(WRITTEN_PREFIX):].strip() or None
