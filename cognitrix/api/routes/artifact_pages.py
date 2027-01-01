"""Artifacts: pages agents publish, plus the images and documents they made.

Browser sessions only (``jwt_only``), except the two public pieces at the end:
a public link's details and the sandboxed frame a page is shown in.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel

from cognitrix.artifact_pages import comments as page_comments
from cognitrix.artifact_pages import frame, pdf, store
from cognitrix.artifact_pages.models import ArtifactFile, ArtifactPage
from cognitrix.common.security import AuthContext, jwt_only
from cognitrix.session_ownership import principal_key

logger = logging.getLogger('cognitrix.log')

artifact_pages_api = APIRouter(prefix='/artifact-pages')
artifact_frame_api = APIRouter()


def _me(ctx: AuthContext) -> str:
    return principal_key(ctx.user)


def _bad(exc: store.PageError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.message)


async def _page(page_id: str, ctx: AuthContext) -> tuple[ArtifactPage, str]:
    try:
        return await store.page_for(page_id, _me(ctx))
    except store.PageError as exc:
        raise _bad(exc)


def _frame_url(page: ArtifactPage, version: int, viewer: str, *, version_id: str = '') -> str:
    return f'/api/v1/artifact-frame/{frame.frame_token(str(page.id), version, viewer, version_id=version_id)}'


def _my_name(ctx: AuthContext) -> str:
    user = ctx.user
    return str(getattr(user, 'name', '') or getattr(user, 'email', '') or 'Someone')


# ------------------------------------------------------------------ list

def _image_row(row: Any, agents: dict[str, str]) -> dict[str, Any]:
    return {
        'id': str(row.id), 'kind': 'image', 'title': (row.prompt or row.filename or 'Generated image')[:120],
        'mime_type': row.mime_type, 'session_id': row.session_id,
        'agent': {'id': row.agent_id, 'name': agents.get(str(row.agent_id or ''), '')} if row.agent_id else None,
        'width': row.width, 'height': row.height, 'size_bytes': row.size_bytes,
        'created': row.created_at, 'updated': row.created_at,
    }


def _file_row(row: ArtifactFile, agents: dict[str, str]) -> dict[str, Any]:
    return {
        'id': str(row.id), 'kind': 'file', 'title': row.name, 'mime_type': row.mime_type,
        'path': row.path, 'session_id': row.session_id, 'task_id': row.task_id,
        'agent': {'id': row.agent_id, 'name': agents.get(row.agent_id, '')} if row.agent_id else None,
        'size_bytes': row.size_bytes, 'created': row.created, 'updated': row.updated,
    }


@artifact_pages_api.get('')
async def list_artifacts(ctx: AuthContext = Depends(jwt_only), session_id: str = '', task_id: str = '',
                         project_id: str = ''):
    """Pages I can open, and the images and documents my agents made.

    With ``session_id``, only what that chat made (the chat's side panel);
    with ``task_id``, only what that task made (its results); with
    ``project_id``, the project's Library (see ``_project_library``)."""
    from cognitrix.api.routes.produced_files import _details as delivered_row
    from cognitrix.artifacts import Artifact
    from cognitrix.produced_files.models import ProducedFile
    from cognitrix.projects import library

    me = _me(ctx)
    if project_id:
        return await _project_library(me, project_id)
    people, agents = await store.names()
    counts = await store.open_comment_counts()
    visible = await store.visible_pages(me)
    from cognitrix.devices import blobs

    owner_pages = [p for p, role in visible if role == store.ROLE_OWNER]
    page_avails = await blobs.pages_availability_batch_async(owner_pages) if owner_pages else {}
    pages = []
    for page, role in visible:
        shown_ver: int | None = None
        if not store.can_edit(role) and int(page.share_version or 0) > 0:
            shown_ver, _ = await store.viewer_version_resolved(page, role)
        pages.append(store.project(
            page, role, people=people, agents=agents, comments=counts.get(str(page.id), 0),
            availability=page_avails.get(str(page.id)) if role == store.ROLE_OWNER else None,
            shown_version=shown_ver,
        ))
    images = []
    try:
        for row in await Artifact.find({'user_id': me}) or []:
            if row.run_id is None and (row.origin or 'generated') == 'generated' and row.mime_type.startswith('image/'):
                images.append(_image_row(row, agents))
    except Exception:
        images = []
    images.sort(key=lambda r: r['created'] or '', reverse=True)
    delivered_rows = [r for r in await ProducedFile.find({'owner_id': me}) or [] if r.shown]
    delivered_rows.sort(key=lambda r: (r.created or '', str(r.id)), reverse=True)
    file_rows = list(await ArtifactFile.find({'owner_id': me}) or [])
    if session_id:
        pages = [p for p in pages if str(p.get('session_id') or '') == session_id]
        images = [r for r in images if str(r.get('session_id') or '') == session_id]
        file_rows = [r for r in file_rows if str(r.session_id or '') == session_id]
        delivered_rows = [r for r in delivered_rows if str(r.session_id or '') == session_id]
    if task_id:
        from cognitrix.artifact_pages.guidance import related_pages

        made = {str(p.id) for p in await related_pages(me, task_id=task_id)}
        pages = [p for p in pages if p['id'] in made]
        images = []
        file_rows = [r for r in file_rows if str(r.task_id or '') == task_id]
        delivered_rows = [r for r in delivered_rows if str(r.task_id or '') == task_id]
    delivered_rows = delivered_rows[:500]
    files = [_file_row(r, agents) for r in library.without_delivered(file_rows, delivered_rows)]
    files.sort(key=lambda r: r['updated'] or '', reverse=True)
    from cognitrix.devices import blobs

    pf_avails = await blobs.produced_files_availability_batch_async(delivered_rows)
    delivered = [delivered_row(r, agents, availability=pf_avails.get(str(r.id))) for r in delivered_rows]
    return {'pages': pages, 'images': images, 'files': files, 'delivered': delivered,
            'public_links': store.public_links_allowed()}


async def _project_library(me: str, project_id: str) -> dict[str, Any]:
    """Everything made in one of my projects' chats and tasks (projects/library.py):
    pages I may open, documents agents wrote, files they delivered, images
    (task run images with the run link that serves them) and ``project.app_ids``
    for the apps built there. ``project.id`` echoes the project, so the page
    can tell a scoped answer from an older engine's whole-account one."""
    from cognitrix.api.routes.produced_files import _details as delivered_row
    from cognitrix.projects import library
    from cognitrix.projects.store import project_of

    if await project_of(me, project_id) is None:
        raise HTTPException(status_code=404, detail='Project not found')
    where = await library.scope(me, project_id)
    people, agents = await store.names()
    counts = await store.open_comment_counts()
    proj_pages = await library.project_pages(me, where)
    delivered = await library.delivered_files(me, where)
    from cognitrix.devices import blobs

    owner_proj_pages = [p for p, role in proj_pages if role == store.ROLE_OWNER]
    page_avails = await blobs.pages_availability_batch_async(owner_proj_pages) if owner_proj_pages else {}
    pf_avails = await blobs.produced_files_availability_batch_async(delivered)
    pages = []
    for page, role in proj_pages:
        shown_ver: int | None = None
        if not store.can_edit(role) and int(page.share_version or 0) > 0:
            shown_ver, _ = await store.viewer_version_resolved(page, role)
        pages.append(store.project(
            page, role, people=people, agents=agents, comments=counts.get(str(page.id), 0),
            availability=page_avails.get(str(page.id)) if role == store.ROLE_OWNER else None,
            shown_version=shown_ver,
        ))
    files = [_file_row(r, agents) for r in library.without_delivered(await library.project_files(me, where), delivered)]
    images = [_image_row(r, agents) for r in await library.chat_images(me, where)]
    for row, run in await library.task_images(me, where):
        images.append({**_image_row(row, agents), 'task_id': str(run.task_id),
                       'source_path': f'/tasks/{run.task_id}/runs/{run.id}/artifacts/{row.id}'})
    images.sort(key=lambda r: r['created'] or '', reverse=True)
    app_ids = sorted(str(app.id) for app, _ in await library.project_apps(me, where))
    return {'pages': pages, 'images': images, 'files': files,
            'delivered': [delivered_row(r, agents, availability=pf_avails.get(str(r.id))) for r in delivered],
            'public_links': store.public_links_allowed(),
            'project': {'id': project_id, 'app_ids': app_ids}}


@artifact_pages_api.get('/pinned')
async def pinned(ctx: AuthContext = Depends(jwt_only)):
    """Pages pinned to my dashboard, with a frame address for each."""
    from cognitrix.devices import blobs

    me = _me(ctx)
    people, agents = await store.names()
    visible = [(page, role) for page, role in await store.visible_pages(me) if role == store.ROLE_OWNER and page.pinned]
    page_avails = await blobs.pages_availability_batch_async([p for p, _ in visible])
    out = []
    for page, role in visible:
        out.append({**store.project(page, role, people=people, agents=agents, availability=page_avails.get(str(page.id))),
                    'frame_url': _frame_url(page, page.version, me, version_id=str(page.head_version_id or '')),
                    'allowed_powers': await store.allowed_powers(page, me),
                    'task': await store.task_info(page.task_id)})
    return {'pages': out}


# ------------------------------------------------------------------ files

async def _my_file(file_id: str, ctx: AuthContext) -> ArtifactFile:
    row = await ArtifactFile.get(file_id)
    if row is None or row.owner_id != _me(ctx):
        raise HTTPException(status_code=404, detail='File not found')
    return row


@artifact_pages_api.get('/files/{file_id}')
async def get_file(file_id: str, download: bool = False, ctx: AuthContext = Depends(jwt_only)):
    from pathlib import Path

    row = await _my_file(file_id, ctx)
    path = Path(row.path)
    if not path.is_file() or path.is_symlink():
        raise HTTPException(status_code=404, detail='That file was moved or deleted')
    if path.stat().st_size > store.MAX_FILE_BYTES:
        raise HTTPException(status_code=413, detail='That file is too big to open here')
    # Never rendered as a page in the app's own origin.
    mime = row.mime_type if download or not row.mime_type.startswith(('text/html', 'image/svg')) else 'text/plain'
    return FileResponse(path, media_type=mime, filename=row.name if download else None,
                        headers={'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
                                 'Content-Security-Policy': "default-src 'none'; sandbox"})


@artifact_pages_api.delete('/files/{file_id}')
async def forget_file(file_id: str, ctx: AuthContext = Depends(jwt_only)):
    """Take a file off the list (the file itself stays where it is)."""
    row = await _my_file(file_id, ctx)
    await ArtifactFile.delete_many({'id': str(row.id)})
    return {'removed': True}


class PublishFile(BaseModel):
    title: str | None = None


@artifact_pages_api.post('/files/{file_id}/publish')
async def publish_file(file_id: str, body: PublishFile | None = None, ctx: AuthContext = Depends(jwt_only)):
    """Turn a Markdown or HTML file into a page, so it can be shared and commented on."""
    from pathlib import Path

    row = await _my_file(file_id, ctx)
    fmt = {'text/markdown': 'markdown', 'text/plain': 'markdown', 'text/html': 'html'}.get(row.mime_type)
    if fmt is None:
        raise HTTPException(status_code=400, detail='Only Markdown, text and HTML files can become pages')
    path = Path(row.path)
    if not path.is_file() or path.stat().st_size > store.MAX_BYTES:
        raise HTTPException(status_code=404, detail='That file was moved, deleted or is too big')
    text = path.read_text(encoding='utf-8', errors='replace')
    if row.mime_type == 'text/plain':
        text = '```\n' + text + '\n```'
    try:
        page, _ = await store.publish(user_key=_me(ctx), title=(body.title if body else None) or row.name,
                                      content=text, fmt=fmt, agent_id=row.agent_id, session_id=row.session_id,
                                      from_task=row.task_id)
    except store.PageError as exc:
        raise _bad(exc)
    return {'id': str(page.id)}


# ------------------------------------------------------------------ one page

def _made_on_name(device_id: str, members: dict[str, dict[str, Any]] | None = None) -> str:
    if not device_id:
        return ''
    if members is not None:
        info = members.get(device_id)
        return str((info or {}).get('name') or device_id) if members else device_id
    from cognitrix.devices import turns

    loaded = turns.members()
    return str((loaded.get(device_id) or {}).get('name') or device_id) if loaded else device_id


@artifact_pages_api.get('/{page_id}')
async def get_page(page_id: str, ctx: AuthContext = Depends(jwt_only)):
    from cognitrix.devices import blobs, turns

    page, role = await _page(page_id, ctx)
    me = _me(ctx)
    people, agents = await store.names()
    counts = await store.open_comment_counts()
    rows = await store.versions(page)
    if role == store.ROLE_OWNER:
        members = await asyncio.to_thread(turns.members)
        avail = await blobs.page_availability_async(page)
    elif store.can_edit(role):
        members, avail = await asyncio.to_thread(turns.members), None
    else:
        members, avail = {}, None
    shown, shown_row = await store.viewer_version_resolved(page, role, rows=rows)
    if store.can_edit(role):
        version_items = [{
            'id': str(v.id),
            'number': v.number,
            'note': v.note,
            'created': v.created,
            'size_bytes': v.size_bytes,
            'by_task': bool(v.task_id),
            'parent_version_id': v.parent_version_id,
            'made_on': v.made_on,
            'made_on_name': _made_on_name(v.made_on, members),
        } for v in rows]
        shown_vid = str(shown_row.id) if shown_row is not None else (
            str(page.head_version_id or '') if int(shown) == int(page.version or 0) else ''
        )
    else:
        shown_vid = str(shown_row.id) if shown_row is not None else ''
        version_items = [{
            'id': shown_vid,
            'number': shown,
            'note': '',
            'created': shown_row.created if shown_row is not None else page.updated,
            'size_bytes': shown_row.size_bytes if shown_row is not None else page.size_bytes,
            'by_task': False,
            'parent_version_id': '',
            'made_on': '',
            'made_on_name': '',
        }]
    return {
        **store.project(
            page, role, people=people, agents=agents, comments=counts.get(str(page.id), 0),
            availability=avail, shown_version=shown,
        ),
        'frame_url': _frame_url(page, shown, me, version_id=shown_vid),
        'versions': version_items,
        'task': await store.task_info(page.task_id) if page.task_id else None,
        'origin': await store.origin_info(page) if role == store.ROLE_OWNER else None,
        'allowed_powers': await store.allowed_powers(page, me),
        'consent_asked': await store.consent(page, me) is not None,
        'share_version': page.share_version,
        'public_url': f'/s/{page.public_token}' if page.public and page.public_token and store.public_links_allowed() and role == store.ROLE_OWNER else '',
    }


def _version_for(page: ArtifactPage, role: str, v: int | None) -> int:
    if v is None or v == 0:
        return store.viewer_version(page, role)
    if v < 1 or v > page.version:
        raise HTTPException(status_code=404, detail='Version not found')
    return v


async def _resolve_version(page: ArtifactPage, role: str, v: int | None, version_id: str = '') -> tuple[int, str]:
    """Validate requested ``(v, version_id)`` against ``page`` and ``role``.

    View-only recipients can only access the canonical ``viewer_version_row``
    and can never pivot to unshared or non-canonical sibling versions via
    ``version_id``. Editors and owners addressing a specific ``version_id``
    may access any retained version row on this page (including concurrent
    versions whose ``number > page.version``).
    """
    vid = str(version_id or '').strip()
    if not store.can_edit(role):
        shown, canonical = await store.viewer_version_resolved(page, role)
        if canonical is None and store.has_frozen_share_id(page, role):
            raise HTTPException(status_code=404, detail='Version not found')
        if v is not None and v != 0 and int(v) != shown:
            raise HTTPException(status_code=404, detail='Version not found')
        canonical_vid = str(canonical.id) if canonical is not None else ''
        if vid:
            if not canonical_vid or vid != canonical_vid:
                raise HTTPException(status_code=404, detail='Version not found')
            return shown, canonical_vid
        return shown, canonical_vid
    if not vid:
        return _version_for(page, role, v), ''
    from cognitrix.artifact_pages.models import ArtifactVersion

    ver = await ArtifactVersion.get(vid)
    if ver is None or str(ver.page_id) != str(page.id) or int(ver.number) < 1:
        raise HTTPException(status_code=404, detail='Version not found')
    ver_num = int(ver.number)
    if v is not None and v != 0 and int(v) != ver_num:
        raise HTTPException(status_code=404, detail='Version not found')
    return ver_num, str(ver.id)


@artifact_pages_api.get('/{page_id}/frame')
async def frame_url(page_id: str, v: int | None = None, ctx: AuthContext = Depends(jwt_only),
                    version_id: str = ''):
    page, role = await _page(page_id, ctx)
    number, vid = await _resolve_version(page, role, v, version_id)
    return {'url': _frame_url(page, number, _me(ctx), version_id=vid), 'version': number,
            'version_id': vid, 'latest': page.version}


async def _read_page_source(page: ArtifactPage, role: str, v: int | None,
                            version_id: str = '') -> tuple[int, str, str]:
    number, vid = await _resolve_version(page, role, v, version_id)
    resolved_vid = vid
    if not resolved_vid:
        if number == int(page.version) and page.head_version_id:
            resolved_vid = str(page.head_version_id)
        else:
            from cognitrix.artifact_pages.models import ArtifactVersion

            rows = await ArtifactVersion.find({'page_id': str(page.id), 'number': number}) or []
            if rows:
                resolved_vid = str(
                    sorted(rows, key=lambda r: (str(r.created or ''), str(r.id)), reverse=True)[0].id
                )
    try:
        source = await store.read_source_async(page, number, version_id=resolved_vid)
    except store.PageError as exc:
        raise _bad(exc)
    return number, resolved_vid, source


_UNSAFE_FILENAME_RE = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|;]+')


