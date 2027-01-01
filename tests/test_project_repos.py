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
    assert repos.parse_repo('https://github.com/octo/hello?tab=readme-ov-file') == 'octo/hello'
    assert repos.parse_repo('https://github.com/octo/hello#readme') == 'octo/hello'
    assert repos.parse_repo('https://github.com/octo/hello/pulls') == 'octo/hello'
    for bad in ('', 'hello', 'a/b/c', 'https://gitlab.com/a/b', 'octo/..'):
        with pytest.raises(repos.RepoError):
            repos.parse_repo(bad)


def test_branches_and_lists_are_cleaned():
    # As git check-ref-format --branch sees them.
    for good in ('feature/x', 'release+fix', 'v1.2', 'a-b_c', 'feat@x'):
        assert repos.clean_branch(good) == good
    for bad in ('-x', 'a..b', 'a b', 'x.lock', 'a/', '/feature', 'feature/.hidden', 'demo.lock/topic', 'a//b',
                'a.', '@', 'a@{1}', 'a~1', 'a^', 'a:b', 'a?', 'a*', 'a[b', 'a\\b', 'HEAD'):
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
    # owner/name names one repository: another owner's never matches by its short name.
    assert repos.find([{'repo': 'demo/app'}], 'other/app') is None
    assert repos.find([{'repo': 'demo/app'}], 'https://github.com/other/app') is None
    assert repos.find([{'repo': 'demo/app'}], 'app')['repo'] == 'demo/app'


def test_work_keys_are_whole_ids():
    chat = '0b5c1e2a-1234-4abc-9def-00aa11bb22cc'
    assert repos.work_key(chat) == f'c-{chat}'
    assert repos.work_branch(repos.work_key(chat)) == f'cognitrix/c-{chat}'
    # Ids that share their last characters still get their own checkouts.
    assert repos.work_key('aaaa-00aa11bb22cc') != repos.work_key('bbbb-00aa11bb22cc')
    assert repos.work_key(None, 'run-42') == 'r-run-42'
    assert repos.work_key('c1', 'run-42') == 'c-c1'  # a chat's turn works under the chat
    odd = repos.work_key('Chat/With Spaces')
    assert odd.startswith('c-') and len(odd) == 42 and repos.branch_ok(repos.work_branch(odd))
    assert repos.work_key() == ''


# ---------------------------------------------------------------- the project's list

async def test_create_and_update_project_with_repos(db, monkeypatch):
    from cognitrix.projects import store

    github = {
        'octo/hello': {'full_name': 'octo/hello', 'default_branch': 'trunk', 'private': True,
                       'permissions': {'push': True}},
        'octo/docs': {'full_name': 'octo/docs', 'default_branch': 'main', 'private': False,
                      'permissions': {'push': False}},
    }
    calls = _fake_github(monkeypatch, github)
    get = repos._get
    row = await store.create('u1', {'name': 'Site', 'repos': ['https://github.com/octo/hello']})
    assert row.repos == [{'repo': 'octo/hello', 'branch': '', 'default_branch': 'trunk', 'private': True,
                          'can_push': True}]
    assert store.view(row)['repos'][0]['repo'] == 'octo/hello'

    calls.clear()
    row = await store.update(row, {'repos': [{'repo': 'octo/hello', 'branch': 'release'}, 'octo/docs']})
    assert calls == ['/repos/octo/hello', '/repos/octo/docs']  # known ones are checked again too
    assert row.repos[0]['branch'] == 'release' and row.repos[0]['default_branch'] == 'trunk'
    assert row.repos[1]['can_push'] is False

    # What GitHub says now wins: push access was taken away.
    github['octo/hello']['permissions'] = {'push': False}
    row = await store.update(row, {'repos': [{'repo': 'octo/hello', 'branch': 'release'}]})
    assert row.repos[0]['can_push'] is False and row.repos[0]['branch'] == 'release'

    # GitHub out of reach: a repository already on the project keeps what was saved.
    async def down(path, tok, params=None):
        raise OSError('offline')

    monkeypatch.setattr(repos, '_get', down)
    row = await store.update(row, {'repos': [{'repo': 'octo/hello', 'branch': 'dev'}]})
    assert row.repos[0]['default_branch'] == 'trunk' and row.repos[0]['branch'] == 'dev'
    with pytest.raises(store.ProjectError) as err:
        await store.update(row, {'repos': ['octo/hello', 'octo/docs']})
    assert err.value.code == 'github_unreachable'
    monkeypatch.setattr(repos, '_get', get)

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
    assert "GitHub isn't connected" in note and 'signed in' not in note and ' gh ' not in note
    with repos._tokens_lock:
        repos._tokens['u1'] = ('ghs_secret', 10**12)
    try:
        assert 'git is signed in' in prompt_note(project)
    finally:
        repos._tokens.clear()
    pc = TurnProject(id='p1', user_id='u1', name='Site', computer='pc-1', repos=({'repo': 'octo/hello'},))
    assert 'paired computer' in prompt_note(pc)


