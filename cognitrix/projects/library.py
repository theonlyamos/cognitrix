"""A project's Library: every artifact made in the project's chats and tasks.

Nothing is stored on the artifacts themselves. What belongs to a project is
worked out from where each thing was made, so a chat moved into (or out of)
a project brings its pages, sheets, whiteboards, images, documents and apps
with it:

- a page, sheet or whiteboard: any version published from one of the
  project's chats (helper and swarm worker chats included) or tasks;
- an image or document: made in one of those chats (documents also by a task);
- an app: built from one of those chats or tasks.

Used by the project's Library page (``GET /artifact-pages?project_id=``) and
by the artifact tools, so every chat in the project can list and open them.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger('cognitrix.projects')


@dataclass(frozen=True)
class Scope:
    """The chats and tasks of one project."""
    project_id: str
    sessions: frozenset[str] = field(default_factory=frozenset)
    tasks: frozenset[str] = field(default_factory=frozenset)

    def has(self, session_id: Any = '', task_id: Any = '') -> bool:
        return bool((session_id and str(session_id) in self.sessions) or (task_id and str(task_id) in self.tasks))


async def scope(owner: str, project_id: str) -> Scope:
    """The chats and tasks of ``owner``'s project ``project_id`` (empty when there are none)."""
    owner, project_id = str(owner or ''), str(project_id or '')
    if not owner or not project_id:
        return Scope(project_id)
    sessions: set[str] = set()
    tasks: set[str] = set()
    try:
        from cognitrix.sessions.index import ChatIndex

        for row in await ChatIndex.find({'user_id': owner, 'project_id': project_id}) or []:
            if row.session_id:
                sessions.add(str(row.session_id))
    except Exception:
        logger.debug('Could not list the project chats', exc_info=True)
    try:
        from cognitrix.tasks.base import Task

        for task in await Task.find({'project_id': project_id}) or []:
            if str(getattr(task, 'owner_id', '') or '') == owner and not getattr(task, 'deleted_at', None):
                tasks.add(str(task.id))
    except Exception:
        logger.debug('Could not list the project tasks', exc_info=True)
    return Scope(project_id, frozenset(sessions), frozenset(tasks))


async def page_ids(pages: list[Any], where: Scope) -> set[str]:
    """Which of ``pages`` were made or updated in the project."""
    if not where.sessions and not where.tasks:
        return set()
    found = {str(p.id) for p in pages if where.has(p.session_id, p.task_id)}
    wanted = {str(p.id) for p in pages} - found
    if wanted:
        from cognitrix.artifact_pages.models import ArtifactVersion

        try:
            for version in await ArtifactVersion.all() or []:
                if version.page_id in wanted and where.has(version.session_id, version.task_id):
                    found.add(version.page_id)
        except Exception:
            logger.debug('Could not read artifact versions', exc_info=True)
    return found


async def project_pages(owner: str, where: Scope) -> list[Any]:
    """The owner's pages made in the project, newest first."""
    from cognitrix.artifact_pages import store

    mine = [page for page, role in await store.visible_pages(owner) if role == store.ROLE_OWNER]
    keep = await page_ids(mine, where)
    return [p for p in mine if str(p.id) in keep]


async def project_files(owner: str, where: Scope) -> list[Any]:
    """Documents agents wrote in the project, newest first."""
    from cognitrix.artifact_pages.models import ArtifactFile

    rows = [r for r in await ArtifactFile.find({'owner_id': str(owner)}) or [] if where.has(r.session_id, r.task_id)]
    rows.sort(key=lambda r: r.updated or r.created or '', reverse=True)
    return rows


async def project_images(owner: str, where: Scope) -> list[Any]:
    """Images agents generated in the project's chats, newest first."""
    try:
        from cognitrix.artifacts import Artifact

        rows = [r for r in await Artifact.find({'user_id': str(owner)}) or []
                if r.run_id is None and (r.origin or 'generated') == 'generated'
                and str(r.mime_type or '').startswith('image/') and where.has(r.session_id)]
    except Exception:
        return []
    rows.sort(key=lambda r: r.created_at or '', reverse=True)
    return rows


async def items(owner: str, where: Scope) -> list[dict[str, Any]]:
    """Pages, documents and images made in the project, as plain rows, newest first."""
    out: list[dict[str, Any]] = []
    for page in await project_pages(owner, where):
        out.append({'id': str(page.id), 'kind': page.format if page.format != 'html' else 'page',
                    'title': page.title, 'version': page.version, 'agent_id': page.agent_id,
                    'session_id': page.session_id, 'updated': page.updated or page.created or ''})
    for row in await project_files(owner, where):
        out.append({'id': str(row.id), 'kind': 'document', 'title': row.name or row.path, 'version': 0,
                    'agent_id': row.agent_id, 'session_id': row.session_id,
                    'updated': row.updated or row.created or ''})
    for row in await project_images(owner, where):
        out.append({'id': str(row.id), 'kind': 'image',
                    'title': (row.prompt or row.filename or 'Generated image')[:120], 'version': 0,
                    'agent_id': str(row.agent_id or ''), 'session_id': row.session_id,
                    'updated': _stamp(row.created_at)})
    out.sort(key=lambda i: str(i['updated'] or ''), reverse=True)
    return out


def _stamp(value: Any) -> str:
    """ISO times ('2026-12-12T07:00:00+00:00') in the 'YYYY-MM-DD HH:MM:SS' form pages use, so they sort together."""
    text = str(value or '')
    return text[:19].replace('T', ' ')