def _clean_pdf_stem(raw: str) -> str:
    clean = ' '.join(_UNSAFE_FILENAME_RE.sub(' ', raw).split())
    if clean.lower().endswith('.pdf'):
        clean = clean[:-4]
    clean = clean.strip(' .')
    if clean.lower().endswith('.pdf'):
        clean = clean[:-4].strip(' .')
    clean = clean[:120].strip(' .')
    return clean or 'artifact'


def _pdf_content_disposition(title: str) -> str:
    utf8_stem = _clean_pdf_stem(str(title or ''))
    utf8_name = f'{utf8_stem}.pdf'
    ascii_raw = unicodedata.normalize('NFKD', utf8_stem).encode('ascii', 'ignore').decode('ascii')
    ascii_name = f'{_clean_pdf_stem(ascii_raw)}.pdf'
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(utf8_name, safe="")}'


@artifact_pages_api.get('/{page_id}/source')
async def page_source(page_id: str, v: int | None = None, ctx: AuthContext = Depends(jwt_only),
                      version_id: str = ''):
    page, role = await _page(page_id, ctx)
    number, resolved_vid, source = await _read_page_source(page, role, v, version_id)
    return {'version': number, 'version_id': resolved_vid, 'format': page.format, 'source': source}


@artifact_pages_api.get('/{page_id}/pdf')
async def page_pdf(page_id: str, v: int | None = None, ctx: AuthContext = Depends(jwt_only),
                   version_id: str = ''):
    page, role = await _page(page_id, ctx)
    if page.format not in pdf.SUPPORTED_FORMATS:
        raise HTTPException(status_code=400, detail='Only Markdown and HTML pages can be downloaded as PDF.')
    _number, _resolved_vid, source = await _read_page_source(page, role, v, version_id)
    try:
        pdf_bytes, engine = await pdf.render_pdf(page, source, _me(ctx))
    except store.PageError as exc:
        raise _bad(exc)
    headers = {
        'Content-Disposition': _pdf_content_disposition(page.title),
        'Cache-Control': 'private, no-store',
        'X-Content-Type-Options': 'nosniff',
    }
    if role == store.ROLE_OWNER:
        headers['X-Cognitrix-PDF-Engine'] = engine
    return Response(
        content=pdf_bytes,
        media_type='application/pdf',
        headers=headers,
    )


