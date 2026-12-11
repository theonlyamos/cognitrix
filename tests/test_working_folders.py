"""Working folders: chats and agents can use several folders, read only or read & write."""
import os
from pathlib import Path

import pytest

from cognitrix.common import folders as F
from cognitrix.common.process_security import HostProcessMode
from cognitrix.common.safe_exec import PathEscapesRoot
from cognitrix.tools.utils import (
    ToolExecutionContext,
    current_execution_context,
    reset_execution_context,
    set_execution_context,
)


@pytest.fixture
def two_folders(tmp_path, monkeypatch):
    from cognitrix.config import settings

    project = tmp_path / 'project'
    notes = tmp_path / 'notes'
    outside = tmp_path / 'outside'
    for d in (project, notes, outside):
        d.mkdir()
    (project / 'README.md').write_text('hello project\n')
    (notes / 'install.md').write_text('step one\n')
    (outside / 'secret.txt').write_text('nope\n')
    monkeypatch.setattr(settings, 'tools_root', (tmp_path / 'legacy').resolve())
    monkeypatch.setattr(settings, 'workdir', (tmp_path / 'data').resolve())
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    monkeypatch.delenv('COGNITRIX_ALLOWED_FOLDERS', raising=False)
    folders = (
        F.Folder(str(project.resolve()), F.WRITE, 'project', True),
        F.Folder(str(notes.resolve()), F.READ, 'notes', False),
    )
    token = set_execution_context(ToolExecutionContext(
        host_process_mode=HostProcessMode.TRUSTED_LOCAL, folders=folders,
    ))
    yield project, notes, outside
    reset_execution_context(token)


def test_relative_paths_start_in_the_primary_folder(two_folders):
    project, notes, _ = two_folders
    assert F.resolve_path('README.md') == (project / 'README.md').resolve()
    assert F.resolve_path(str(notes / 'install.md')) == (notes / 'install.md').resolve()
    assert F.primary_folder() == project.resolve()


def test_paths_outside_every_folder_are_refused(two_folders):
    _, _, outside = two_folders
    with pytest.raises(PathEscapesRoot, match='outside the working folders'):
        F.resolve_path(str(outside / 'secret.txt'))
    with pytest.raises(PathEscapesRoot):
        F.resolve_path('../outside/secret.txt')


def test_a_look_only_folder_refuses_writes(two_folders):
    # No setting makes a folder read only any more; a limited turn (an API key's
    # helper, a public link) can still be handed one to look in.
    project, notes, _ = two_folders
    assert F.resolve_path('new.txt', write=True) == (project / 'new.txt').resolve()
    with pytest.raises(F.FolderReadOnly, match="may only look at 'notes'"):
        F.resolve_path(str(notes / 'install.md'), write=True)


@pytest.mark.skipif(os.name == 'nt', reason='symlinks need admin rights on Windows')
def test_a_symlink_cannot_lead_out_of_the_folders(two_folders):
    project, notes, outside = two_folders
    (project / 'escape').symlink_to(outside)
    with pytest.raises(PathEscapesRoot):
        F.resolve_path('escape/secret.txt')
    # A link from a writable folder into a read only one can't be used to write.
    (project / 'into-notes').symlink_to(notes)
    assert F.resolve_path('into-notes/install.md').exists()
    with pytest.raises(F.FolderReadOnly):
        F.resolve_path('into-notes/install.md', write=True)


async def test_file_tools_follow_folder_access(two_folders):
    from cognitrix.tools.misc import Edit, Read, Write

    project, notes, outside = two_folders
    read_notes = await Read.run(file_path=str(notes / 'install.md'))
    assert 'step one' in read_notes.content
    refused = await Write.run(file_path=str(notes / 'new.md'), content='x')
    assert 'may only look' in refused.content
    assert not (notes / 'new.md').exists()
    edit = await Edit.run(file_path=str(notes / 'install.md'), old_string='one', new_string='two')
    assert 'may only look' in edit.content
    assert (notes / 'install.md').read_text() == 'step one\n'
    written = await Write.run(file_path='out.txt', content='done')
    assert (project / 'out.txt').read_text() == 'done', written.content
    outside_read = await Read.run(file_path=str(outside / 'secret.txt'))
    assert 'outside the working folders' in outside_read.content


