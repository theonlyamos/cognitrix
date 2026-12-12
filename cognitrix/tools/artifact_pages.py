"""Artifact tools: agents publish a web page (HTML or Markdown) the person
opens beside the chat, shares and comments on; read one back; and answer
comments on it. See ``cognitrix/artifact_pages``.

Added per turn to chats and task runs that belong to a signed-in person (not
stored on the agent); see ``Session._run_turn`` and
``tasks.orchestrator._add_automation_tools``.
"""
from __future__ import annotations

from cognitrix.artifact_pages import comments as page_comments
from cognitrix.artifact_pages import documents, store
from cognitrix.tools.tool import tool
from cognitrix.tools.utils import EntityRef, ToolOutcome, current_execution_context

ARTIFACT_TOOL_CATEGORY = 'artifacts'
ARTIFACT_TOOL_NAMES = ('publish_artifact', 'read_artifact', 'check_artifact', 'artifact_comments', 'list_artifacts')
LIST_LIMIT = 30
READ_LIMIT = 60_000


def _owner() -> str | None:
    ctx = current_execution_context()
    if ctx.restricted or not ctx.user_id:
        return None
    return str(ctx.user_id)


def _agent_id(parent) -> str:
    ctx = current_execution_context()
    return str(ctx.agent_id or getattr(parent, 'id', '') or '')


def _failure(exc: store.PageError) -> ToolOutcome:
    return ToolOutcome.failure(exc.code, exc.message)


@tool(category=ARTIFACT_TOOL_CATEGORY, retryable=False, max_attempts=1,
      supported_interfaces=['web', 'ws', 'task'])
async def publish_artifact(title: str, content: str, format: str = 'html', artifact_id: str = '',
                           note: str = '', powers: list[str] | None = None, *, parent=None) -> ToolOutcome:
    """Publish a web page, spreadsheet or whiteboard the person opens beside the chat, can share with a link,
    and comment on. Use it when your answer is easier to look at or use than to read: a report, comparison,
    dashboard, chart, plan, checklist, interactive tool or a document someone else will read. Use "sheet" for
    a budget, tracker or table people will keep editing, and "whiteboard" for a diagram, brainstorm or map.

    The page is ONE self-contained file. format "html": a full page with inline <style> and <script>;
    scripts may also come from cdnjs.cloudflare.com, cdn.jsdelivr.net, unpkg.com, cdn.tailwindcss.com
    or code.jquery.com (pin exact versions), fonts from Google Fonts; images must be inline (data: URIs or SVG).
    The page cannot fetch other websites. Make it readable in light and dark (prefers-color-scheme) and
    at phone width. format "markdown": a document rendered with clean styling.

    format "sheet": a spreadsheet people can edit, as JSON {"tabs": [{"name": "Budget", "rows": [["Item", "Cost"],
    ["Rent", 1200], ["Total", "=SUM(B2:B3)"]]}]} (or "cells": {"A1": "Item", ...}; optional "styles":
    {"B4": {"bold": true, "fmt": "currency"|"percent"|"number"}} and "widths": {"A": 180}; a cell may also be
    {"value": 640, "bold": true, "fmt": "currency"}). Formulas start with "="
    and support + - * / ^ &, comparisons, A1 and A1:B9 references (Tab!A1 for another tab), SUM, AVERAGE, MIN, MAX,
    COUNT, COUNTA, IF, ROUND, ABS, CONCAT, LEN, UPPER, LOWER, AND, OR, NOT.
    format "whiteboard": a board people can edit, as JSON {"items": [{"id": "n1", "type": "note", "text": "Goal",
    "x": 40, "y": 40, "w": 180, "h": 120, "color": "yellow"}, {"type": "arrow", "from": "n1", "to": "n2"}]}.
    Types: note, rect, ellipse, text, arrow, line (from/to ids or "points"), draw ("points"). Colors: yellow, green,
    blue, pink, purple, orange, gray, white. Leave out x/y to have items laid out in a grid.
    People edit sheets and whiteboards too: Read Artifact first to see their changes, then publish the whole JSON.

    To change a page, publish again with its artifact_id: that adds a new version at the same link and
    anyone looking at it sees the update. Publishing again with the same title from the same chat or
    task also updates it. The person sees a card in the chat that opens the page, so after publishing
    reply in a line or two instead of repeating the page in the chat.

    Args:
        title (str): Short name, 2-6 words.
        content (str): The whole page source (HTML, Markdown, or sheet / whiteboard JSON), at most 5 MB.
        format (str): "html" (default), "markdown", "sheet" or "whiteboard".
        artifact_id (str): Id of an artifact to update; empty for a new one.
        note (str): One line on what changed in this version.
        powers (list[str] | None): Optional things the page may do, each viewer is asked first:
            "ask" (window.cognitrix.ask(prompt) -> text from an agent), "data" (window.cognitrix.data.get/set/list/remove(key, value, {shared:true})
            saves small JSON values), "download" (window.cognitrix.download(filename, text, mimeType)),
            "apps" (window.cognitrix.apps.list() and window.cognitrix.apps.call(app, tool, args) read the viewer's connected apps).
            All return Promises. Leave empty for a plain page.
    """
    user_key = _owner()
    if not user_key:
        return ToolOutcome.failure('no_owner', 'Artifacts need a signed-in person to belong to.')
    ctx = current_execution_context()
    try:
        page, created = await store.publish(
            user_key=user_key, title=title, content=content, fmt=format, page_id=str(artifact_id or '').strip(),
            note=note, powers=powers, agent_id=_agent_id(parent), session_id=str(ctx.session_id or ''),
            task_id=str(ctx.task_id or ''), run_id=str(ctx.run_id or ''),
        )
    except store.PageError as exc:
        return _failure(exc)
    what = 'Published' if created else f'Updated to version {page.version}:'
    return ToolOutcome.success(
        f'{what} "{page.title}" (artifact_id {page.id}, version {page.version}). '
        f'The person can open it from the card in the chat or at /artifacts/{page.id}.',
        entities=[EntityRef(type='artifact_page', id=str(page.id), name=page.title)],
    )