class PinOfflineBody(BaseModel):
    pinned: bool = True


@artifact_pages_api.put('/{page_id}/pin-offline')
async def pin_offline(page_id: str, body: PinOfflineBody, ctx: AuthContext = Depends(jwt_only)):
    """Pin or unpin this artifact page's local cache on this device."""
    from cognitrix.devices import blobs

    page, role = await _page(page_id, ctx)
    if role != store.ROLE_OWNER:
        raise HTTPException(status_code=403, detail='Only its owner can pin it offline')
    res = await asyncio.to_thread(
        blobs.set_pinned, 'artifact_pages', str(page.id), bool(body.pinned), owner_id=_me(ctx),
    )
    if body.pinned:
        blobs.schedule_mirror_if_running()
    avail = await blobs.page_availability_async(page)
    return {'ok': True, 'pinned_offline': bool(res['pinned_offline']), 'availability': avail}


class NewDocument(BaseModel):
    title: str = ''
    format: Literal['sheet', 'whiteboard', 'markdown']
    content: str | None = None


BLANK = {
    'sheet': '{"tabs":[{"name":"Sheet1","cells":{}}]}',
    'whiteboard': '{"items":[]}',
    'markdown': '',
}
_DEFAULT_DOC_TITLES = {
    'sheet': 'Untitled sheet',
    'whiteboard': 'Untitled whiteboard',
    'markdown': 'Untitled document',
}