def test_sandbox_commands_get_a_hidden_token():
    from cognitrix.common.key_proxy import ProxyOnlyValue
    from cognitrix.projects import context

    token = context.set_project(context.TurnProject(id='p1', user_id='u1', name='S', repos=({'repo': 'o/r'},)))
    try:
        with repos._tokens_lock:
            repos._tokens['u1'] = ('ghs_secret', 10**12)
        set_execution_context(ToolExecutionContext(user_id='u1', session_id='c1'))
        env = repos.sandbox_env('u1')
        assert isinstance(env['GH_TOKEN'], ProxyOnlyValue)
        assert env['GH_TOKEN'].hosts == repos.GITHUB_HOSTS
        assert env['GIT_CONFIG_VALUE_0'] == ''  # other credential helpers reset
        assert 'GH_TOKEN' in env['GIT_CONFIG_VALUE_1']
        assert repos.sandbox_env('someone-else') == {}
        # A system job (no person) or an API key's command gets no sign-in.
        set_execution_context(ToolExecutionContext(user_id=None, task_id='t1', run_id='r1'))
        assert repos.sandbox_env('u1') == {}
        set_execution_context(ToolExecutionContext(user_id='u1', session_id='c1', api_key_id='k1'))
        assert repos.sandbox_env('u1') == {}
    finally:
        context.reset(token)
        repos._tokens.clear()
        set_execution_context(ToolExecutionContext())
    assert repos.sandbox_env('u1') == {}  # outside a project


def test_the_github_token_never_reaches_the_sandbox_in_plain_text(monkeypatch):
    from cognitrix.common import key_proxy
    from cognitrix.common.key_proxy import HiddenValue, ProxyOnlyValue
    from cognitrix.common.sandbox_work import SandboxWork, SandboxWorkError
    from cognitrix.computer.sandbox import client

    monkeypatch.setattr(key_proxy, 'hiding_enabled', lambda: False)

    def no_proxy():
        raise RuntimeError('docker is off')

    monkeypatch.setattr(client, 'get_manager', no_proxy)
    work = SandboxWork.__new__(SandboxWork)
    work.user_id, work._box, work.quiet = 'u1', None, False
    # Hiding off: an ordinary key goes in as it is...
    out = work.hide_keys({'API_KEY': HiddenValue('k', ('api.example.com',))})
    assert out['API_KEY'] == 'k' and not isinstance(out['API_KEY'], HiddenValue)
    # ...the GitHub sign-in only through the proxy, so with no proxy, not at all.
    with pytest.raises(SandboxWorkError) as err:
        work.hide_keys({'GH_TOKEN': ProxyOnlyValue('ghs_secret', repos.GITHUB_HOSTS)})
    assert err.value.code == 'key_proxy' and 'ghs_secret' not in err.value.message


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


A, B = repos.work_key('chat-aaaa1111'), repos.work_key('chat-bbbb2222')


def _git_out(*args, cwd) -> str:
    return subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True).stdout