@tool(category=ARTIFACT_TOOL_CATEGORY, retryable=False, max_attempts=1,
      supported_interfaces=['web', 'ws', 'task'])
async def read_artifact(artifact_id: str, version: int = 0, *, parent=None) -> ToolOutcome:
    """Read an artifact's source and its open comments, before changing it or answering about it.
    Also opens a document or image from List Artifacts (a project's Library lists them): a document's
    text comes back, an image is shown to you.

    Args:
        artifact_id (str): The artifact id.
        version (int): A version number; 0 for the newest.
    """
    user_key = _owner()
    if not user_key:
        return ToolOutcome.failure('no_owner', 'Reading artifacts needs a signed-in person.')
    wanted = str(artifact_id or '').strip()
    if await store.get_page(wanted) is None:
        other = await _read_library_item(user_key, wanted)
        if other is not None:
            return other
    try:
        page, role = await store.page_for(wanted, user_key)
        # Someone the page is shared with reads the version the owner shares, no other.
        shown = store.viewer_version(page, role)
        asked = int(version or 0) or shown
        if asked != shown and not store.can_edit(role):
            return ToolOutcome.failure('no_version', f'Only version {shown} of this artifact is shared with this person.')
        source = store.read_source(page, asked)
    except store.PageError as exc:
        return _failure(exc)
    cut = len(source) > READ_LIMIT
    rows = await page_comments.thread_rows(str(page.id))
    open_threads = [t for t in page_comments.threads(rows) if not t['resolved']]
    lines = [f'"{page.title}" (artifact_id {page.id}, {page.format}, version {asked} '
             f'of {page.version if store.can_edit(role) else shown}, your access: {role}).']
    if open_threads:
        lines.append('Open comments:')
        for thread in open_threads[:20]:
            where = f' on "{thread["anchor"].get("text")}"' if thread['anchor'].get('text') else ''
            lines.append(f'- thread {thread["id"]}{where}: {thread["author_name"]}: {thread["body"][:300]}')
            for reply in thread['replies'][-3:]:
                lines.append(f'    {reply["author_name"]}: {reply["body"][:300]}')
    if page.format in documents.DATA_FORMATS:
        lines.append('Contents (people may have edited it; publish the whole JSON again to change it):')
        lines.append(documents.summary(page.format, source)[:READ_LIMIT])
    lines.append('Source:' + (' (cut short)' if cut else ''))
    lines.append(source[:READ_LIMIT])
    return ToolOutcome.success('\n'.join(lines))