@artifact_pages_api.post('')
async def new_document(body: NewDocument, ctx: AuthContext = Depends(jwt_only)):
    """A sheet, whiteboard, or markdown snapshot a person starts themselves (agents use Publish Artifact)."""
    title = body.title.strip() or _DEFAULT_DOC_TITLES[body.format]
    if body.format == 'markdown':
        content = body.content if body.content is not None else BLANK['markdown']
        if not content.strip():
            raise HTTPException(status_code=400, detail='Markdown content is required')
    else:
        content = BLANK[body.format]
    try:
        page, _ = await store.publish(user_key=_me(ctx), title=title, content=content, fmt=body.format)
    except store.PageError as exc:
        raise _bad(exc)
    return {'id': str(page.id), 'title': page.title}


class ContentBody(BaseModel):
    content: str
    base_version: int
    base_version_id: str = ''


@artifact_pages_api.put('/{page_id}/content')
async def save_content(page_id: str, body: ContentBody, ctx: AuthContext = Depends(jwt_only)):
    """A person's edit to a sheet or whiteboard (409 when it changed since they opened it)."""
    page, _role = await _page(page_id, ctx)
    try:
        page = await store.save_edit(page, user_key=_me(ctx), name=_my_name(ctx), content=body.content,
                                     base_version=body.base_version, base_version_id=body.base_version_id)
    except store.PageError as exc:
        raise _bad(exc)
    return {'version': page.version, 'head_version_id': page.head_version_id, 'updated': page.updated}