@pytest.mark.skipif(not HAS_GIT, reason='needs git')
def test_host_checkout_worktree_commit_push(tmp_path, monkeypatch):
    bare = _origin(tmp_path)
    monkeypatch.setattr(repos, 'clone_url', lambda repo: str(bare))
    monkeypatch.setattr(repos, 'repos_root', lambda: tmp_path / 'repos')
    entry = {'repo': 'octo/hello', 'default_branch': 'main'}

    one = repos.host_checkout('p1', A, entry, 'hello', '')
    two = repos.host_checkout('p1', B, entry, 'hello', '')
    assert one.new and two.new and one.path != two.path
    assert one.branch == f'cognitrix/{A}' and one.base == 'main'
    assert (Path(one.path) / 'README.md').read_text() == 'hello\n'
    assert repos.host_folders('p1', A) == [Path(one.path)]
    assert repos.host_folders('p1', A, ['other']) == []

    (Path(one.path) / 'new.txt').write_text('x\n')
    assert repos.host_state(one.path)['dirty'] is True
    repos.host_commit_all(one.path, 'Add new file')
    repos.host_push(one.path, 'octo/hello', one.branch, '')
    assert f'cognitrix/{A}' in _git_out('branch', '--list', cwd=bare)
    assert repos.host_subject(one.path) == 'Add new file'

    # The project's base branch changes later: work in progress keeps its own.
    again = repos.host_checkout('p1', A, {**entry, 'branch': 'release'}, 'hello', '')
    assert not again.new and again.path == one.path and again.base == 'main'

    assert repos.unpublished_work('p1') == []  # everything is on the remote
    assert repos.remove_project('p1') == ''
    assert not (tmp_path / 'repos' / 'p1').exists()


@pytest.mark.skipif(not HAS_GIT, reason='needs git')
def test_push_goes_to_the_projects_repository_only(tmp_path, monkeypatch):
    bare, elsewhere = _origin(tmp_path), _origin(tmp_path, 'elsewhere')
    monkeypatch.setattr(repos, 'clone_url', lambda repo: str(bare) if repo == 'octo/hello' else 'nowhere')
    monkeypatch.setattr(repos, 'repos_root', lambda: tmp_path / 'repos')
    one = repos.host_checkout('p1', A, {'repo': 'octo/hello', 'default_branch': 'main'}, 'hello', '')
    tree = Path(one.path)
    (tree / 'f.txt').write_text('f\n')
    repos.host_commit_all(one.path, 'f')

    # origin pointed somewhere else (or a push address set): the push still goes to the project's repository.
    subprocess.run(['git', 'remote', 'set-url', 'origin', str(elsewhere)], cwd=tree, check=True)
    subprocess.run(['git', 'remote', 'set-url', '--push', 'origin', str(elsewhere)], cwd=tree, check=True)
    repos.host_push(one.path, 'octo/hello', one.branch, '')
    assert one.branch in _git_out('branch', '--list', cwd=bare)
    assert one.branch not in _git_out('branch', '--list', cwd=elsewhere)

    # Settings that rewrite addresses are refused, not followed.
    subprocess.run(['git', 'config', f'url.{elsewhere}.pushInsteadOf', str(bare)], cwd=tree, check=True)
    with pytest.raises(repos.RepoError) as err:
        repos.host_push(one.path, 'octo/hello', one.branch, '')
    assert err.value.code == 'push_redirected'


@pytest.mark.skipif(not HAS_GIT, reason='needs git')
def test_a_clone_in_the_way_is_never_deleted(tmp_path, monkeypatch):
    first, second = _origin(tmp_path, 'one', 'one\n'), _origin(tmp_path, 'two', 'two\n')
    monkeypatch.setattr(repos, 'repos_root', lambda: tmp_path / 'repos')
    monkeypatch.setattr(repos, 'clone_url', lambda repo: str(first))
    mine = repos.host_checkout('p1', A, {'repo': 'one/app', 'default_branch': 'main'}, 'shared', '')
    (Path(mine.path) / 'work.txt').write_text('unpushed\n')
    repos.host_commit_all(mine.path, 'local work')
    monkeypatch.setattr(repos, 'clone_url', lambda repo: str(second))
    with pytest.raises(repos.RepoError) as err:
        repos.host_checkout('p1', B, {'repo': 'two/app', 'default_branch': 'main'}, 'shared', '')
    assert err.value.code == 'clone_in_the_way'
    clone = tmp_path / 'repos' / 'p1' / '_clones' / 'shared'
    assert 'local work' in _git_out('log', '--format=%s', mine.branch, cwd=clone)
    # Something that isn't a clone is left alone too.
    (tmp_path / 'repos' / 'p1' / '_clones' / 'odd').mkdir()
    with pytest.raises(repos.RepoError):
        repos.host_checkout('p1', B, {'repo': 'two/app', 'default_branch': 'main'}, 'odd', '')
    assert (tmp_path / 'repos' / 'p1' / '_clones' / 'odd').exists()