async def _read_library_item(user_key: str, item_id: str) -> ToolOutcome | None:
    """Read a document an agent wrote or look at an image one generated (both listed in the
    Library), or None when ``item_id`` is neither of the person's."""
    if not item_id:
        return None
    from pathlib import Path

    from cognitrix.artifact_pages.models import ArtifactFile

    try:
        row = await ArtifactFile.get(item_id)
    except Exception:
        row = None
    if row is not None and str(row.owner_id) == str(user_key):
        path = Path(row.path)
        if not path.is_file() or path.is_symlink():
            return ToolOutcome.failure('moved', f'The document "{row.name}" was moved or deleted (it was at {row.path}).')
        if path.stat().st_size > store.MAX_FILE_BYTES:
            return ToolOutcome.failure('too_big', f'"{row.name}" is too big to read here; it is at {row.path}.')
        data = path.read_bytes()
        if b'\0' in data[:4096]:
            return ToolOutcome.failure('binary', f'"{row.name}" ({row.mime_type}) is not text; it is at {row.path}.')
        text = data.decode('utf-8', errors='replace')
        cut = len(text) > READ_LIMIT
        return ToolOutcome.success(f'Document "{row.name}" (artifact_id {row.id}, {row.mime_type}, at {row.path}).\n'
                                   + ('Contents (cut short):\n' if cut else 'Contents:\n') + text[:READ_LIMIT])
    try:
        from cognitrix.artifacts import Artifact, absolute_path

        image = await Artifact.get(item_id)
    except Exception:
        image = None
    if image is None or str(image.user_id or '') != str(user_key) or not str(image.mime_type or '').startswith('image/'):
        return None
    import base64

    from cognitrix.tools.misc import queue_image

    about = f'Image "{(image.prompt or image.filename or "generated image")[:120]}" (artifact_id {image.id}'
    about += f', {image.width}x{image.height})' if image.width and image.height else ')'
    try:
        path = absolute_path(image)
        raw = path.read_bytes() if path.is_file() and path.stat().st_size <= 8 * 1024 * 1024 else b''
    except Exception:
        raw = b''
    if raw and queue_image(f'data:{image.mime_type};base64,{base64.b64encode(raw).decode()}'):
        return ToolOutcome.success(f'{about}. The image is attached: look at it.')
    return ToolOutcome.success(f'{about}. This chat cannot show you the image.')


@tool(category=ARTIFACT_TOOL_CATEGORY, retryable=False, max_attempts=1,
      supported_interfaces=['web', 'ws', 'task'])
