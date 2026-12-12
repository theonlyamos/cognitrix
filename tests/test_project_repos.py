"""GitHub repositories connected to projects (cognitrix/projects/repos.py,
cognitrix/tools/project_repos.py)."""
import shutil
import subprocess
from pathlib import Path

import pytest

from cognitrix.projects import repos
from cognitrix.tools.utils import ToolExecutionContext, set_execution_context

HAS_GIT = shutil.which('git') is not None


@pytest.fixture
async def db(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'project_repos.db'))
    await _ensure_schema()
    yield
    set_execution_context(ToolExecutionContext())


class _Response:
    def __init__(self, status: int, data):
        self.status_code = status
        self._data = data
        self.text = str(data)
        self.headers = {}

    def json(self):
        return self._data


def _fake_github(monkeypatch, known: dict[str, dict], token: str = 'tok'):
    calls = []

    async def get(path, tok, params=None):
        calls.append(path)
        name = path.removeprefix('/repos/')
        if name in known and (tok or not known[name].get('private')):
            return _Response(200, known[name])
        return _Response(404, {'message': 'Not Found'})

    async def token_for(owner):
        return token

    monkeypatch.setattr(repos, '_get', get)
    monkeypatch.setattr(repos, 'token_for', token_for)
    return calls


# ---------------------------------------------------------------- names

def test_parse_repo_accepts_names_and_links():
    assert repos.parse_repo('octo/hello') == 'octo/hello'
    assert repos.parse_repo('https://github.com/octo/hello') == 'octo/hello'
    assert repos.parse_repo('https://github.com/octo/hello.git') == 'octo/hello'
    assert repos.parse_repo('github.com/octo/hello/tree/main/src') == 'octo/hello'
    assert repos.parse_repo('git@github.com:octo/hello.git') == 'octo/hello'
    for bad in ('', 'hello', 'a/b/c', 'https://gitlab.com/a/b', 'octo/..'):
        with pytest.raises(repos.RepoError):
            repos.parse_repo(bad)


def test_branches_and_lists_are_cleaned():
    assert repos.clean_branch('feature/x') == 'feature/x'
    for bad in ('-x', 'a..b', 'a b', 'x.lock', 'a/'):
        with pytest.raises(repos.RepoError):
            repos.clean_branch(bad)
    items = repos.clean_repos(['octo/hello', {'repo': 'https://github.com/OCTO/hello'}, {'repo': 'me/app', 'branch': 'dev'}])
    assert [i['repo'] for i in items] == ['octo/hello', 'me/app']
    assert items[1]['branch'] == 'dev'
    with pytest.raises(repos.RepoError):
        repos.clean_repos([f'o/r{i}' for i in range(repos.MAX_REPOS + 1)])


def test_folder_names_and_lookup():
    items = [{'repo': 'a/app'}, {'repo': 'b/app'}, {'repo': 'c/site'}, {'repo': 'c/a-app'}]
    names = repos.folder_names(items)
    assert names == {'a/app': 'a__app', 'b/app': 'b__app', 'c/site': 'c__site', 'c/a-app': 'c__a-app'}
    assert len(set(names.values())) == len(items)
    assert repos.find(items, 'c/site')['repo'] == 'c/site'
    assert repos.find(items, 'site')['repo'] == 'c/site'
    assert repos.find(items, 'app') is None  # two of them
    assert repos.find(items, '') is None
    assert repos.find([{'repo': 'a/app'}], '')['repo'] == 'a/app'
    assert repos.work_branch('0b5c1e2a-1234-4abc-9def-00aa11bb22cc') == 'cognitrix/11bb22cc'


# ---------------------------------------------------------------- the project's list