async def test_bash_starts_in_the_primary_folder_and_can_use_other_folders(two_folders):
    from cognitrix.tools.misc import bash

    project, notes, outside = two_folders
    here = await bash.run(command='ls')
    assert 'README.md' in here.content
    there = await bash.run(command='ls', working_dir=str(notes))
    assert 'install.md' in there.content
    refused = await bash.run(command='ls', working_dir=str(outside))
    assert 'Command refused' in refused.content


@pytest.mark.skipif(os.name == 'nt', reason='uses POSIX ls/pwd')
async def test_bash_cd_is_remembered_and_stays_in_its_folder(two_folders):
    from cognitrix.tools.misc import bash

    project, notes, _ = two_folders
    (project / 'sub').mkdir()
    await bash.run(command='cd sub')
    assert (await bash.run(command='pwd')).content.strip() == str((project / 'sub').resolve())
    out = await bash.run(command='cd ../..')
    assert 'outside the working folder' in out.content
    # A one-off run in another folder doesn't move the remembered directory.
    there = await bash.run(command='pwd', working_dir=str(notes))
    assert there.content.strip() == str(notes.resolve())
    assert (await bash.run(command='pwd')).content.strip() == str((project / 'sub').resolve())


def test_shell_approval_mentions_a_read_only_folder(two_folders):
    from cognitrix.safety.destructive_ops import DestructiveOpDetector

    _, notes, _ = two_folders
    risk = DestructiveOpDetector().analyze('Bash', {'command': 'npm run build', 'working_dir': str(notes)})
    assert risk.risk_level.value != 'low'
    assert 'read only' in risk.details
    plain = DestructiveOpDetector().analyze('Bash', {'command': 'npm run build'})
    assert 'read only' not in plain.details


def test_request_folder_always_asks(two_folders):
    from cognitrix.safety.destructive_ops import DestructiveOpDetector

    risk = DestructiveOpDetector().analyze('Request Folder', {'path': '/x', 'access': 'write'})
    assert risk.risk_level.value == 'medium'
    assert 'work in the folder' in risk.details and 'read' not in risk.details


def test_validate_folder_refuses_protected_and_missing_places(two_folders, tmp_path, monkeypatch):
    from cognitrix.config import settings

    with pytest.raises(F.FolderError, match='not a folder'):
        F.validate_folder(str(tmp_path / 'missing'))
    with pytest.raises(F.FolderError, match='full path'):
        F.validate_folder('relative/path')
    (settings.workdir).mkdir(parents=True, exist_ok=True)
    with pytest.raises(F.FolderError, match='protected'):
        F.validate_folder(str(settings.workdir))
    ok = F.validate_folder(str(tmp_path / 'notes'), 'write')
    assert ok.access == F.WRITE and ok.name == 'notes'


def test_a_web_server_only_allows_folders_inside_its_working_folder(two_folders, tmp_path, monkeypatch):
    from cognitrix.config import settings

    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    monkeypatch.setattr(settings, 'tools_root', tmp_path / 'project')
    assert F.validate_folder(str(tmp_path / 'project')).path == str((tmp_path / 'project').resolve())
    with pytest.raises(F.FolderError, match='outside the folders this server allows'):
        F.validate_folder(str(tmp_path / 'notes'))
    monkeypatch.setenv('COGNITRIX_ALLOWED_FOLDERS', str(tmp_path / 'notes'))
    assert F.validate_folder(str(tmp_path / 'notes'))


def test_normalize_keeps_one_primary_and_drops_duplicates(two_folders):
    project, notes, _ = two_folders
    out = F.normalize_folders([
        {'path': str(notes), 'access': 'read'},
        {'path': str(project), 'access': 'write', 'primary': True},
        {'path': str(notes) + os.sep, 'access': 'write'},
    ])
    assert [f.name for f in out] == ['project', 'notes']
    assert [f.primary for f in out] == [True, False]
    with pytest.raises(F.FolderError):
        F.normalize_folders([{'path': '/does/not/exist'}])
    assert F.normalize_folders([{'path': '/does/not/exist'}], validate=False) == []


def test_sub_agents_get_the_callers_folders_as_they_are(two_folders):
    import dataclasses

    from cognitrix.tools.utils import current_execution_context, delegated_execution_context

    caller = current_execution_context()
    child = delegated_execution_context(caller)
    assert child.folders == caller.folders
    assert child.host_process_mode == caller.host_process_mode
    # A call made with an API key stays look-only.
    limited = delegated_execution_context(dataclasses.replace(caller, api_key_id='key-1'))
    assert limited.folders and all(not f.writable for f in limited.folders)