@pytest.mark.skipif(not HAS_GIT, reason='needs git')
def test_deleting_a_project_keeps_unpushed_work(tmp_path, monkeypatch):
    bare = _origin(tmp_path)
    monkeypatch.setattr(repos, 'clone_url', lambda repo: str(bare))
    monkeypatch.setattr(repos, 'repos_root', lambda: tmp_path / 'repos')
    one = repos.host_checkout('p1', A, {'repo': 'octo/hello', 'default_branch': 'main'}, 'hello', '')
    (Path(one.path) / 'draft.txt').write_text('not pushed\n')
    repos.host_commit_all(one.path, 'draft')
    assert repos.unpublished_work('p1') == [one.path]
    kept = Path(repos.remove_project('p1'))
    assert not (tmp_path / 'repos' / 'p1').exists()
    moved = kept / A / 'hello'
    assert (moved / 'draft.txt').read_text() == 'not pushed\n'
    assert 'draft' in _git_out('log', '-1', '--format=%s', cwd=moved)  # the moved worktree still works

    # Changes not committed count too.
    two = repos.host_checkout('p2', B, {'repo': 'octo/hello', 'default_branch': 'main'}, 'hello', '')
    (Path(two.path) / 'README.md').write_text('edited\n')
    assert repos.unpublished_work('p2') == [two.path]