async def test_create_and_update_project_with_repos(db, monkeypatch):
    from cognitrix.projects import store

    calls = _fake_github(monkeypatch, {
        'octo/hello': {'full_name': 'octo/hello', 'default_branch': 'trunk', 'private': True,
                       'permissions': {'push': True}},
        'octo/docs': {'full_name': 'octo/docs', 'default_branch': 'main', 'private': False,
                      'permissions': {'push': False}},
    })
    row = await store.create('u1', {'name': 'Site', 'repos': ['https://github.com/octo/hello']})
    assert row.repos == [{'repo': 'octo/hello', 'branch': '', 'default_branch': 'trunk', 'private': True,
                          'can_push': True}]
    assert store.view(row)['repos'][0]['repo'] == 'octo/hello'

    calls.clear()
    row = await store.update(row, {'repos': [{'repo': 'octo/hello', 'branch': 'release'}, 'octo/docs']})
    assert calls == ['/repos/octo/docs']  # the known one isn't asked about again
    assert row.repos[0]['branch'] == 'release' and row.repos[0]['default_branch'] == 'trunk'
    assert row.repos[1]['can_push'] is False

    with pytest.raises(store.ProjectError) as err:
        await store.update(row, {'repos': ['octo/missing']})
    assert err.value.code == 'repo_not_found'


async def test_private_repo_needs_github(db, monkeypatch):
    from cognitrix.projects import store

    _fake_github(monkeypatch, {'octo/secret': {'full_name': 'octo/secret', 'private': True}}, token='')
    with pytest.raises(store.ProjectError) as err:
        await store.create('u1', {'name': 'X', 'repos': ['octo/secret']})
    assert err.value.code == 'github_not_connected'


async def test_list_github_repos_without_connection(monkeypatch):
    async def token_for(owner):
        return ''

    monkeypatch.setattr(repos, 'token_for', token_for)
    assert await repos.list_github_repos('u1') == {'connected': False, 'repos': []}


# ---------------------------------------------------------------- what turns get

def test_prompt_lists_repos_and_tools():
    from cognitrix.projects.context import TurnProject, prompt_note

    project = TurnProject(id='p1', user_id='u1', name='Site', computer='sandbox',
                          repos=({'repo': 'octo/hello', 'default_branch': 'main', 'private': True},))
    note = prompt_note(project)
    assert 'octo/hello (base branch main, private)' in note
    assert 'Open Project Repo' in note and 'Push Project Repo' in note
    pc = TurnProject(id='p1', user_id='u1', name='Site', computer='pc-1', repos=({'repo': 'octo/hello'},))
    assert 'paired computer' in prompt_note(pc)


def test_sandbox_commands_get_a_hidden_token():
    from cognitrix.common.key_proxy import HiddenValue
    from cognitrix.projects import context

    token = context.set_project(context.TurnProject(id='p1', user_id='u1', name='S', repos=({'repo': 'o/r'},)))
    try:
        with repos._tokens_lock:
            repos._tokens['u1'] = ('ghs_secret', 10**12)
        env = repos.sandbox_env('u1')
        assert isinstance(env['GH_TOKEN'], HiddenValue)
        assert env['GH_TOKEN'].hosts == repos.GITHUB_HOSTS
        assert env['GIT_CONFIG_VALUE_0'] == ''  # other credential helpers reset
        assert 'GH_TOKEN' in env['GIT_CONFIG_VALUE_1']
        assert repos.sandbox_env('someone-else') == {}
    finally:
        context.reset(token)
        repos._tokens.clear()
    assert repos.sandbox_env('u1') == {}  # outside a project


# ---------------------------------------------------------------- real git