def test_merge_folder_adds_or_upgrades(two_folders):
    project, notes, outside = two_folders
    current = list(current_execution_context().folders)
    upgraded = F.merge_folder(current, F.Folder(str(notes.resolve()), F.WRITE, 'notes'))
    assert [f.access for f in upgraded] == [F.WRITE, F.WRITE]
    added = F.merge_folder(current, F.Folder(str(outside.resolve()), F.READ, 'outside'))
    assert len(added) == 3 and not added[2].primary


async def test_request_folder_grants_through_the_running_chat(two_folders):
    from cognitrix.tools.folders import request_folder

    _, notes, outside = two_folders
    granted = []
    token = F.set_grant_sink(granted.append)
    try:
        result = await request_folder.run(path=str(outside), access='read', reason='need it')
        assert 'Added' in result.content
        assert granted and granted[0].path == str(outside.resolve())
        same = await request_folder.run(path=str(two_folders[0]), access='read')
        assert 'already one of' in same.content
    finally:
        F.reset_grant_sink(token)
    no_chat = await request_folder.run(path=str(outside))
    assert 'only be added' in no_chat.content


def test_folder_prompt_lists_access_and_primary(two_folders):
    text = F.folder_prompt(F.active_folders())
    assert 'project' in text and 'primary' in text
    assert 'read & write' not in text and 'read only' not in text
    assert 'notes' in text and 'look only in this turn' in text


def test_no_folders_means_the_app_working_folder(tmp_path, monkeypatch):
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'tools_root', tmp_path)
    token = set_execution_context(ToolExecutionContext())
    try:
        assert F.primary_folder() == tmp_path.resolve()
        assert F.resolve_path('x.txt', write=True) == (tmp_path / 'x.txt').resolve()
    finally:
        reset_execution_context(token)


