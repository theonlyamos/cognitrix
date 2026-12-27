"""A project's Library: everything made in the project's chats and tasks.

Nothing is stored on the artifacts themselves. What belongs to a project is
worked out from where each thing was made, so a chat moved into (or out of)
a project brings its pages, sheets, whiteboards, images, documents, files
and apps with it:

- a page, sheet or whiteboard: any version published from one of the
  project's chats (helper and swarm worker chats included) or tasks, among
  the pages the caller may open (their own and ones shared with them);
- a document an agent wrote: written in one of those chats or tasks;
- a file an agent delivered (Share File, or shown as a result): delivered
  in one of those chats or tasks, wherever it was made (sandbox, paired PC);
- an image: generated in one of those chats, or part of the saved result of
  one of the project's task runs;
- an app: built or redeployed from one of those chats or tasks.

Every lookup is a query on the project's chat and task ids (in batches), never
a scan of the whole installation. Used by the project's Library page
(``GET /artifact-pages?project_id=``) and by the artifact tools, so every chat
in the project can list and open them; see :func:`turn_may_see_library` for
which turns may.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger('cognitrix.projects')

BATCH = 200
"""Ids per ``$in`` query."""


@dataclass(frozen=True)
class Scope:
    """The chats and tasks of one project."""
    project_id: str
    sessions: frozenset[str] = field(default_factory=frozenset)
    tasks: frozenset[str] = field(default_factory=frozenset)

    def has(self, session_id: Any = '', task_id: Any = '') -> bool:
        return bool((session_id and str(session_id) in self.sessions) or (task_id and str(task_id) in self.tasks))

    @property
    def empty(self) -> bool:
        return not self.sessions and not self.tasks


async def scope(owner: str, project_id: str) -> Scope:
    """The chats and tasks of ``owner``'s project ``project_id``.

    Raises when the chats or tasks can't be read, so a caller never shows a
    partial library as if it were complete."""
    owner, project_id = str(owner or ''), str(project_id or '')
    if not owner or not project_id:
        return Scope(project_id)
    from cognitrix.sessions.index import ChatIndex
    from cognitrix.tasks.base import Task

    sessions = {str(r.session_id) for r in await ChatIndex.find({'user_id': owner, 'project_id': project_id}) or []
                if r.session_id}
    tasks = {str(t.id) for t in await Task.find({'project_id': project_id}) or []
             if str(getattr(t, 'owner_id', '') or '') == owner and not getattr(t, 'deleted_at', None)}
    return Scope(project_id, frozenset(sessions), frozenset(tasks))


def _batches(ids: Iterable[str]) -> list[list[str]]:
    items = sorted({str(i) for i in ids if i})
    return [items[i:i + BATCH] for i in range(0, len(items), BATCH)]


async def _made_in(model: Any, where: Scope, base: dict[str, Any] | None = None,
                   fields: tuple[str, str] = ('session_id', 'task_id')) -> list[Any]:
    """Rows of ``model`` made in the project's chats or tasks (one query per batch of ids)."""
    found: dict[str, Any] = {}
    for column, ids in ((fields[0], where.sessions), (fields[1], where.tasks)):
        for batch in _batches(ids):
            for row in await model.find({**(base or {}), column: {'$in': batch}}) or []:
                found[str(row.id)] = row
    return list(found.values())


# ---------------------------------------------------------------- pages

async def page_ids(where: Scope) -> set[str]:
    """Pages with any version published from the project (or made there)."""
    if where.empty:
        return set()
    from cognitrix.artifact_pages.models import ArtifactPage, ArtifactVersion

    ids = {str(v.page_id) for v in await _made_in(ArtifactVersion, where)}
    ids |= {str(p.id) for p in await _made_in(ArtifactPage, where)}
    return ids


async def project_pages(user_key: str, where: Scope) -> list[tuple[Any, str]]:
    """The pages made in the project that ``user_key`` may open, with their role, newest first."""
    from cognitrix.artifact_pages import store
    from cognitrix.artifact_pages.models import ArtifactPage

    out: list[tuple[Any, str]] = []
    for batch in _batches(await page_ids(where)):
        for page in await ArtifactPage.find({'id': {'$in': batch}}) or []:
            role = store.role_of(page, user_key)
            if role:
                out.append((page, role))
    out.sort(key=lambda item: item[0].updated or item[0].created or '', reverse=True)
    return out