def _origin(tmp_path: Path, name: str = 'origin', text: str = 'hello\n') -> Path:
    """A bare repository with one commit on main, standing in for GitHub."""
    seed = tmp_path / f'seed-{name}'
    seed.mkdir()
    run = lambda *a, cwd=seed: subprocess.run(['git', *a], cwd=cwd, check=True, capture_output=True)  # noqa: E731
    run('init', '-q', '-b', 'main')
    (seed / 'README.md').write_text(text)
    run('add', '.')
    run('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'first')
    bare = tmp_path / f'{name}.git'
    subprocess.run(['git', 'clone', '-q', '--bare', str(seed), str(bare)], check=True, capture_output=True)
    return bare


@pytest.mark.skipif(not HAS_GIT, reason='needs git')
def test_host_checkout_worktree_commit_push(tmp_path, monkeypatch):
    bare = _origin(tmp_path)
    monkeypatch.setattr(repos, 'clone_url', lambda repo: str(bare))
    monkeypatch.setattr(repos, 'repos_root', lambda: tmp_path / 'repos')
    entry = {'repo': 'octo/hello', 'default_branch': 'main'}

    one = repos.host_checkout('p1', 'chat-aaaa1111', entry, 'hello', '')
    two = repos.host_checkout('p1', 'chat-bbbb2222', entry, 'hello', '')
    assert one.new and two.new and one.path != two.path
    assert one.branch == 'cognitrix/aaaa1111'
    assert (Path(one.path) / 'README.md').read_text() == 'hello\n'
    assert repos.host_folders('p1', 'chat-aaaa1111') == [Path(one.path)]

    (Path(one.path) / 'new.txt').write_text('x\n')
    assert repos.host_state(one.path)['dirty'] is True
    repos.host_commit_all(one.path, 'Add new file')
    repos.host_push(one.path, one.branch, '')
    heads = subprocess.run(['git', 'branch', '--list'], cwd=bare, capture_output=True, text=True).stdout
    assert 'cognitrix/aaaa1111' in heads
    assert repos.host_subject(one.path) == 'Add new file'

    again = repos.host_checkout('p1', 'chat-aaaa1111', entry, 'hello', '')
    assert not again.new and again.path == one.path

    repos.remove_project('p1')
    assert not (tmp_path / 'repos' / 'p1').exists()


@pytest.mark.skipif(not HAS_GIT, reason='needs git')
def test_a_clone_of_another_repository_is_not_reused(tmp_path, monkeypatch):
    first, second = _origin(tmp_path, 'one', 'one\n'), _origin(tmp_path, 'two', 'two\n')
    monkeypatch.setattr(repos, 'repos_root', lambda: tmp_path / 'repos')
    monkeypatch.setattr(repos, 'clone_url', lambda repo: str(first))
    repos.host_checkout('p1', 'chat-aaaa1111', {'repo': 'one/app', 'default_branch': 'main'}, 'shared', '')
    monkeypatch.setattr(repos, 'clone_url', lambda repo: str(second))
    other = repos.host_checkout('p1', 'chat-bbbb2222', {'repo': 'two/app', 'default_branch': 'main'}, 'shared', '')
    assert (Path(other.path) / 'README.md').read_text() == 'two\n'


@pytest.mark.skipif(not HAS_GIT or not shutil.which('bash'), reason='needs git and bash')
def test_sandbox_script_makes_a_worktree(tmp_path, monkeypatch):
    bare = _origin(tmp_path)
    monkeypatch.setattr(repos, 'clone_url', lambda repo: str(bare))
    root = tmp_path / 'work'
    root.mkdir()
    script, tree, branch = repos.sandbox_script({'repo': 'octo/hello', 'branch': 'main'}, 'hello', 'c-12345678',
                                                str(root))
    first = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert first.returncode == 0, first.stderr
    assert 'COGNITRIX_NEW' in first.stdout
    assert (Path(tree) / 'README.md').exists() and branch == 'cognitrix/12345678'
    second = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert 'COGNITRIX_EXISTING' in second.stdout
    # Two chats opening it at the same moment share the clone without tripping over each other.
    scripts = [repos.sandbox_script({'repo': 'octo/hello', 'branch': 'main'}, 'hello', f'c-0000000{i}', str(root))[0]
               for i in range(3)]
    procs = [subprocess.Popen(['bash', '-c', s], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for s in scripts]
    assert all(p.wait() == 0 for p in procs)


def test_checkouts_are_chat_folders_only_for_their_chat(tmp_path, monkeypatch):
    from cognitrix.common import folders
    from cognitrix.projects import context

    monkeypatch.setattr(repos, 'repos_root', lambda: tmp_path / 'repos')
    mine = tmp_path / 'repos' / 'p1' / repos.chat_key('chat-aaaa1111') / 'hello'
    (mine / '.git').mkdir(parents=True)
    other = tmp_path / 'repos' / 'p1' / repos.chat_key('chat-bbbb2222') / 'hello'
    (other / '.git').mkdir(parents=True)
    token = context.set_project(context.TurnProject(id='p1', user_id='u1', name='S', repos=({'repo': 'o/hello'},)))
    try:
        set_execution_context(ToolExecutionContext(user_id='u1', session_id='chat-aaaa1111',
                                                   folders=(folders.Folder(str(tmp_path), 'write', 'w', True),)))
        roots = [str(f.root) for f in folders.active_folders()]
        assert str(mine) in roots and str(other) not in roots
        with pytest.raises(folders.FolderError):
            folders.validate_folder(str(other))
    finally:
        context.reset(token)
        set_execution_context(ToolExecutionContext())


# ---------------------------------------------------------------- the tools

@pytest.mark.skipif(not HAS_GIT, reason='needs git')
async def test_tools_open_and_push_on_this_computer(tmp_path, monkeypatch):
    from cognitrix.common.process_security import HostProcessMode
    from cognitrix.projects import context
    from cognitrix.tools.project_repos import open_project_repo, push_project_repo

    bare = _origin(tmp_path)
    monkeypatch.setattr(repos, 'clone_url', lambda repo: str(bare))
    monkeypatch.setattr(repos, 'repos_root', lambda: tmp_path / 'repos')

    async def token_for(owner):
        return 'tok'

    opened = []

    async def open_pr(token, repo, head, base, title, body='', draft=False):
        opened.append((repo, head, base, title))
        return {'number': 7, 'html_url': f'https://github.com/{repo}/pull/7'}

    monkeypatch.setattr(repos, 'token_for', token_for)
    monkeypatch.setattr(repos, 'open_pull_request', open_pr)
    project = context.TurnProject(id='p1', user_id='u1', name='S', computer='',
                                  repos=({'repo': 'octo/hello', 'default_branch': 'main', 'can_push': True},))
    token = context.set_project(project)
    set_execution_context(ToolExecutionContext(user_id='u1', session_id='chat-aaaa1111', agent_id='a1',
                                               host_process_mode=HostProcessMode.TRUSTED_LOCAL))
    try:
        out = (await open_project_repo.run(repo='')).outcome
        assert out.status == 'success', out.text
        path = Path(out.text.split(' at ', 1)[1].splitlines()[0])
        (path / 'feature.txt').write_text('y\n')

        refused = (await push_project_repo.run()).outcome
        assert not refused.status == 'success' and refused.error.code == 'commit_message_required'

        # Even after switching the checkout to another branch, only the chat's own branch is pushed.
        subprocess.run(['git', 'checkout', '-q', '-b', 'release'], cwd=path, check=True)
        pushed = (await push_project_repo.run(commit_message='Add feature')).outcome
        assert pushed.status == 'success', pushed.text
        assert 'Opened pull request #7: https://github.com/octo/hello/pull/7' in pushed.text
        assert opened == [('octo/hello', 'cognitrix/aaaa1111', 'main', 'Add feature')]
        heads = subprocess.run(['git', 'branch', '--list'], cwd=bare, capture_output=True, text=True).stdout
        assert 'release' not in heads and 'cognitrix/aaaa1111' in heads
    finally:
        context.reset(token)
        set_execution_context(ToolExecutionContext())


async def test_tools_refuse_outside_projects_and_on_paired_pcs():
    from cognitrix.projects import context
    from cognitrix.tools.project_repos import open_project_repo

    set_execution_context(ToolExecutionContext(user_id='u1', session_id='c1'))
    out = (await open_project_repo.run()).outcome
    assert not out.status == 'success' and out.error.code == 'not_in_project'
    token = context.set_project(context.TurnProject(id='p1', user_id='u1', name='S', computer='pc-1',
                                                    repos=({'repo': 'o/r'},)))
    try:
        out = (await open_project_repo.run()).outcome
        assert not out.status == 'success' and out.error.code == 'paired_pc'
    finally:
        context.reset(token)
        set_execution_context(ToolExecutionContext())


def test_repo_tools_are_low_risk():
    from cognitrix.safety.destructive_ops import DestructiveOpDetector, RiskLevel

    detector = DestructiveOpDetector()
    for name in ('Open Project Repo', 'Push Project Repo'):
        assert detector.analyze(name, {}).risk_level == RiskLevel.LOW