class PageUpdate(BaseModel):
    title: str | None = None
    pinned: bool | None = None


@artifact_pages_api.patch('/{page_id}')
async def update_page(page_id: str, body: PageUpdate, ctx: AuthContext = Depends(jwt_only)):
    page, role = await _page(page_id, ctx)
    changes: dict[str, Any] = {}
    if body.title is not None:
        if not store.can_edit(role):
            raise HTTPException(status_code=403, detail='Only people who can edit it may rename it')
        title = ' '.join(body.title.split())[:store.MAX_TITLE]
        if not title:
            raise HTTPException(status_code=400, detail='A title is needed')
        changes['title'] = title
    if body.pinned is not None:
        if role != store.ROLE_OWNER:
            raise HTTPException(status_code=403, detail='Only its owner can pin it')
        changes['pinned'] = bool(body.pinned)
    if changes:
        await ArtifactPage.update_one({'id': str(page.id)}, changes)
    return {'ok': True, **changes}


class RestoreBody(BaseModel):
    version: int
    version_id: str = ''


@artifact_pages_api.post('/{page_id}/restore')
async def restore_version(page_id: str, body: RestoreBody, ctx: AuthContext = Depends(jwt_only)):
    page, role = await _page(page_id, ctx)
    if not store.can_edit(role):
        raise HTTPException(status_code=403, detail='Only people who can edit it may restore a version')
    number, vid = await _resolve_version(page, role, body.version, body.version_id)
    try:
        page = await store.restore(page, number, page.owner_id, version_id=vid)
    except store.PageError as exc:
        raise _bad(exc)
    return {'version': page.version, 'head_version_id': page.head_version_id}


@artifact_pages_api.delete('/{page_id}')
async def delete_page(page_id: str, ctx: AuthContext = Depends(jwt_only)):
    page, role = await _page(page_id, ctx)
    if role != store.ROLE_OWNER:
        raise HTTPException(status_code=403, detail='Only its owner can delete it')
    await store.delete_page(page)
    return {'deleted': True}


# ------------------------------------------------------------------ sharing

class ShareEntry(BaseModel):
    user_id: str
    role: Literal['view', 'edit'] = 'view'


class SharingUpdate(BaseModel):
    people: list[ShareEntry] | None = None
    everyone: Literal['view', 'edit', ''] | None = None
    public: bool | None = None
    share_version: int | None = None
    share_version_id: str | None = None


async def _sharing_view(page: ArtifactPage, me: str) -> dict[str, Any]:
    from cognitrix.api.routes.agents import _people, _person

    directory = {p['id']: p for p in (_person(u) for u in await _people())}
    given = store.shares(page)
    return {
        'people': [{**directory.get(key, {'id': key, 'name': 'Someone who left', 'email': ''}), 'role': role}
                   for key, role in given.items() if key != store.EVERYONE],
        'everyone': given.get(store.EVERYONE, ''),
        'public': bool(page.public) and store.public_links_allowed(),
        'public_url': f'/s/{page.public_token}' if page.public and page.public_token else '',
        'public_links': store.public_links_allowed(),
        'share_version': page.share_version,
        'share_version_id': page.share_version_id,
        'version': page.version,
        'directory': sorted((p for key, p in directory.items() if key != me), key=lambda p: p['name'].lower()),
    }


@artifact_pages_api.get('/{page_id}/sharing')
async def get_sharing(page_id: str, ctx: AuthContext = Depends(jwt_only)):
    page, role = await _page(page_id, ctx)
    if role != store.ROLE_OWNER:
        raise HTTPException(status_code=403, detail='Only its owner can share it')
    return await _sharing_view(page, _me(ctx))


@artifact_pages_api.put('/{page_id}/sharing')
async def set_sharing(page_id: str, body: SharingUpdate, ctx: AuthContext = Depends(jwt_only)):
    from cognitrix.agents.access import owner_key
    from cognitrix.api.routes.agents import _people

    page, role = await _page(page_id, ctx)
    if role != store.ROLE_OWNER:
        raise HTTPException(status_code=403, detail='Only its owner can share it')
    people = None
    if body.people is not None:
        known = {owner_key(u) for u in await _people()}
        people = {}
        for entry in body.people[:200]:
            if entry.user_id not in known:
                raise HTTPException(status_code=400, detail='That person has no account on this server')
            people[entry.user_id] = entry.role
    try:
        page = await store.set_sharing(page, people=people, everyone=body.everyone, public=body.public,
                                       share_version=body.share_version,
                                       share_version_id=body.share_version_id)
    except store.PageError as exc:
        raise _bad(exc)
    return await _sharing_view(page, _me(ctx))