# ---------------------------------------------------------------- files

async def project_files(owner: str, where: Scope) -> list[Any]:
    """Documents agents wrote in the project, newest first."""
    from cognitrix.artifact_pages.models import ArtifactFile

    rows = await _made_in(ArtifactFile, where, {'owner_id': str(owner)})
    rows.sort(key=lambda r: r.updated or r.created or '', reverse=True)
    return rows


async def delivered_files(owner: str, where: Scope) -> list[Any]:
    """Files agents delivered in the project (Share File, or shown as a result), newest first."""
    from cognitrix.produced_files.models import ProducedFile

    rows = [r for r in await _made_in(ProducedFile, where, {'owner_id': str(owner)}) if r.shown]
    rows.sort(key=lambda r: (r.created or '', str(r.id)), reverse=True)
    return rows


def without_delivered(files: list[Any], delivered: list[Any]) -> list[Any]:
    """Written documents that weren't also delivered (a delivered copy is shown instead)."""
    paths = {str(r.path) for r in delivered if r.path and getattr(r, 'source', 'server') == 'server'}
    return [f for f in files if str(f.path) not in paths]


# ---------------------------------------------------------------- images

def _generated_image(row: Any) -> bool:
    return (row.origin or 'generated') == 'generated' and str(row.mime_type or '').startswith('image/')


async def chat_images(owner: str, where: Scope) -> list[Any]:
    """Images agents generated in the project's chats, newest first."""
    from cognitrix.artifacts import Artifact

    found: list[Any] = []
    for batch in _batches(where.sessions):
        for row in await Artifact.find({'user_id': str(owner), 'session_id': {'$in': batch}}) or []:
            if row.run_id is None and _generated_image(row):
                found.append(row)
    found.sort(key=lambda r: r.created_at or '', reverse=True)
    return found


async def task_images(owner: str, where: Scope) -> list[tuple[Any, Any]]:
    """Images in the saved results of the project's task runs, with their run, newest first.

    Only runs of the owner's own project tasks, and only images a run's
    result (or one of its steps) refers to, as the task run pages serve them."""
    if not where.tasks:
        return []
    from cognitrix.api.routes.tasks import _run_references_artifact
    from cognitrix.artifacts import Artifact
    from cognitrix.tasks.run import TaskRun

    runs: dict[str, Any] = {}
    for batch in _batches(where.tasks):
        for run in await TaskRun.find({'task_id': {'$in': batch}}) or []:
            if str(run.task_id) in where.tasks and str(getattr(run, 'requested_by', '') or owner) == str(owner):
                runs[str(run.id)] = run
    out: list[tuple[Any, Any]] = []
    for batch in _batches(runs):
        for row in await Artifact.find({'user_id': str(owner), 'run_id': {'$in': batch}}) or []:
            run = runs.get(str(row.run_id))
            if run is not None and _generated_image(row) and await _run_references_artifact(run, str(row.id)):
                out.append((row, run))
    out.sort(key=lambda item: item[0].created_at or '', reverse=True)
    return out


async def project_image(owner: str, image_id: str, where: Scope) -> tuple[Any, Any] | None:
    """One image of the project's library with its task run (None for a chat image), or None."""
    from cognitrix.artifacts import Artifact

    try:
        row = await Artifact.get(str(image_id))
    except Exception:
        row = None
    if row is None or str(row.user_id or '') != str(owner) or not _generated_image(row):
        return None
    if row.run_id is None:
        return (row, None) if where.has(row.session_id) else None
    for image, run in await task_images(owner, where):
        if str(image.id) == str(row.id):
            return image, run
    return None


# ---------------------------------------------------------------- apps

async def app_ids(where: Scope) -> set[str]:
    """Apps built or redeployed from the project's chats or tasks."""
    if where.empty:
        return set()
    from cognitrix.hosted_apps.models import HostedApp, HostedAppVersion

    ids = {str(v.app_id) for v in await _made_in(HostedAppVersion, where)}
    ids |= {str(a.id) for a in await _made_in(HostedApp, where)}
    return ids