async def check_artifact(artifact_id: str, views: list[str] | None = None, full_page: bool = True,
                         scroll_y: int = 0, *, parent=None) -> ToolOutcome:
    """Look at an artifact the way people will see it: it is opened in a headless browser at each
    view you ask for and you get a screenshot of each, plus any script errors, console errors and
    failed requests. Use it after publishing anything visual (a design draft, dashboard, report with
    charts, interactive tool), fix what it shows, publish again, and only then tell the person it's ready.
    Check that text is readable in dark mode, nothing overflows or is cut off on a phone, and the
    layout matches what you meant. Never asks for approval.

    Args:
        artifact_id (str): The artifact id.
        views (list[str] | None): Any of "desktop-light", "desktop-dark", "phone-light", "phone-dark"
            (desktop is 1280 wide, phone 390). Empty for all four.
        full_page (bool): Capture the whole page from scroll_y down (up to 2400 px tall) instead of one screen.
        scroll_y (int): Where the screenshot starts, in px from the top, to see further down a long page.
    """
    user_key = _owner()
    if not user_key:
        return ToolOutcome.failure('no_owner', 'Checking artifacts needs a signed-in person.')
    from cognitrix.artifact_pages import check

    try:
        page, role = await store.page_for(str(artifact_id or '').strip(), user_key)
        shown = store.viewer_version(page, role)
        source = store.read_source(page, shown)
        wanted = check.clean_views(views)
        results = await check.look(page, source, user_key, views=wanted, full_page=bool(full_page),
                                   scroll_y=int(scroll_y or 0))
    except store.PageError as exc:
        return _failure(exc)
    from cognitrix.tools.misc import queue_image

    lines = [f'Checked "{page.title}" (artifact_id {page.id}, version {shown}).']
    shown_any = False
    for out in results:
        view = out.get('view') or '?'
        if not out.get('ok'):
            lines.append(f'{view}: did not load: {out.get("error") or "no answer"}')
            continue
        size = f'{out.get("width")}x{out.get("height")}'
        top, tall = int(out.get('shot_top') or 0), int(out.get('shot_height') or 0)
        height = int(out.get('page_height') or 0)
        line = f'{view} ({size}): page is {height} px tall; screenshot shows {top}-{top + tall}.'
        if height > top + tall:
            line += f' More below: check again with scroll_y={top + tall}.'
        if int(out.get('page_width') or 0) > int(out.get('width') or 0):
            line += f' The page is {out["page_width"]} px wide, wider than the screen: something overflows sideways.'
        if not out.get('text_length'):
            line += ' The page shows no text: it may be blank.'
        lines.append(line)
        for label, key in (('script errors', 'errors'), ('console errors', 'console'), ('failed requests', 'failed')):
            items = out.get(key) or []
            if items:
                lines.append(f'  {label}:\n' + '\n'.join(f'  - {item}' for item in items))
        shot = out.get('screenshot') or ''
        if shot and queue_image('data:image/png;base64,' + shot):
            shown_any = True
    if not any(out.get(k) for out in results for k in ('errors', 'console', 'failed')):
        lines.append('No script errors, console errors or failed requests.')
    lines.append('Screenshots attached in the order above: look at each before you call it done.'
                 if shown_any else '(This chat cannot show you the screenshots.)')
    return ToolOutcome.success('\n'.join(lines), entities=[EntityRef(type='artifact_page', id=str(page.id),
                                                                     name=page.title)])


@tool(category=ARTIFACT_TOOL_CATEGORY, retryable=False, max_attempts=1,
      supported_interfaces=['web', 'ws', 'task'])
async def artifact_comments(artifact_id: str, action: str = 'list', thread_id: str = '', text: str = '',
                            *, parent=None) -> ToolOutcome:
    """See and answer comments people left on an artifact.

    action:
    - "list": every comment thread (open first).
    - "reply": answer in a thread (thread_id, text). Say what you changed, or answer the question.
    - "resolve": mark a thread done (thread_id). Only when the person asks you to close it; after a change, reply and leave it open so they can check.

    Args:
        artifact_id (str): The artifact id.
        action (str): "list", "reply" or "resolve".
        thread_id (str): The thread, for reply and resolve.
        text (str): Your reply, for reply.
    """
    user_key = _owner()
    if not user_key:
        return ToolOutcome.failure('no_owner', 'Comments need a signed-in person.')
    act = str(action or 'list').strip().lower()
    try:
        page, role = await store.page_for(str(artifact_id or '').strip(), user_key)
        if act == 'list':
            rows = await page_comments.thread_rows(str(page.id))
            items = sorted(page_comments.threads(rows), key=lambda t: t['resolved'])
            if not items:
                return ToolOutcome.success('No comments yet.')
            lines = []
            for t in items:
                state = 'resolved' if t['resolved'] else 'open'
                lines.append(f'- thread {t["id"]} ({state}) {t["author_name"]}: {t["body"][:400]}')
                for r in t['replies']:
                    lines.append(f'    {r["author_name"]}: {r["body"][:400]}')
            return ToolOutcome.success('\n'.join(lines))
        if not store.can_edit(role):
            return ToolOutcome.failure('not_allowed', 'You can only read comments on this artifact.')
        if act == 'reply':
            agent_name = str(getattr(parent, 'name', '') or 'Agent')
            await page_comments.add(page, author_id=f'{page_comments.AGENT_PREFIX}{_agent_id(parent)}',
                                    author_name=agent_name, body=text, thread_id=str(thread_id or ''))
            from cognitrix.artifact_pages.models import ArtifactComment

            reply = (await ArtifactComment.find({'thread_id': str(thread_id)}) or [])
            newest = max(reply, key=lambda r: r.created) if reply else None
            if newest is not None:
                people, _ = await store.names()
                await page_comments.notify(page, newest, people=people)
            return ToolOutcome.success('Replied in the thread.')
        if act == 'resolve':
            await page_comments.set_resolved(page, str(thread_id or ''), True)
            return ToolOutcome.success('Thread resolved.')
    except store.PageError as exc:
        return _failure(exc)
    return ToolOutcome.failure('bad_action', 'action is "list", "reply" or "resolve"')