@artifact_pages_api.get('/{page_id}/channels')
async def chat_apps(page_id: str, ctx: AuthContext = Depends(jwt_only)):
    """My linked chat apps (Slack, Telegram, ...) a link can be sent to."""
    from cognitrix.models.chat_channel import ChatChannel

    await _page(page_id, ctx)
    rows = await ChatChannel.find({'user_id': _me(ctx)}) or []
    return {'channels': [{'id': str(r.id), 'kind': r.kind, 'name': r.bot_name or r.kind.title()}
                         for r in rows if r.enabled and getattr(r, 'chat_id', '')]}


class SendBody(BaseModel):
    channel_id: str
    url: str


@artifact_pages_api.post('/{page_id}/send')
async def send_link(page_id: str, body: SendBody, ctx: AuthContext = Depends(jwt_only)):
    from cognitrix.channels.service import get_service
    from cognitrix.models.chat_channel import ChatChannel

    page, _ = await _page(page_id, ctx)
    channel = await ChatChannel.get(body.channel_id)
    if channel is None or channel.user_id != _me(ctx) or not getattr(channel, 'chat_id', ''):
        raise HTTPException(status_code=404, detail='Chat app not found')
    if not body.url.startswith(('http://', 'https://')) or len(body.url) > 500:
        raise HTTPException(status_code=400, detail='Not a link')
    service = get_service()
    if service is None:
        raise HTTPException(status_code=503, detail='Chat apps are not running')
    sent = await service._push(channel, f'{page.title}\n{body.url}')
    if not sent:
        raise HTTPException(status_code=502, detail="The chat app didn't take the message")
    return {'sent': True}


# ------------------------------------------------------------------ comments

class CommentBody(BaseModel):
    body: str
    thread_id: str = ''
    anchor: dict | None = None
    version: int = 0
    version_id: str = ''
    send_to_agent: bool = False


@artifact_pages_api.get('/{page_id}/comments')
async def list_comments(page_id: str, ctx: AuthContext = Depends(jwt_only)):
    page, role = await _page(page_id, ctx)
    rows = await page_comments.thread_rows(str(page.id))
    can_send = store.can_edit(role) and bool(page.agent_id)
    return {'threads': page_comments.threads(rows), 'can_send': can_send,
            # People who can only view may ask the agent a question; it answers in the thread.
            'can_ask': bool(page.agent_id) and not can_send and page_comments.viewer_questions_on()}


@artifact_pages_api.post('/{page_id}/comments')
async def add_comment(page_id: str, body: CommentBody, ctx: AuthContext = Depends(jwt_only)):
    page, role = await _page(page_id, ctx)
    me = _me(ctx)
    people, agents = await store.names()
    agent_name = agents.get(page.agent_id, '')
    wants_agent = body.send_to_agent or page_comments.mentions_agent(body.body, agent_name)
    may_send = store.can_edit(role) and bool(page.agent_id)
    comment_version = body.version or store.viewer_version(page, role)
    comment_vid = ''
    if body.version_id:
        comment_version, comment_vid = await _resolve_version(page, role, body.version or None, body.version_id)
    elif not store.can_edit(role):
        comment_version, comment_vid = await _resolve_version(page, role, body.version or None, '')
    try:
        row = await page_comments.add(page, author_id=me, author_name=_my_name(ctx), body=body.body,
                                      thread_id=body.thread_id, anchor=body.anchor,
                                      version=comment_version, version_id=comment_vid,
                                      send_to_agent=wants_agent and may_send)
    except store.PageError as exc:
        raise _bad(exc)
    status = ''
    if wants_agent and may_send:
        status = await page_comments.send_to_agent(page, row)
        if status != 'sent':
            from cognitrix.artifact_pages.models import ArtifactComment

            await ArtifactComment.update_one({'id': str(row.id)}, {'sent_to_agent': False})
    elif wants_agent and page.agent_id and page_comments.viewer_questions_on():
        # A viewer's question: answered in the thread from the page alone, with no tools.
        status = await page_comments.answer_viewer(page, row)
    elif wants_agent and body.send_to_agent:
        status = 'Only people who can edit this artifact can send comments to its agent.'
    await page_comments.notify(page, row, people=people)
    rows = await page_comments.thread_rows(str(page.id))
    return {'id': str(row.id), 'agent': status, 'threads': page_comments.threads(rows)}


class ResolveBody(BaseModel):
    resolved: bool = True


@artifact_pages_api.post('/{page_id}/comments/{thread_id}/resolve')
async def resolve_thread(page_id: str, thread_id: str, body: ResolveBody, ctx: AuthContext = Depends(jwt_only)):
    page, _ = await _page(page_id, ctx)
    try:
        await page_comments.set_resolved(page, thread_id, body.resolved)
    except store.PageError as exc:
        raise _bad(exc)
    rows = await page_comments.thread_rows(str(page.id))
    return {'threads': page_comments.threads(rows)}


# ------------------------------------------------------------------ page powers

class ConsentBody(BaseModel):
    allowed: list[str] = []


@artifact_pages_api.put('/{page_id}/consent')
async def set_consent(page_id: str, body: ConsentBody, ctx: AuthContext = Depends(jwt_only)):
    page, _ = await _page(page_id, ctx)
    return {'allowed': await store.set_consent(page, _me(ctx), body.allowed)}


class BridgeCall(BaseModel):
    kind: str
    payload: dict = {}