async def project_apps(user_key: str, where: Scope) -> list[tuple[Any, str]]:
    """The project's apps ``user_key`` may open, with their role, newest first."""
    from cognitrix.hosted_apps import store as app_store
    from cognitrix.hosted_apps.models import HostedApp

    out: list[tuple[Any, str]] = []
    for batch in _batches(await app_ids(where)):
        for app in await HostedApp.find({'id': {'$in': batch}}) or []:
            role = app_store.role_of(app, user_key)
            if role:
                out.append((app, role))
    out.sort(key=lambda item: item[0].updated or item[0].created or '', reverse=True)
    return out


# ---------------------------------------------------------------- for agents

def turn_may_see_library(tool_context: Any = None) -> bool:
    """Whether the running turn may list and open its project's library.

    Not for a guest of a shared chat, a visitor on a public link, a turn
    started from outside (API key, chat app, email...) or a swarm worker
    whose tools leave out Read Artifact: those turns run under the owner's
    id but must not see what the owner's other chats made."""
    from cognitrix.safety.permissions import guest_run, public_tools

    if guest_run.get() or public_tools.get() is not None:
        return False
    from cognitrix.tools.utils import current_execution_context

    ctx = tool_context if tool_context is not None else current_execution_context()
    if getattr(ctx, 'restricted', False):
        return False
    from cognitrix.safety.caller_limits import of_turn

    if of_turn(ctx):
        return False
    from cognitrix.swarms.tool_sets import worker_scope

    scope_now = worker_scope.get()
    return scope_now is None or scope_now.allows('read artifact')


def label(text: Any, limit: int = 100) -> str:
    """A title as one short line of plain text: control characters and line breaks
    removed, so a title can't pose as instructions in a prompt."""
    clean = ''.join(ch if ch.isprintable() else ' ' for ch in str(text or ''))
    clean = ' '.join(clean.replace('"', "'").split())
    return clean[:limit] + ('…' if len(clean) > limit else '')


def _stamp(value: Any) -> str:
    """ISO times ('2026-12-12T07:00:00+00:00') in the 'YYYY-MM-DD HH:MM:SS' form pages use, so they sort together."""
    return str(value or '')[:19].replace('T', ' ')


async def items(user_key: str, where: Scope) -> list[dict[str, Any]]:
    """Everything in the project's library, as plain rows, newest first."""
    from cognitrix.artifact_pages import store as page_store

    out: list[dict[str, Any]] = []
    for page, role in await project_pages(user_key, where):
        shown_ver = page.version
        if not page_store.can_edit(role) and int(page.share_version or 0) > 0:
            shown_ver, _ = await page_store.viewer_version_resolved(page, role)
        out.append({'id': str(page.id), 'kind': page.format if page.format != 'html' else 'page',
                    'title': page.title, 'version': shown_ver, 'agent_id': page.agent_id, 'role': role,
                    'updated': page.updated or page.created or ''})
    delivered = await delivered_files(user_key, where)
    for row in without_delivered(await project_files(user_key, where), delivered):
        out.append({'id': str(row.id), 'kind': 'document', 'title': row.name or row.path, 'agent_id': row.agent_id,
                    'updated': row.updated or row.created or ''})
    for row in delivered:
        out.append({'id': str(row.id), 'kind': f'file ({row.kind})' if row.kind and row.kind != 'other' else 'file',
                    'title': row.name, 'agent_id': row.agent_id, 'updated': row.created or ''})
    images = [(row, None) for row in await chat_images(user_key, where)] + await task_images(user_key, where)
    for row, _run in images:
        out.append({'id': str(row.id), 'kind': 'image', 'title': row.prompt or row.filename or 'Generated image',
                    'agent_id': str(row.agent_id or ''), 'updated': _stamp(row.created_at)})
    for app, role in await project_apps(user_key, where):
        out.append({'id': str(app.id), 'kind': 'app', 'title': app.title or app.slug, 'slug': app.slug,
                    'agent_id': app.agent_id, 'role': role, 'updated': app.updated or app.created or ''})
    out.sort(key=lambda i: str(i['updated'] or ''), reverse=True)
    return out
