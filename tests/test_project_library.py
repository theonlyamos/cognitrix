"""A project's Library (projects/library.py): everything made in the project's
chats and tasks, on the project page and open to every chat in the project."""
from cognitrix.projects import context as project_context
from tests.test_artifact_pages import _as, _ctx, _tool, _user, db  # noqa: F401


async def _setup(owner: str):
    from cognitrix.artifact_pages import store
    from cognitrix.artifact_pages.models import ArtifactFile
    from cognitrix.projects.models import Project
    from cognitrix.sessions.index import ChatIndex

    project = Project(user_id=owner, name='Launch', created='2026-12-12 07:00:00', updated='2026-12-12 07:00:00')
    await project.save()
    for sid, pid in (('p1', str(project.id)), ('p2', str(project.id)), ('out', '')):
        await ChatIndex(session_id=sid, user_id=owner, project_id=pid).save()
    plan, _ = await store.publish(user_key=owner, title='Launch plan', content='<p>plan</p>', session_id='p1', agent_id='a1')
    sheet, _ = await store.publish(user_key=owner, title='Budget', content='{"tabs": [{"name": "B", "rows": [["x", 1]]}]}',
                                   fmt='sheet', session_id='p2')
    other, _ = await store.publish(user_key=owner, title='Holiday ideas', content='<p>x</p>', session_id='out')
    # A page made elsewhere but updated from a project chat belongs to the project too.
    moved, _ = await store.publish(user_key=owner, title='Market notes', content='<p>1</p>', session_id='out')
    await store.publish(user_key=owner, title='Market notes', content='<p>2</p>', page_id=str(moved.id), session_id='p2')
    return project, plan, sheet, other, moved, ArtifactFile


async def test_library_scope_and_api(db):  # noqa: F811
    from fastapi import HTTPException

    from cognitrix.api.routes.artifact_pages import list_artifacts

    amos = await _user('Amos', 'amos@example.com')
    key = str(amos.id)
    project, plan, sheet, other, moved, ArtifactFile = await _setup(key)
    doc_path = db / 'brief.md'
    doc_path.write_text('# Brief\nShip on Friday.')
    doc = ArtifactFile(owner_id=key, session_id='p1', path=str(doc_path), name='brief.md', mime_type='text/markdown',
                       created='2026-12-12 07:10:00', updated='2026-12-12 07:10:00')
    await doc.save()
    await ArtifactFile(owner_id=key, session_id='out', path=str(doc_path), name='other.md').save()

    out = await list_artifacts(ctx=_ctx(amos), project_id=str(project.id))
    titles = {p['title'] for p in out['pages']}
    assert titles == {'Launch plan', 'Budget', 'Market notes'}
    assert [f['title'] for f in out['files']] == ['brief.md']
    assert set(out['project']['sessions']) == {'p1', 'p2'}

    # Someone else's project is not found.
    eve = await _user('Eve', 'eve@example.com')
    try:
        await list_artifacts(ctx=_ctx(eve), project_id=str(project.id))
        raise AssertionError('expected a 404')
    except HTTPException as exc:
        assert exc.status_code == 404


async def test_every_project_chat_lists_and_opens_the_library(db):  # noqa: F811
    from cognitrix.artifact_pages.guidance import context_block
    from cognitrix.artifact_pages.models import ArtifactFile

    amos = await _user('Amos', 'amos@example.com')
    key = str(amos.id)
    project, plan, sheet, other, moved, _ = await _setup(key)
    doc_path = db / 'brief.md'
    doc_path.write_text('# Brief\nShip on Friday.')
    doc = ArtifactFile(owner_id=key, session_id='p2', path=str(doc_path), name='brief.md', mime_type='text/markdown')
    await doc.save()

    token = project_context.set_project(project_context.TurnProject.of(project))
    try:
        # A third chat in the project sees what the other two made.
        _as(amos, session_id='p3', agent_id='a2')
        listed = await _tool('list_artifacts', where='project')
        assert listed.status == 'success'
        for title in ('Launch plan', 'Budget', 'Market notes', 'brief.md'):
            assert title in listed.text
        assert 'Holiday ideas' not in listed.text
        found = await _tool('list_artifacts', where='project', query='budget')
        assert 'Budget' in found.text and 'Launch plan' not in found.text

        read = await _tool('read_artifact', artifact_id=str(doc.id))
        assert read.status == 'success' and 'Ship on Friday.' in read.text
        page = await _tool('read_artifact', artifact_id=str(plan.id))
        assert '<p>plan</p>' in page.text

        # The system message lists the project's library, minus this chat's own pages.
        block = await context_block(key, session_id='p1')
        assert 'project library' in block
        assert f'artifact_id {sheet.id}' in block and f'artifact_id {doc.id}' in block
        library = block.split('project library', 1)[1]
        assert f'artifact_id {plan.id}' not in library
        assert 'Holiday ideas' not in block
    finally:
        project_context.reset(token)

    # Outside a project there is no project library.
    _as(amos, session_id='out', agent_id='a2')
    outside = await _tool('list_artifacts', where='project')
    assert outside.status != 'success'
    assert 'project library' not in await context_block(key, session_id='out')