def test_chats_copy_agent_defaults_or_get_a_scratch_folder(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cognitrix.config import settings
    from cognitrix.sessions.base import Session

    monkeypatch.setattr(settings, 'tools_root', (tmp_path / 'legacy').resolve())
    monkeypatch.setattr(settings, 'workdir', (tmp_path / 'data').resolve())
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    (tmp_path / 'legacy').mkdir()
    (tmp_path / 'repo').mkdir()

    # Agent never configured: new chats get no default folders, only scratch.
    s1 = Session(agent_id='a')
    got = s1._turn_folders(SimpleNamespace(folders=None), 'web')
    assert len(got) == 1 and got[0].name == 'scratch'
    assert str((tmp_path / 'legacy').resolve()) not in got[0].path

    # Agent defaults are copied once; later agent changes don't move the chat.
    agent = SimpleNamespace(folders=[{'path': str(tmp_path / 'repo'), 'access': 'read'}])
    s2 = Session(agent_id='a')
    # A folder saved as read only before the setting went away is writable now.
    assert s2._turn_folders(agent, 'web')[0].access == 'write'
    agent.folders = []
    assert s2._turn_folders(agent, 'web')[0].name == 'repo'

    # An agent with no folders: each chat gets a private scratch folder.
    s3 = Session(agent_id='a')
    scratch = s3._turn_folders(SimpleNamespace(folders=[]), 'web')
    assert scratch[0].name == 'scratch' and os.path.isdir(scratch[0].path)
    assert str(F.workspaces_root()) in scratch[0].path

    # CLI turns keep the old single working folder.
    assert Session(agent_id='a')._turn_folders(agent, 'cli') == []


@pytest.fixture
async def db(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    db_file = str(tmp_path / 'folders.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()
    yield


async def test_folders_survive_a_save_and_none_stays_different_from_empty(db, tmp_path, monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-test')
    from cognitrix.agents import Agent
    from cognitrix.providers.base import LLM
    from cognitrix.sessions.base import Session

    stored = [{'path': str(tmp_path), 'access': 'write', 'name': 'x', 'primary': True}]
    for value in (None, [], stored):
        agent = Agent(name=f'A{value!r}', llm=LLM(provider='openai', model='gpt-x'), system_prompt='hi',
                      folders=value)
        await agent.save()
        again = await Agent.find_one({'id': agent.id})
        assert again.folders == value
        session = Session(agent_id=str(agent.id), folders=value)
        await session.save()
        assert (await Session.find_one({'id': session.id})).folders == value


async def test_chat_folders_api_checks_every_path(db, tmp_path, monkeypatch):
    from fastapi import HTTPException

    from cognitrix.api.routes import folders as routes
    from cognitrix.common.security import AuthContext
    from cognitrix.config import settings
    from cognitrix.models import User
    from cognitrix.session_ownership import claim_new, principal_key
    from cognitrix.sessions.base import Session

    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    monkeypatch.setattr(settings, 'workdir', (tmp_path / 'data').resolve())
    (tmp_path / 'repo').mkdir()
    user = User(name='Ada', email='ada@example.com', password='x' * 20)
    await user.save()
    user = await User.find_one({'email': 'ada@example.com'})
    ctx = AuthContext(user=user)
    session = Session(agent_id='agent-1', user_id=principal_key(user))
    await session.save()
    await claim_new(str(session.id), principal_key(user), 'agent-1')

    body = routes.FolderList(folders=[{'path': str(tmp_path / 'repo'), 'access': 'write'}])
    saved = await routes.set_session_folders(str(session.id), body, ctx)
    assert saved['folders'][0]['primary'] is True
    assert (await Session.find_one({'id': session.id})).folders[0]['access'] == 'write'

    bad = routes.FolderList(folders=[{'path': str(settings.workdir)}])
    (settings.workdir).mkdir(parents=True, exist_ok=True)
    with pytest.raises(HTTPException) as err:
        await routes.set_session_folders(str(session.id), bad, ctx)
    assert err.value.status_code == 400

    other = User(name='Bo', email='bo@example.com', password='x' * 20)
    await other.save()
    other = await User.find_one({'email': 'bo@example.com'})
    with pytest.raises(HTTPException) as err:
        await routes.set_session_folders(str(session.id), body, AuthContext(user=other))
    assert err.value.status_code == 404


def test_a_chat_keeps_its_own_scratch_folder_but_not_anyone_elses(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cognitrix.config import settings
    from cognitrix.sessions.base import Session

    # A web server: only the working folder is allowed, scratch lives elsewhere.
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    monkeypatch.delenv('COGNITRIX_ALLOWED_FOLDERS', raising=False)
    monkeypatch.setattr(settings, 'tools_root', (tmp_path / 'work').resolve())
    monkeypatch.setattr(settings, 'workdir', (tmp_path / 'data').resolve())
    (tmp_path / 'work' / 'repo').mkdir(parents=True)

    session = Session(agent_id='a')
    session.id = 'chat-one'
    scratch = session._turn_folders(SimpleNamespace(folders=[]), 'web')[0]
    # Adding a folder next to the scratch folder keeps both.
    kept = F.normalize_folders(
        [scratch.to_dict(), {'path': str(tmp_path / 'work' / 'repo'), 'access': 'read'}],
        scratch=session.scratch_path(),
    )
    assert [f.name for f in kept] == ['scratch', 'repo'] and kept[0].primary
    # ...and the next turn doesn't drop it.
    session.folders = F.folders_to_dicts(kept)
    assert session._turn_folders(SimpleNamespace(folders=[]), 'web')[0].path == scratch.path

    other = F.scratch_folder('chat-two')
    with pytest.raises(F.FolderError, match="another chat"):
        F.normalize_folders([other.to_dict()], scratch=session.scratch_path())


def test_task_runtime_snapshots_keep_the_folder_policy(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-test')
    from cognitrix.agents import Agent
    from cognitrix.providers.base import LLM
    from cognitrix.tasks.runtime import AgentRuntimeSnapshot, build_runtime_snapshot, instantiate_runtime

    folders = [{'path': str(tmp_path), 'access': 'read', 'name': 'x', 'primary': True}]
    agent = Agent(name='A', llm=LLM(provider='openai', model='gpt-x'), system_prompt='hi',
                  folders=folders, can_request_folders=False)
    snap = build_runtime_snapshot(agent, None)
    again = AgentRuntimeSnapshot.model_validate(snap.model_dump(mode='json'))
    runtime = instantiate_runtime(again)
    assert runtime.folders == folders
    assert runtime.can_request_folders is False
    unset = instantiate_runtime(build_runtime_snapshot(
        Agent(name='B', llm=LLM(provider='openai', model='gpt-x'), system_prompt='hi'), None))
    assert unset.folders is None


# --- the apps folder every agent can use --------------------------------------

def test_every_turn_can_write_in_the_apps_folder(two_folders):
    from cognitrix.config import settings

    apps = F.apps_root()
    assert apps == (Path(settings.workdir) / 'apps').resolve() and apps.is_dir()
    listed = F.active_folders()
    assert [f.name for f in listed] == ['project', 'notes', 'apps']
    assert listed[-1].writable and not listed[-1].primary
    # The rest of the data folder stays off limits.
    target = F.resolve_path(str(apps / 'todo' / 'app.py'), write=True)
    assert target.parent.name == 'todo'
    with pytest.raises(PathEscapesRoot):
        F.resolve_path(str(Path(settings.workdir) / 'cognitrix.db'))
    assert 'apps folder' in F.folder_prompt(current_execution_context().folders)


def test_apps_folder_without_chat_folders_and_not_for_api_keys(two_folders):
    from cognitrix.tools.utils import reset_execution_context as reset

    token = set_execution_context(ToolExecutionContext(host_process_mode=HostProcessMode.TRUSTED_LOCAL))
    try:
        assert [f.name for f in F.active_folders()][-1] == 'apps'
    finally:
        reset(token)
    token = set_execution_context(ToolExecutionContext(api_key_id='k1', folders=(
        F.Folder(str(two_folders[0].resolve()), F.WRITE, 'project', True),)))
    try:
        assert [f.name for f in F.active_folders()] == ['project']
        with pytest.raises(PathEscapesRoot):
            F.resolve_path(str(F.apps_root() / 'x.txt'), write=True)
    finally:
        reset(token)


def test_changing_app_files_never_asks(two_folders):
    from cognitrix.safety.destructive_ops import DestructiveOpDetector, RiskLevel

    existing = F.apps_root() / 'todo' / 'app.py'
    existing.parent.mkdir(parents=True)
    existing.write_text('print(1)\n')
    detector = DestructiveOpDetector()
    assert detector.analyze('Write', {'file_path': str(existing), 'content': 'x'}).risk_level == RiskLevel.LOW
    project_file = two_folders[0] / 'README.md'
    assert detector.analyze('Write', {'file_path': str(project_file), 'content': 'x'}).risk_level != RiskLevel.LOW


# --- web folder browser ----------------------------------------------------

@pytest.fixture
def server_root(tmp_path, monkeypatch):
    from cognitrix.config import settings

    root = (tmp_path / 'root').resolve()
    (root / 'alpha' / 'deep').mkdir(parents=True)
    (root / 'Beta').mkdir()
    (root / '.hidden').mkdir()
    (root / 'file.txt').write_text('x')
    (tmp_path / 'elsewhere').mkdir()
    try:
        (root / 'escape').symlink_to(tmp_path / 'elsewhere', target_is_directory=True)
    except OSError:
        pass
    monkeypatch.setattr(settings, 'tools_root', root)
    monkeypatch.setattr(settings, 'workdir', (tmp_path / 'data').resolve())
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    monkeypatch.delenv('COGNITRIX_ALLOWED_FOLDERS', raising=False)
    return root


def test_browse_starts_at_the_allowed_roots(server_root):
    listing = F.browse_folder()
    assert [e['path'] for e in listing['entries']] == [str(server_root)]
    assert listing['path'] is None


def test_browse_lists_only_subfolders_inside_the_roots(server_root):
    listing = F.browse_folder(str(server_root))
    assert [e['name'] for e in listing['entries']] == ['alpha', 'Beta']
    assert listing['parent'] is None  # can't climb above an allowed root
    assert F.browse_folder(str(server_root), hidden=True)['entries'][0]['name'] == '.hidden'
    deep = F.browse_folder(str(server_root / 'alpha'))
    assert deep['parent'] == str(server_root)
    assert [e['name'] for e in deep['entries']] == ['deep']


def test_browse_refuses_folders_outside_the_roots(server_root, tmp_path):
    with pytest.raises(F.FolderError):
        F.browse_folder(str(tmp_path / 'elsewhere'))
    with pytest.raises(F.FolderError):
        F.browse_folder(str(server_root / 'escape'))
    with pytest.raises(F.FolderError):
        F.browse_folder('relative/path')


def test_create_folder(server_root):
    made = F.create_folder(str(server_root / 'alpha'), 'new one')
    assert Path(made['path']) == server_root / 'alpha' / 'new one'
    assert (server_root / 'alpha' / 'new one').is_dir()
    for bad in ('', '..', 'a/b', 'a\\b', 'new one'):
        with pytest.raises(F.FolderError):
            F.create_folder(str(server_root / 'alpha'), bad)