@pytest.mark.skipif(not HAS_GIT or not shutil.which('bash'), reason='needs git and bash')
def test_sandbox_script_makes_a_worktree(tmp_path, monkeypatch):
    bare = _origin(tmp_path)
    monkeypatch.setattr(repos, 'clone_url', lambda repo: str(bare))
    root = tmp_path / 'work'
    root.mkdir()
    entry = {'repo': 'octo/hello', 'branch': 'main'}
    script, tree, branch = repos.sandbox_script(entry, 'octo__hello', 'c-12345678', str(root))
    first = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert first.returncode == 0, first.stderr
    assert 'COGNITRIX_NEW' in first.stdout and repos._sandbox_base(first.stdout, entry) == 'main'
    assert (Path(tree) / 'README.md').exists() and branch == 'cognitrix/c-12345678'
    assert tree == f'{root}/repos/c-12345678/octo__hello'  # never next to (or inside) the clones
    second_script = repos.sandbox_script({**entry, 'branch': 'release'}, 'octo__hello', 'c-12345678', str(root))[0]
    second = subprocess.run(['bash', '-c', second_script], capture_output=True, text=True)
    assert 'COGNITRIX_EXISTING' in second.stdout
    assert repos._sandbox_base(second.stdout, entry) == 'main'  # the base it was made from
    # Two chats opening it at the same moment share the clone without tripping over each other.
    scripts = [repos.sandbox_script(entry, 'octo__hello', f'c-0000000{i}', str(root))[0] for i in range(3)]
    procs = [subprocess.Popen(['bash', '-c', s], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for s in scripts]
    assert all(p.wait() == 0 for p in procs)

    # A clone of something else in the way: an error, and the clone stays.
    other = _origin(tmp_path, 'other')
    monkeypatch.setattr(repos, 'clone_url', lambda repo: str(other))
    script = repos.sandbox_script(entry, 'octo__hello', 'c-99999999', str(root))[0]
    refused = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert refused.returncode == 3 and 'left as it is' in refused.stderr
    assert (root / 'repos' / '_clones' / 'octo__hello' / '.git').is_dir()


@pytest.mark.skipif(not HAS_GIT or not shutil.which('bash'), reason='needs git and bash')
def test_sandbox_push_goes_to_the_projects_repository(tmp_path, monkeypatch):
    bare, elsewhere = _origin(tmp_path), _origin(tmp_path, 'elsewhere')
    monkeypatch.setattr(repos, 'clone_url', lambda repo: str(bare))
    root = tmp_path / 'work'
    root.mkdir()
    script, tree, branch = repos.sandbox_script({'repo': 'octo/hello'}, 'octo__hello', 'r-run1', str(root))
    subprocess.run(['bash', '-c', script], check=True, capture_output=True)
    subprocess.run(['git', 'remote', 'set-url', 'origin', str(elsewhere)], cwd=tree, check=True)

    class Box:
        def run(self, command, cwd, timeout, background, env=None, label=None):
            done = subprocess.run(['bash', '-c', command], cwd=cwd, capture_output=True, text=True,
                                  env={**__import__('os').environ, **{k: str(v) for k, v in (env or {}).items()}})
            return {'output': done.stdout + done.stderr, 'exit_code': done.returncode}

    (Path(tree) / 'n.txt').write_text('n\n')
    repos.sandbox_push(Box(), tree, 'octo/hello', branch, '', 'Add n')
    assert branch in _git_out('branch', '--list', cwd=bare)
    assert branch not in _git_out('branch', '--list', cwd=elsewhere)
    subprocess.run(['git', 'config', f'url.{elsewhere}.insteadOf', str(bare)], cwd=tree, check=True)
    with pytest.raises(repos.RepoError) as err:
        repos.sandbox_push(Box(), tree, 'octo/hello', branch, '')
    assert err.value.code == 'push_redirected'


def test_checkouts_are_chat_folders_only_for_their_chat(tmp_path, monkeypatch):
    from cognitrix.common import folders
    from cognitrix.projects import context

    monkeypatch.setattr(repos, 'repos_root', lambda: tmp_path / 'repos')
    mine = tmp_path / 'repos' / 'p1' / A / 'o__hello'
    (mine / '.git').mkdir(parents=True)
    gone = tmp_path / 'repos' / 'p1' / A / 'o__removed'  # a repository taken off the project
    (gone / '.git').mkdir(parents=True)
    other = tmp_path / 'repos' / 'p1' / B / 'o__hello'
    (other / '.git').mkdir(parents=True)
    run = tmp_path / 'repos' / 'p1' / repos.work_key(None, 'run-1') / 'o__hello'
    (run / '.git').mkdir(parents=True)
    token = context.set_project(context.TurnProject(id='p1', user_id='u1', name='S', repos=({'repo': 'o/hello'},)))
    here = (folders.Folder(str(tmp_path), 'write', 'w', True),)
    try:
        set_execution_context(ToolExecutionContext(user_id='u1', session_id='chat-aaaa1111', folders=here))
        roots = [str(f.root) for f in folders.active_folders()]
        assert str(mine) in roots and str(other) not in roots and str(gone) not in roots
        with pytest.raises(folders.FolderError):
            folders.validate_folder(str(other))
        # A task run (no chat) gets its run's checkout.
        set_execution_context(ToolExecutionContext(user_id='u1', task_id='t1', run_id='run-1', folders=here))
        roots = [str(f.root) for f in folders.active_folders()]
        assert str(run) in roots and str(mine) not in roots
        # Someone else's turn (or a system job) gets none.
        set_execution_context(ToolExecutionContext(user_id=None, task_id='t1', run_id='run-1', folders=here))
        assert str(run) not in [str(f.root) for f in folders.active_folders()]
    finally:
        context.reset(token)
        set_execution_context(ToolExecutionContext())


# ---------------------------------------------------------------- the tools

def _tool_setup(tmp_path, monkeypatch, bare):
    monkeypatch.setattr(repos, 'clone_url', lambda repo: str(bare))
    monkeypatch.setattr(repos, 'repos_root', lambda: tmp_path / 'repos')

    async def token_for(owner):
        return 'tok' if owner == 'u1' else ''

    opened = []

    async def open_pr(token, repo, head, base, title, body='', draft=False):
        opened.append((repo, head, base, title))
        return {'number': 7, 'html_url': f'https://github.com/{repo}/pull/7'}

    monkeypatch.setattr(repos, 'token_for', token_for)
    monkeypatch.setattr(repos, 'open_pull_request', open_pr)
    return opened


@pytest.mark.skipif(not HAS_GIT, reason='needs git')
async def test_tools_open_and_push_on_this_computer(tmp_path, monkeypatch):
    from cognitrix.common.process_security import HostProcessMode
    from cognitrix.projects import context
    from cognitrix.tools.project_repos import open_project_repo, push_project_repo

    bare = _origin(tmp_path)
    opened = _tool_setup(tmp_path, monkeypatch, bare)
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

        # The project's base branch changes meanwhile: the pull request still goes into the one it was made from.
        context.reset(token)
        token = context.set_project(context.TurnProject(
            id='p1', user_id='u1', name='S', computer='',
            repos=({'repo': 'octo/hello', 'branch': 'release', 'default_branch': 'main', 'can_push': True},)))
        # Even after switching the checkout to another branch, only the chat's own branch is pushed.
        subprocess.run(['git', 'checkout', '-q', '-b', 'release'], cwd=path, check=True)
        pushed = (await push_project_repo.run(commit_message='Add feature')).outcome
        assert pushed.status == 'success', pushed.text
        assert 'Opened pull request #7: https://github.com/octo/hello/pull/7' in pushed.text
        assert opened == [('octo/hello', f'cognitrix/{A}', 'main', 'Add feature')]
        heads = _git_out('branch', '--list', cwd=bare)
        assert 'release' not in heads and f'cognitrix/{A}' in heads

        # Without the right to run programs on this computer, neither tool runs git here.
        set_execution_context(ToolExecutionContext(user_id='u1', session_id='chat-aaaa1111', agent_id='a1',
                                                   host_process_mode=HostProcessMode.DENY))
        for tool in (open_project_repo, push_project_repo):
            denied = (await tool.run(commit_message='x')).outcome if tool is push_project_repo \
                else (await tool.run()).outcome
            assert denied.status != 'success' and denied.error.code == 'not_allowed'
    finally:
        context.reset(token)
        set_execution_context(ToolExecutionContext())


@pytest.mark.skipif(not HAS_GIT, reason='needs git')
async def test_task_runs_work_under_their_run(tmp_path, monkeypatch):
    from cognitrix.common.process_security import HostProcessMode
    from cognitrix.projects import context
    from cognitrix.tools.project_repos import open_project_repo, push_project_repo

    bare = _origin(tmp_path)
    opened = _tool_setup(tmp_path, monkeypatch, bare)
    token = context.set_project(context.TurnProject(id='p1', user_id='u1', name='S', computer='',
                                                    repos=({'repo': 'octo/hello', 'default_branch': 'main'},)))
    try:
        # Two steps of the same run share one checkout.
        for step in ('step-1', 'step-2'):
            set_execution_context(ToolExecutionContext(user_id='u1', task_id='t1', run_id='run-9', agent_id=step,
                                                       host_process_mode=HostProcessMode.TRUSTED_LOCAL))
            out = (await open_project_repo.run()).outcome
            assert out.status == 'success', out.text
            assert f"{repos.work_key(None, 'run-9')}" in out.text
        pushed = (await push_project_repo.run(title='Run work')).outcome
        assert pushed.status == 'success', pushed.text
        assert opened[-1][1] == 'cognitrix/r-run-9'

        # A scheduler/system run (no person) can't use the owner's GitHub sign-in.
        set_execution_context(ToolExecutionContext(user_id=None, task_id='t1', run_id='run-10',
                                                   host_process_mode=HostProcessMode.TRUSTED_LOCAL))
        out = (await open_project_repo.run()).outcome
        assert out.status != 'success' and out.error.code == 'not_allowed'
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
        out = (await open_project_repo.run(repo='other/r')).outcome
        assert out.error.code == 'repo_not_found'
    finally:
        context.reset(token)
        set_execution_context(ToolExecutionContext())


async def test_existing_pull_request_must_match_head_and_base(monkeypatch):
    import httpx

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == 'POST':
            return httpx.Response(422, json={'message': 'Validation Failed',
                                             'errors': [{'message': 'A pull request already exists'}]})
        seen.update(dict(request.url.params))
        return httpx.Response(200, json=answers.pop(0))

    answers = [
        [{'number': 1, 'html_url': 'u1', 'head': {'ref': 'cognitrix/c-x', 'repo': {'full_name': 'octo/hello'}},
          'base': {'ref': 'main'}}],
        [{'number': 2, 'html_url': 'u2', 'head': {'ref': 'cognitrix/c-x', 'repo': {'full_name': 'octo/hello'}},
          'base': {'ref': 'develop'}}],
    ]
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    pr = await repos.open_pull_request('tok', 'octo/hello', 'cognitrix/c-x', 'main', 'T')
    assert pr['number'] == 1 and pr['existing'] is True
    assert seen['base'] == 'main' and seen['head'] == 'octo:cognitrix/c-x'
    with pytest.raises(repos.RepoError):  # only one into another base: not ours
        await repos.open_pull_request('tok', 'octo/hello', 'cognitrix/c-x', 'main', 'T')


def test_repo_tools_are_low_risk_and_adding_repos_asks():
    from cognitrix.safety.destructive_ops import DestructiveOpDetector, RiskLevel

    detector = DestructiveOpDetector()
    for name in ('Open Project Repo', 'Push Project Repo'):
        assert detector.analyze(name, {}).risk_level == RiskLevel.LOW
    set_execution_context(ToolExecutionContext(user_id='u1', session_id='c1'))
    assert detector.analyze('update_project', {'project': 'S', 'name': 'New'}).risk_level == RiskLevel.LOW
    for name, params in (('update_project', {'project': 'S', 'add_repos': ['octo/hello']}),
                         ('create_project', {'name': 'S', 'repos': ['octo/hello@dev']})):
        risk = detector.analyze(name, params)
        assert risk.risk_level == RiskLevel.MEDIUM and 'octo/hello' in risk.details
    set_execution_context(ToolExecutionContext())


def test_host_env_strips_pyinstaller_vars_when_frozen(monkeypatch):
    import sys

    monkeypatch.setenv('LD_LIBRARY_PATH', '/opt/cognitrix-engine/_internal')
    monkeypatch.setenv('LD_LIBRARY_PATH_ORIG', '/usr/lib/host')
    monkeypatch.setenv('DYLD_LIBRARY_PATH', '/opt/cognitrix-engine/_internal')
    monkeypatch.delenv('DYLD_LIBRARY_PATH_ORIG', raising=False)
    monkeypatch.setenv('_MEIPASS2', '/tmp/_MEI123')
    monkeypatch.setenv('_PYI_LINUX_PROCESS_NAME', 'cognitrix-engine')
    monkeypatch.setenv('_PYI_PARENT_PROCESS_LEVEL', '1')
    monkeypatch.setenv('TCL_LIBRARY', '/opt/cognitrix-engine/_internal/tcl')
    monkeypatch.setenv('TK_LIBRARY', '/opt/cognitrix-engine/_internal/tk')

    monkeypatch.setattr(sys, 'frozen', False, raising=False)
    unfrozen = repos._host_env('')
    assert unfrozen['LD_LIBRARY_PATH'] == '/opt/cognitrix-engine/_internal'
    assert unfrozen['_PYI_LINUX_PROCESS_NAME'] == 'cognitrix-engine'

    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    frozen = repos._host_env('tok')
    assert frozen['LD_LIBRARY_PATH'] == '/usr/lib/host'
    assert 'LD_LIBRARY_PATH_ORIG' not in frozen
    assert 'DYLD_LIBRARY_PATH' not in frozen
    for key in ('_MEIPASS2', '_PYI_LINUX_PROCESS_NAME', '_PYI_PARENT_PROCESS_LEVEL', 'TCL_LIBRARY', 'TK_LIBRARY'):
        assert key not in frozen
    assert frozen['GIT_TERMINAL_PROMPT'] == '0'
    assert frozen['GIT_CONFIG_COUNT'] == '1'

    monkeypatch.delenv('LD_LIBRARY_PATH_ORIG')
    assert 'LD_LIBRARY_PATH' not in repos._host_env('')
