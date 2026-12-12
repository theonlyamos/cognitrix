"""Changes made on a real computer by anything, not only Write and Edit
(cognitrix/file_changes/snapshots.py + turns.py).

- A chat's writable folders get a baseline before a turn and are compared
  with it after; a file changed by a shell command or a coding agent CLI shows
  in the changes view like a Write/Edit change.
- Added, changed and deleted files are listed and can be put back.
- Files git has as they are aren't copied: their text comes from git.
- What the person changes between turns becomes part of the baseline.
- A paired PC answers the same comparison in pieces.
- A change git has committed since (whoever ran the commit) leaves the list,
  and the next turn compares with the commit.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from cognitrix.file_changes import service, snapshots, turns
from cognitrix.tools.utils import ToolExecutionContext, set_execution_context


@pytest.fixture
async def db(tmp_path, monkeypatch):
    from odbms import DBMS

    monkeypatch.setenv('COGNITRIX_ALLOWED_FOLDERS', str(tmp_path))
    monkeypatch.setattr(snapshots, 'home', lambda: tmp_path / 'history')

    from cognitrix.config import _ensure_schema

    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'snap.db'))
    await _ensure_schema()
    yield
    set_execution_context(ToolExecutionContext())


def _session(folder):
    return SimpleNamespace(id='s1', user_id='u1', agent_id='a1', task_id=None,
                           folders=[{'path': str(folder), 'access': 'write', 'primary': True}],
                           scratch_path=lambda: str(folder / '.scratch'))


def _folder(path):
    from cognitrix.common.folders import normalize_folders
    return list(normalize_folders([{'path': str(path), 'access': 'write', 'primary': True}], validate=False))


async def _turn(folder, work):
    """One turn on this machine: ``work`` changes files the way a shell
    command or a coding agent CLI would (not through Write/Edit)."""
    session = _session(folder)
    snap = await turns.start(session, SimpleNamespace(id='a1'), 'web', ToolExecutionContext(user_id='u1'),
                             _folder(folder), (), False, None)
    assert snap is not None
    work()
    await turns.finish(snap)
    return session


def _files(changes):
    return {f['path']: f for src in changes['sources'] for f in src['files']}


def _bump(path, text):
    path.write_text(text, encoding='utf-8')
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))


async def test_shell_changes_are_listed_and_put_back(db, tmp_path):
    folder = tmp_path / 'proj'
    folder.mkdir()
    (folder / 'app.py').write_text('a = 1\nb = 2\n', encoding='utf-8')
    (folder / 'old.txt').write_text('keep me\n', encoding='utf-8')
    (folder / 'node_modules').mkdir()
    (folder / 'node_modules' / 'x.js').write_text('x\n', encoding='utf-8')

    def work():
        _bump(folder / 'app.py', 'a = 1\nb = 3\n')
        (folder / 'new.md').write_text('# New\n', encoding='utf-8')
        (folder / 'old.txt').unlink()
        (folder / 'node_modules' / 'x.js').write_text('y\n', encoding='utf-8')

    session = await _turn(folder, work)
    changes = await service.chat_changes(session)
    files = _files(changes)
    assert set(files) == {'app.py', 'new.md', 'old.txt'}
    assert files['app.py']['status'] == 'modified' and (files['app.py']['added'], files['app.py']['removed']) == (1, 1)
    assert files['new.md']['status'] == 'added'
    assert files['old.txt']['status'] == 'deleted' and files['old.txt']['removed'] >= 1
    assert changes['sources'][0]['label'] == 'This computer'

    key = changes['sources'][0]['key']
    await service.reject(session, key, None, None)
    assert (folder / 'app.py').read_text(encoding='utf-8') == 'a = 1\nb = 2\n'
    assert (folder / 'old.txt').read_text(encoding='utf-8').rstrip('\n') == 'keep me'
    assert not (folder / 'new.md').exists()
    assert _files(await service.chat_changes(session)) == {}


async def test_change_undone_by_the_agent_leaves_nothing(db, tmp_path):
    folder = tmp_path / 'proj'
    folder.mkdir()
    (folder / 'a.txt').write_text('one\n', encoding='utf-8')
    session = await _turn(folder, lambda: _bump(folder / 'a.txt', 'two\n'))
    assert 'a.txt' in _files(await service.chat_changes(session))
    await _turn(folder, lambda: _bump(folder / 'a.txt', 'one\n'))
    assert _files(await service.chat_changes(session)) == {}


async def test_person_edits_between_turns_join_the_baseline(db, tmp_path):
    folder = tmp_path / 'proj'
    folder.mkdir()
    (folder / 'a.txt').write_text('one\n', encoding='utf-8')
    (folder / 'b.txt').write_text('bee\n', encoding='utf-8')
    session = await _turn(folder, lambda: _bump(folder / 'a.txt', 'two\n'))
    # The person edits b.txt (and a.txt, which the agent already changed).
    _bump(folder / 'b.txt', 'bee by hand\n')
    _bump(folder / 'a.txt', 'two and more\n')
    await _turn(folder, lambda: None)
    files = _files(await service.chat_changes(session))
    assert set(files) == {'a.txt'}
    assert files['a.txt']['added'] == 1 and files['a.txt']['removed'] == 1


async def test_binary_change_is_listed_without_lines(db, tmp_path):
    folder = tmp_path / 'proj'
    folder.mkdir()
    (folder / 'pic.png').write_bytes(b'\x89PNG\0\0one')

    def work():
        (folder / 'pic.png').write_bytes(b'\x89PNG\0\0two!')

    session = await _turn(folder, work)
    f = _files(await service.chat_changes(session))['pic.png']
    assert f['binary'] and f['hunks'] == []
    await service.accept(session, (await service.chat_changes(session))['sources'][0]['key'], f['full_path'], None)
    assert _files(await service.chat_changes(session))['pic.png']['state'] == 'accepted'


@pytest.mark.skipif(not shutil.which('git'), reason='needs git')
async def test_git_files_are_not_copied(db, tmp_path):
    folder = tmp_path / 'repo'
    folder.mkdir()
    env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't',
           'GIT_COMMITTER_EMAIL': 't@t'}
    (folder / 'main.py').write_text('print(1)\n', encoding='utf-8')
    (folder / '.gitignore').write_text('out/\n', encoding='utf-8')
    for cmd in (['init', '-q'], ['add', '.'], ['commit', '-qm', 'one']):
        subprocess.run(['git', *cmd], cwd=folder, check=True, env=env)
    (folder / 'out').mkdir()
    (folder / 'out' / 'build.txt').write_text('ignored\n', encoding='utf-8')

    def work():
        _bump(folder / 'main.py', 'print(2)\n')
        (folder / 'out' / 'build.txt').write_text('still ignored\n', encoding='utf-8')

    session = await _turn(folder, work)
    data = snapshots._load('s1')
    assert data['files'][str(folder / 'main.py')][2].startswith('g:')
    assert not (tmp_path / 'history' / 'blobs').exists() or not any((tmp_path / 'history' / 'blobs').rglob('*'))
    files = _files(await service.chat_changes(session))
    assert set(files) == {'main.py'}
    assert [line for h in files['main.py']['hunks'] for line in h['lines'] if line[0] == '-'] == [['-', 'print(1)']]


async def test_paired_pc_answers_in_pieces(db, tmp_path, monkeypatch):
    folder = tmp_path / 'pc'
    folder.mkdir()
    (folder / 'a.txt').write_text('one\n', encoding='utf-8')
    calls = []

    async def fake_call(snap, args):
        calls.append(args['action'])
        return snapshots.pc_call(args, [str(folder)], 'pc-chat')

    monkeypatch.setattr(turns, '_pc_call', fake_call)
    monkeypatch.setattr('cognitrix.computer.paired.turn._project_folders', lambda: {})
    session = _session(folder)
    snap = await turns.start(session, SimpleNamespace(id='a1'), 'web', ToolExecutionContext(user_id='u1'),
                             [], (), False, {'id': 'dev1'})
    assert snap is not None and snap.where == 'pc'
    _bump(folder / 'a.txt', 'two\n')
    assert await turns.finish(snap) == 1
    assert calls == ['begin', 'finish', 'texts']
    from cognitrix.file_changes.models import FileChange
    row = await FileChange.find_one({'session_id': 's1', 'location': 'pc', 'device_id': 'dev1'})
    assert (row.before, row.after, row.existed) == ('one\n', 'two\n', True)


async def test_sandbox_and_read_only_turns_are_left_out(db, tmp_path):
    folder = tmp_path / 'proj'
    folder.mkdir()
    session = _session(folder)
    agent = SimpleNamespace(id='a1')
    assert await turns.start(session, agent, 'web', ToolExecutionContext(), _folder(folder), (), True, None) is None
    assert await turns.start(session, agent, 'web', ToolExecutionContext(), _folder(folder), (), False,
                             {'id': 'd', 'read_only': True}) is None
    from cognitrix.common.folders import READ, Folder
    ro = [Folder(str(folder), READ, 'proj', True)]  # a turn that may only look
    assert await turns.start(session, agent, 'web', ToolExecutionContext(), ro, (), False, None) is None


@pytest.mark.skipif(os.name == 'nt', reason='symlinks need rights on Windows')
async def test_a_file_swapped_for_a_link_is_not_read(db, tmp_path):
    folder = tmp_path / 'proj'
    folder.mkdir()
    outside = tmp_path / 'secret.txt'
    outside.write_text('secret\n', encoding='utf-8')
    (folder / 'a.txt').write_text('one\n', encoding='utf-8')

    def work():
        (folder / 'a.txt').unlink()
        (folder / 'a.txt').symlink_to(outside)

    session = await _turn(folder, work)
    from cognitrix.file_changes.models import FileChange
    for row in await FileChange.find({'session_id': 's1'}) or []:
        assert 'secret' not in (row.after or '')
    assert 'secret' not in str(await service.chat_changes(session))


async def test_pc_only_reads_folders_it_still_shares(db, tmp_path):
    shared, unshared = tmp_path / 'b', tmp_path / 'a'
    for f in (shared, unshared):
        f.mkdir()
        (f / 'x.txt').write_text('one\n', encoding='utf-8')
    snapshots.pc_call({'action': 'begin'}, [str(unshared), str(shared)], 'pc')
    _bump(unshared / 'x.txt', 'private\n')
    _bump(shared / 'x.txt', 'two\n')
    out = snapshots.pc_call({'action': 'finish'}, [str(shared)], 'pc')
    assert [f['path'] for f in out['files']] == [str(shared / 'x.txt')]
    snapshots.pc_call({'action': 'finish'}, [str(unshared), str(shared)], 'pc')
    assert snapshots.pc_call({'action': 'texts', 'path': str(unshared / 'x.txt')}, [str(shared)], 'pc') == {'gone': True}


def test_pc_answer_stays_under_the_hub_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshots, 'home', lambda: tmp_path / 'history')
    folder = tmp_path / 'pc'
    folder.mkdir()
    (folder / 'zh.txt').write_text('a' * 50_000, encoding='utf-8')
    snapshots.pc_call({'action': 'begin'}, [str(folder)], 'pc')
    _bump(folder / 'zh.txt', '中' * 50_000)
    snapshots.pc_call({'action': 'finish'}, [str(folder)], 'pc')
    out = snapshots.pc_call({'action': 'texts', 'path': str(folder / 'zh.txt')}, [str(folder)], 'pc')
    import json
    assert out['too_big'] and len(json.dumps(out)) < snapshots.PC_ANSWER


@pytest.mark.skipif(not shutil.which('git') or os.name == 'nt', reason='needs git and a shell script')
def test_git_settings_in_the_folder_run_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshots, 'home', lambda: tmp_path / 'history')
    folder = tmp_path / 'repo'
    folder.mkdir()
    (folder / 'a.txt').write_text('one\n', encoding='utf-8')
    subprocess.run(['git', 'init', '-q'], cwd=folder, check=True)
    marker = tmp_path / 'ran'
    script = tmp_path / 'watch.sh'
    script.write_text(f'#!/bin/sh\ntouch {marker}\n', encoding='utf-8')
    script.chmod(0o755)
    subprocess.run(['git', 'config', 'core.fsmonitor', str(script)], cwd=folder, check=True)
    snapshots.begin('g1', [str(folder)])
    _bump(folder / 'a.txt', 'two\n')
    assert [c.path for c in snapshots.finish('g1')] == [str(folder / 'a.txt')]
    assert not marker.exists()


async def test_deleting_a_chat_drops_its_changes(db, tmp_path):
    folder = tmp_path / 'proj'
    folder.mkdir()
    (folder / 'a.txt').write_text('one\n', encoding='utf-8')
    await _turn(folder, lambda: _bump(folder / 'a.txt', 'two\n'))
    from cognitrix.file_changes.models import FileChange
    from cognitrix.sessions.base import Session
    assert await FileChange.find({'session_id': 's1'})
    session = Session(id='s1', user_id='u1')
    await session.save()
    await Session.delete('s1')
    assert not await FileChange.find({'session_id': 's1'})
    assert not snapshots._manifest_path('s1').exists()


# ---------------------------------------------------------------------------
# A baseline never holds a turn (v0.7.21: every chat sat on "Thinking..."
# while the main assistant's home folder was being copied)
# ---------------------------------------------------------------------------

def test_home_and_whole_drives_get_no_baseline(tmp_path, monkeypatch):
    home = tmp_path / 'home' / 'me'
    (home / 'project').mkdir(parents=True)
    monkeypatch.setattr(snapshots.Path, 'home', classmethod(lambda cls: home))
    assert snapshots.too_broad(str(home))
    assert snapshots.too_broad(str(home.parent))
    assert snapshots.too_broad(os.path.abspath(os.sep))
    assert not snapshots.too_broad(str(home / 'project'))
    assert snapshots._clean_roots([str(home), str(home / 'project')]) == [str(home / 'project')]


async def test_home_folder_turn_starts_without_a_baseline(db, tmp_path, monkeypatch):
    monkeypatch.setattr(snapshots.Path, 'home', classmethod(lambda cls: tmp_path))
    session = _session(tmp_path)
    snap = await turns.start(session, SimpleNamespace(id='a1'), 'web', ToolExecutionContext(user_id='u1'),
                             _folder(tmp_path), (), False, None)
    assert snap is not None
    await turns.finish(snap)
    assert not (tmp_path / 'history' / 'chats').exists()


async def test_slow_baseline_lets_the_turn_go_on(db, tmp_path, monkeypatch):
    import threading
    import time

    release = threading.Event()

    def slow_begin(session_id, roots):
        release.wait(5)
        return {}

    monkeypatch.setattr(snapshots, 'begin', slow_begin)
    monkeypatch.setattr(turns, 'BEGIN_WAIT', 0.2)
    started = time.monotonic()
    snap = await turns.start(_session(tmp_path), SimpleNamespace(id='a1'), 'web',
                             ToolExecutionContext(user_id='u1'), _folder(tmp_path), (), False, None)
    release.set()
    assert snap is None
    assert time.monotonic() - started < 3


def test_a_busy_baseline_is_skipped_not_waited_on(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshots, 'home', lambda: tmp_path / 'history')
    monkeypatch.setattr(snapshots, 'LOCK_SECONDS', 0.1)
    (tmp_path / 'work').mkdir()
    lock = snapshots._chat_lock('busy')
    with lock:
        with pytest.raises(snapshots.Busy):
            snapshots.begin('busy', [str(tmp_path / 'work')])
        with pytest.raises(snapshots.Busy):
            snapshots.finish('busy')


def test_copying_stops_at_its_time_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshots, 'home', lambda: tmp_path / 'history')
    monkeypatch.setattr(snapshots, 'COPY_SECONDS', -1)
    work = tmp_path / 'work'
    work.mkdir()
    (work / 'a.txt').write_text('hello')
    snapshots.begin('late', [str(work)])
    data = snapshots._load('late')
    assert data['files'][str(work / 'a.txt')][2] == snapshots.UNKEPT


def test_cloud_only_files_are_noted_not_opened(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshots, 'home', lambda: tmp_path / 'history')
    work = tmp_path / 'work'
    work.mkdir()
    placeholder = work / 'cloud.txt'
    placeholder.write_text('in the cloud')
    monkeypatch.setattr(snapshots, '_cloud_only', lambda st: True)
    snapshots.begin('cloud', [str(work)])
    entry = snapshots._load('cloud')['files'][str(placeholder)]
    # Known to exist (so putting a change back never deletes it), text unknown.
    assert entry[2] == snapshots.UNKEPT
    assert not list((tmp_path / 'history' / 'blobs').glob('*/*'))


GIT_ENV = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't',
           'GIT_COMMITTER_EMAIL': 't@t'}


def _git(folder, *args):
    subprocess.run(['git', *args], cwd=folder, check=True, env=GIT_ENV, capture_output=True)


def _repo(tmp_path, files):
    folder = tmp_path / 'repo'
    folder.mkdir()
    for name, text in files.items():
        (folder / name).write_text(text, encoding='utf-8')
    _git(folder, 'init', '-q')
    _git(folder, 'add', '.')
    _git(folder, 'commit', '-qm', 'one')
    return folder


@pytest.mark.skipif(not shutil.which('git'), reason='needs git')
async def test_committed_changes_leave_the_list(db, tmp_path):
    folder = _repo(tmp_path, {'a.py': 'a = 1\n', 'b.py': 'b = 1\n', 'gone.py': 'x\n'})
    (folder / '.gitignore').write_text('secret.txt\n', encoding='utf-8')

    def work():
        _bump(folder / 'a.py', 'a = 2\n')
        _bump(folder / 'b.py', 'b = 2\n')
        (folder / 'new.py').write_text('n = 1\n', encoding='utf-8')
        (folder / 'secret.txt').write_text('s\n', encoding='utf-8')
        (folder / 'gone.py').unlink()

    session = await _turn(folder, work)
    assert set(_files(await service.chat_changes(session))) == {'a.py', 'b.py', 'new.py', 'gone.py'}

    # The agent (or the person) commits some of it: those leave the list.
    _git(folder, 'add', 'a.py', 'new.py', 'gone.py')
    _git(folder, 'commit', '-qm', 'two')
    _git(folder, 'add', 'b.py')   # staged, not committed: still waiting
    assert set(_files(await service.chat_changes(session))) == {'b.py'}

    # The next turn compares with the commit, not with the chat's first look.
    await _turn(folder, lambda: _bump(folder / 'a.py', 'a = 3\n'))
    files = _files(await service.chat_changes(session))
    assert set(files) == {'a.py', 'b.py'}
    assert [ln for h in files['a.py']['hunks'] for ln in h['lines'] if ln[0] != ' '] == [['-', 'a = 2'], ['+', 'a = 3']]


@pytest.mark.skipif(not shutil.which('git'), reason='needs git')
async def test_write_edit_changes_committed_in_the_turn_leave_the_list(db, tmp_path):
    from cognitrix.file_changes.models import FileChange
    folder = _repo(tmp_path, {'a.py': 'a = 1\n'})
    outside = tmp_path / 'loose.txt'
    outside.write_text('x\n', encoding='utf-8')
    for path, before, after in ((folder / 'a.py', 'a = 1\n', 'a = 2\n'), (outside, 'x\n', 'y\n')):
        path.write_text(after, encoding='utf-8')
        await FileChange(session_id='s1', path=str(path), before=before, after=after).save()
    _git(folder, 'commit', '-qam', 'two')
    session = _session(folder)
    files = {f['full_path'] for src in (await service.chat_changes(session))['sources'] for f in src['files']}
    assert files == {str(outside)}   # not in a repository: never counts as committed


@pytest.mark.skipif(not shutil.which('git'), reason='needs git')
async def test_paired_pc_drops_committed_changes(db, tmp_path, monkeypatch):
    from cognitrix.file_changes.models import FileChange
    folder = _repo(tmp_path, {'a.txt': 'one\n', 'b.txt': 'one\n'})
    calls = []

    async def fake_hub_call(device_id, name, args, **kwargs):
        import json
        calls.append((device_id, args['action'], kwargs['ctx']['session_id']))
        return json.dumps(snapshots.pc_call(args, [str(folder)], kwargs['ctx']['session_id']))

    from cognitrix.computer.paired.hub import hub
    monkeypatch.setattr(hub, 'call', fake_hub_call)
    monkeypatch.setattr('cognitrix.computer.paired.turn._project_folders', lambda: {})
    for name in ('a.txt', 'b.txt'):
        (folder / name).write_text('two\n', encoding='utf-8')
        await FileChange(session_id='s1', location='pc', device_id='dev1', path=str(folder / name),
                         before='one\n', after='two\n').save()
    _git(folder, 'commit', '-qm', 'two', '--', 'a.txt')
    await service.chat_changes(_session(folder))
    rows = await FileChange.find({'session_id': 's1'})
    assert [r.path for r in rows] == [str(folder / 'b.txt')]
    assert calls == [('dev1', 'committed', 's1')]


def test_pc_only_checks_shared_folders(tmp_path):
    folder = _repo(tmp_path, {'a.txt': 'one\n'})
    assert snapshots.pc_call({'action': 'committed', 'paths': [str(folder / 'a.txt')]}, [str(tmp_path / 'other')],
                             'c1') == {'paths': []}
    assert snapshots.pc_call({'action': 'committed', 'paths': [str(folder / 'a.txt')]}, [str(folder)],
                             'c1') == {'paths': [str(folder / 'a.txt')]}


async def test_sandbox_commits_stay_listed_until_copied_back(db, tmp_path, monkeypatch):
    ran = []

    class FakeWork:
        quiet = False

        def project_for(self, folder, copy=True):
            return 'proj'

        def changes(self, name, patch=True):
            return {'path': '/home/agent/work/proj', 'source': '/me/proj',
                    'files': [{'path': p, 'status': 'modified', 'added': 1, 'removed': 1}
                              for p in ('a.py', 'b.py', 'c.py')], 'patch': ''}

        def run(self, command, cwd=None, timeout=120, **kw):
            ran.append((self.quiet, cwd))
            return {'exit_code': 0, 'output': f'a.py\nb.py\n{service._COMMIT_MARK}\n M b.py\n'}

    monkeypatch.setattr(service, '_sandbox_work', lambda session: FakeWork())
    folder = tmp_path / 'proj'
    folder.mkdir()
    [src] = (await service.chat_changes(_session(folder)))['sources']
    # Committed in the sandbox isn't on the computer yet: still listed, marked.
    assert [(f['path'], f['committed']) for f in src['files']] == [('a.py', True), ('b.py', False), ('c.py', False)]
    assert ran == [(True, '/home/agent/work/proj')]


async def test_comparison_after_the_turn_is_waited_on_by_the_next_turn_and_the_changes_view(db, tmp_path,
                                                                                          monkeypatch):
    # The turn no longer waits for its folder comparison (git over big
    # folders showed "Still working…" under a finished reply); the next turn
    # and the changes view do, so no change is missed.
    import asyncio
    import threading

    folder = tmp_path / 'work'
    folder.mkdir()
    (folder / 'a.txt').write_text('one\n', encoding='utf-8')
    session = _session(folder)
    snap = await turns.start(session, SimpleNamespace(id='a1'), 'web', ToolExecutionContext(user_id='u1'),
                             _folder(folder), (), False, None)
    _bump(folder / 'a.txt', 'two\n')
    gate = threading.Event()
    real = snapshots.finish

    def slow_finish(*args, **kwargs):
        gate.wait(5)
        return real(*args, **kwargs)

    monkeypatch.setattr(snapshots, 'finish', slow_finish)
    turns.finish_later(snap)  # returns at once
    assert 's1' in turns._PENDING
    waiting = asyncio.create_task(turns.settled('s1'))
    await asyncio.sleep(0.05)
    assert not waiting.done()
    gate.set()
    await waiting
    assert 's1' not in turns._PENDING
    assert 'a.txt' in _files(await service.chat_changes(session))