ASK_MAX_PROMPT = 8000


@artifact_pages_api.post('/{page_id}/bridge')
async def bridge(page_id: str, body: BridgeCall, ctx: AuthContext = Depends(jwt_only)):
    """A call a page made through ``window.cognitrix``, relayed by the viewer's window."""
    page, _ = await _page(page_id, ctx)
    me = _me(ctx)
    power = body.kind.split('.', 1)[0]
    if power not in (page.powers or []):
        raise HTTPException(status_code=403, detail=f'This page did not ask to use "{power}"')
    if power not in await store.allowed_powers(page, me):
        raise HTTPException(status_code=403, detail=f'You have not allowed this page to use "{power}"')
    payload = body.payload or {}
    try:
        if body.kind == 'ask':
            return {'value': await _ask(page, me, str(payload.get('prompt') or ''))}
        if body.kind.startswith('data.'):
            scope = 'shared' if payload.get('shared') else 'mine'
            if body.kind == 'data.get':
                return {'value': await store.data_get(page, me, scope, str(payload.get('key') or ''))}
            if body.kind == 'data.list':
                return {'value': await store.data_get(page, me, scope, None)}
            if body.kind == 'data.set':
                value = payload.get('value')
                await store.data_set(page, me, scope, str(payload.get('key') or ''),
                                     value if isinstance(value, str) else json.dumps(value))
                return {'value': True}
            if body.kind == 'data.remove':
                await store.data_set(page, me, scope, str(payload.get('key') or ''), None)
                return {'value': True}
        if body.kind == 'apps.list':
            return {'value': await _apps_list(me)}
        if body.kind == 'apps.call':
            return {'value': await _apps_call(me, str(payload.get('app') or ''), str(payload.get('tool') or ''),
                                              payload.get('arguments') or {})}
    except store.PageError as exc:
        raise _bad(exc)
    raise HTTPException(status_code=400, detail='Unknown call')


async def _ask(page: ArtifactPage, me: str, prompt: str) -> str:
    from cognitrix.channels.formatting import strip_reasoning
    from cognitrix.meetings.notes import MeetingError, _agent_llm
    from cognitrix.providers import harness, side

    prompt = prompt.strip()[:ASK_MAX_PROMPT]
    if not prompt:
        raise store.PageError('empty', 'Ask something')
    try:
        # The viewer's own agent answers (and their model key pays for it):
        # the page's agent if they can use it, otherwise their main one.
        agent = await _agent_llm(me, page.agent_id)
    except MeetingError as exc:
        raise store.PageError('no_agent', str(exc))
    llm = agent.llm
    provider = str(getattr(llm, 'provider', '') or '').strip().lower()
    if llm is not None and harness.is_harness(provider):
        key = harness.harness_key(provider)
        if not getattr(llm, 'is_headless_harness', False):
            if key in harness.STRICT_TOOL_FREE_HARNESSES:
                model = side.harness_model_for_tier(
                    key, tier='fast', source_model=str(getattr(llm, 'model', '') or ''),
                )
                llm = side.HeadlessHarnessLLM(
                    provider=key,
                    model=model,
                    tier='fast',
                    strict_tool_free=True,
                )
            else:
                llm, _why = side.background_llm(llm, tier='fast', strict_tool_free=True)
                if llm is None:
                    raise store.PageError(
                        'model_error',
                        'This page requires an API key or a strict tool-free CLI harness.',
                        502,
                    )
        elif not getattr(llm, 'strict_tool_free', False):
            if key in harness.STRICT_TOOL_FREE_HARNESSES:
                llm = llm.model_copy(update={'strict_tool_free': True})
            else:
                llm, _why = side.background_llm(llm, tier='fast', strict_tool_free=True)
                if llm is None:
                    raise store.PageError(
                        'model_error',
                        'This page requires an API key or a strict tool-free CLI harness.',
                        502,
                    )
    system = (f'You answer questions asked from inside an interactive page titled "{page.title}". '
              'Reply with just the answer, briefly, in plain text unless the question asks for a format.')
    response = await llm([
        {'role': 'system', 'type': 'text', 'content': system},
        {'role': 'user', 'type': 'text', 'content': prompt},
    ], stream=False)
    if response is None or getattr(response, 'error', None):
        raise store.PageError('model_error', "The model couldn't be reached", 502)
    return strip_reasoning(str(getattr(response, 'llm_response', '') or '')).strip()


async def _my_apps(me: str) -> list:
    from cognitrix.mcp.registry import config_from_row
    from cognitrix.models.mcp_server import MCPServer

    rows = await MCPServer.find({'owner_id': me}) or []
    return [config_from_row(r) for r in rows if getattr(r, 'enabled', True)]


async def _apps_list(me: str, include_changes: bool = False, *, configs: list | None = None,
                     changes_for: set[str] | None = None) -> list[dict[str, Any]]:
    """The viewer's connected apps and their tools: only tools that change nothing,
    unless ``include_changes`` (installed Apps, which ask before each change).

    ``configs`` narrows it to those connected apps (an app's server code, which only
    gets the ones its owner allowed), and ``changes_for`` to the ids whose changing
    tools are listed."""
    from cognitrix.mcp import apps
    from cognitrix.mcp.client import get_dynamic_client
    from cognitrix.mcp.registry import prepare
    from cognitrix.safety.destructive_ops import mcp_only_reads

    client = await get_dynamic_client()
    out = []
    for config in (await _my_apps(me) if configs is None else configs):
        if await prepare(client, config):
            out.append({'app': config.name, 'connected': False, 'tools': []})
            continue
        with_changes = include_changes if changes_for is None else str(config.id) in changes_for
        tools = []
        for info in await apps.list_tools(client, config):
            name = str(info.get('name') or '')
            reads = mcp_only_reads(name, info.get('annotations'))
            if reads or with_changes:
                tool = {'name': name, 'description': str(info.get('description') or '')[:300]}
                if with_changes:
                    tool['changes'] = not reads
                tools.append(tool)
        out.append({'app': config.name, 'connected': True, 'tools': tools})
    return out