@tool(category=ARTIFACT_TOOL_CATEGORY, retryable=False, max_attempts=1,
      supported_interfaces=['web', 'ws', 'task'])
async def list_artifacts(query: str = '', where: str = 'all', *, parent=None) -> ToolOutcome:
    """Find artifacts the person can open: pages, sheets and whiteboards made in any chat or task, newest
    first. Use it to find an earlier report, plan or tracker to read or update instead of making a new one.
    In a project, where="project" lists the project's Library: everything made in any of the project's
    chats and tasks, including generated images and documents agents wrote. Open any of them with Read Artifact.

    Args:
        query (str): Words to look for in the title; empty lists the newest.
        where (str): "all" (default), "project" (made anywhere in this chat's project), "chat" (made in
            this chat) or "task" (made by this task).
    """
    user_key = _owner()
    if not user_key:
        return ToolOutcome.failure('no_owner', 'Artifacts need a signed-in person.')
    ctx = current_execution_context()
    scope = str(where or 'all').strip().lower()
    words = [w for w in str(query or '').lower().split() if w]
    if scope == 'project':
        return await _list_project(user_key, words)
    rows = []
    for page, role in await store.visible_pages(user_key):
        if scope == 'chat' and (not ctx.session_id or page.session_id != str(ctx.session_id)):
            continue
        if scope == 'task' and (not ctx.task_id or page.task_id != str(ctx.task_id)):
            continue
        title = page.title.lower()
        if words and not all(w in title for w in words):
            continue
        rows.append((page, role))
    if not rows:
        return ToolOutcome.success('No artifacts found.' if words or scope != 'all' else 'No artifacts yet.')
    rows.sort(key=lambda r: r[0].updated or r[0].created or '', reverse=True)
    people, agents = await store.names()
    lines = []
    for page, role in rows[:LIST_LIMIT]:
        made = []
        if page.agent_id and agents.get(page.agent_id):
            made.append(f'by {agents[page.agent_id]}')
        if page.task_id:
            made.append('kept fresh by a task')
        if role != store.ROLE_OWNER:
            made.append(f'shared by {people.get(page.owner_id, "someone")}, your access: {role}')
        extra = f'; {", ".join(made)}' if made else ''
        lines.append(f'- "{page.title}" (artifact_id {page.id}, {page.format}, version {page.version}, '
                     f'updated {str(page.updated)[:10]}{extra})')
    if len(rows) > LIST_LIMIT:
        lines.append(f'...and {len(rows) - LIST_LIMIT} more; narrow it down with query.')
    return ToolOutcome.success('\n'.join(lines))


async def _list_project(user_key: str, words: list[str]) -> ToolOutcome:
    """The project's Library, as List Artifacts lines."""
    from cognitrix.projects import context as project_context
    from cognitrix.projects import library

    project = project_context.get()
    if project is None or str(project.user_id) != str(user_key):
        return ToolOutcome.failure('no_project', 'This chat is not in a project. Use where="all" instead.')
    items = await library.items(user_key, await library.scope(user_key, project.id))
    if words:
        items = [i for i in items if all(w in i['title'].lower() for w in words)]
    if not items:
        return ToolOutcome.success('No artifacts found in this project.' if words
                                   else f'Nothing in the {project.name} project library yet.')
    _, agents = await store.names()
    lines = [f'Library of the {project.name} project (open any with Read Artifact):']
    for item in items[:LIST_LIMIT]:
        by = f', by {agents[item["agent_id"]]}' if agents.get(item['agent_id']) else ''
        version = f', version {item["version"]}' if item.get('version') else ''
        lines.append(f'- "{item["title"]}" (artifact_id {item["id"]}, {item["kind"]}{version}, '
                     f'updated {str(item["updated"])[:10]}{by})')
    if len(items) > LIST_LIMIT:
        lines.append(f'...and {len(items) - LIST_LIMIT} more; narrow it down with query.')
    return ToolOutcome.success('\n'.join(lines))
