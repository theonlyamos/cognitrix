"""An agent called with Call Agent works where its caller works, with the
caller's access: the same folders (it can change files and run commands
there), the same sandbox or paired PC. Nothing has to be shared first, and it
never gets more than the caller has."""
import os

from cognitrix.common.folders import WRITE, Folder
from cognitrix.common.process_security import HostProcessMode
from cognitrix.tools.utils import ToolExecutionContext
from tests.test_call_agent_handoff import (
    _background_done,
    _call,
    _capture_reports,
    _fake_turn,
    _patch_target,
)
from tests.test_session_ownership_routes import _initialize_routes_db, _owned_session


def _folders(tmp_path):
    project = tmp_path / 'project'
    (project / 'app').mkdir(parents=True)
    docs = tmp_path / 'docs'
    docs.mkdir()
    return project, docs, (
        Folder(str(project), WRITE, 'project', True),
        Folder(str(docs), WRITE, 'docs', False),
    )


def _ctx(chat_id, folders, **kwargs):
    return ToolExecutionContext(
        session_id=str(chat_id), user_id='user-1', agent_id='agent-1', folders=folders,
        host_process_mode=kwargs.pop('host_process_mode', HostProcessMode.TRUSTED_LOCAL), **kwargs)


def _by_path(folders):
    return {os.path.normcase(f.path): f for f in folders}


async def _setup(tmp_path, monkeypatch):
    await _initialize_routes_db(tmp_path / 'db')
    _patch_target(monkeypatch)
    seen = {}
    _fake_turn(monkeypatch, seen)
    parent = await _owned_session('user-1', 'agent-1')
    return seen, parent


async def test_a_called_agent_can_change_the_callers_folders(tmp_path, monkeypatch):
    from cognitrix.sessions.base import Session

    seen, parent = await _setup(tmp_path, monkeypatch)
    project, docs, folders = _folders(tmp_path)

    out = await _call(_ctx(parent.id, folders), name='Researcher', task='Fix the bug')

    assert out == 'Research done.'
    helper_id, _message, ctx = seen['turns'][0]
    assert ctx.host_process_mode is HostProcessMode.TRUSTED_LOCAL
    shared = _by_path(ctx.folders)
    assert shared[os.path.normcase(str(project))].access == WRITE
    assert shared[os.path.normcase(str(project))].primary
    assert shared[os.path.normcase(str(docs))].access == WRITE
    # The helper acts as itself, in its own chat.
    assert ctx.session_id == str(helper_id) and ctx.agent_id != 'agent-1'
    helper = await Session.get(helper_id)
    assert {f['path'] for f in helper.folders} == {str(project), str(docs)}


async def test_share_folders_is_still_accepted_and_changes_nothing(tmp_path, monkeypatch):
    seen, parent = await _setup(tmp_path, monkeypatch)
    project, _docs, folders = _folders(tmp_path)

    out = await _call(_ctx(parent.id, folders), name='Researcher', task='Build it',
                      share_folders=['primary', '/definitely/not/mine'])

    assert out == 'Research done.'
    ctx = seen['turns'][0][2]
    assert next(f for f in ctx.folders if f.primary).path == str(project)


async def test_a_called_agent_never_gets_commands_the_caller_does_not_have(tmp_path, monkeypatch):
    seen, parent = await _setup(tmp_path, monkeypatch)
    _project, _docs, folders = _folders(tmp_path)

    await _call(_ctx(parent.id, folders, host_process_mode=HostProcessMode.DENY),
                name='Researcher', task='Fix it')

    assert seen['turns'][0][2].host_process_mode is HostProcessMode.DENY


async def test_a_look_only_caller_hands_on_look_only(tmp_path, monkeypatch):
    seen, parent = await _setup(tmp_path, monkeypatch)
    _project, _docs, folders = _folders(tmp_path)

    await _call(_ctx(parent.id, folders, read_only=True), name='Researcher', task='Look')

    assert seen['turns'][0][2].read_only is True


async def test_handed_off_helpers_work_in_the_callers_folders(tmp_path, monkeypatch):
    seen, parent = await _setup(tmp_path, monkeypatch)
    _capture_reports(monkeypatch)
    project, _docs, folders = _folders(tmp_path)

    out = await _call(_ctx(parent.id, folders), name='Researcher', task='Build it', mode='handoff')

    assert 'Handed off to Researcher' in out
    await _background_done()
    ctx = seen['turns'][0][2]
    assert ctx.host_process_mode is HostProcessMode.TRUSTED_LOCAL
    assert _by_path(ctx.folders)[os.path.normcase(str(project))].access == WRITE


async def test_a_chat_on_a_paired_pc_hands_the_pc_on(tmp_path, monkeypatch):
    seen, parent = await _setup(tmp_path, monkeypatch)
    _project, _docs, folders = _folders(tmp_path)

    await _call(_ctx(parent.id, folders, device='pc-1'), name='Researcher', task='Fix it')
    ctx = seen['turns'][0][2]
    assert ctx.device == 'pc-1' and ctx.device_read_only is False

    # A caller that may only look at the PC can't hand on more.
    await _call(_ctx(parent.id, folders, device='pc-1', device_read_only=True),
                name='Researcher', task='Look')
    assert seen['turns'][1][2].device_read_only is True