async def _apps_call(me: str, app: str, tool_name: str, arguments: Any, *, confirmed: bool | None = None,
                     caller: str = 'Artifact page', configs: list | None = None) -> Any:
    """Run one of the viewer's connected app tools.

    Pages (``confirmed`` None) may only read. Apps may also change things, one call at a
    time: without the person's yes for this call (``confirmed`` False) it raises
    ``confirm`` (409) for the window to ask them."""
    from cognitrix.mcp import apps
    from cognitrix.mcp.client import get_dynamic_client
    from cognitrix.mcp.registry import matches, prepare
    from cognitrix.safety.destructive_ops import mcp_only_reads
    from cognitrix.tools.mcp import _content_to_text

    config = next((c for c in (await _my_apps(me) if configs is None else configs) if matches(c, app)), None)
    if config is None:
        raise store.PageError('no_app', f'You have no connected app called "{app}"', 404)
    client = await get_dynamic_client()
    problem = await prepare(client, config)
    if problem:
        raise store.PageError('app_offline', problem, 502)
    known = {str(t.get('name')): t for t in await apps.list_tools(client, config)}
    info = known.get(tool_name)
    if info is None:
        raise store.PageError('no_tool', f'"{app}" has no tool called "{tool_name}"', 404)
    # Pages only read: any change, even one that can be undone, stays with agents and their approvals.
    if not mcp_only_reads(tool_name, info.get('annotations')):
        if confirmed is None:
            raise store.PageError('not_read_only', f'"{tool_name}" can change things, so pages may not call it', 403)
        if not confirmed:
            raise store.PageError('confirm', f'"{tool_name}" on {config.name} can change things', 409)
    result = await apps.call_tool(client, config, tool_name, arguments if isinstance(arguments, dict) else {})
    text = _content_to_text(result)
    if result is None or (isinstance(text, str) and text.lstrip().startswith('Error:')):
        # What went wrong stays in the server log; the page only learns that it failed.
        logger.warning('%s call to %s on %s failed: %s', caller, tool_name, app, str(text)[:500])
        raise store.PageError('app_failed', f'"{app}" could not run "{tool_name}". Try again later.', 502)
    try:
        return json.loads(text) if isinstance(text, str) else text
    except (TypeError, ValueError):
        return text


# ------------------------------------------------------------------ public + frames (no sign-in)

async def _frame_response(page: ArtifactPage, number: int, *, version_id: str = '') -> HTMLResponse:
    try:
        source = await store.read_source_async(page, number, version_id=version_id)
    except store.PageError as exc:
        raise _bad(exc)
    return HTMLResponse(
        frame.render(source, page.format, page.title),
        headers={
            'Content-Security-Policy': frame.content_security_policy(page.format),
            'Cache-Control': 'private, max-age=60',
            'X-Content-Type-Options': 'nosniff',
            'Referrer-Policy': 'no-referrer',
        },
    )


@artifact_frame_api.get('/artifact-frame/{token}', include_in_schema=False)
async def page_frame(token: str):
    claims = frame.read_token(token)
    if not claims:
        raise HTTPException(status_code=404, detail='This link expired. Reload the page.')
    page = await store.get_page(str(claims.get('p') or ''))
    role = store.role_of(page, str(claims.get('u') or '')) if page is not None else None
    if page is None or role is None:
        raise HTTPException(status_code=404, detail='Artifact not found')
    number = int(claims.get('v') or page.version)
    vid = str(claims.get('vid') or '')
    number, vid = await _resolve_version(page, role, number, vid)
    return await _frame_response(page, number, version_id=vid)


@artifact_frame_api.get('/artifact-frame/public/{public_token}/{version}', include_in_schema=False)
async def public_frame(public_token: str, version: int):
    page = await store.page_by_public_token(public_token)
    if page is None:
        raise HTTPException(status_code=404, detail='Artifact not found')
    shown, canonical = await store.viewer_version_resolved(page, None)
    if canonical is None and store.has_frozen_share_id(page, None):
        raise HTTPException(status_code=404, detail='Artifact not found')
    if version != shown:
        raise HTTPException(status_code=404, detail='Artifact not found')
    canonical_vid = str(canonical.id) if canonical is not None else ''
    return await _frame_response(page, shown, version_id=canonical_vid)


@artifact_frame_api.get('/public/artifacts/{public_token}')
async def public_page(public_token: str):
    page = await store.page_by_public_token(public_token)
    if page is None:
        raise HTTPException(status_code=404, detail='This link was turned off or never existed')
    number, canonical = await store.viewer_version_resolved(page, None)
    if canonical is None and store.has_frozen_share_id(page, None):
        raise HTTPException(status_code=404, detail='This link was turned off or never existed')
    people, agents = await store.names()
    return {
        'title': page.title, 'format': page.format, 'version': number, 'updated': page.updated,
        'owner': people.get(page.owner_id, ''), 'agent': agents.get(page.agent_id, ''),
        'frame_url': f'/api/v1/artifact-frame/public/{public_token}/{number}',
        'downloads': 'download' in (page.powers or []),
    }
