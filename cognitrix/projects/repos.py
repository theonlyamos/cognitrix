"""GitHub repositories connected to a project.

A project lists repositories (``Project.repos``: ``{repo: 'owner/name',
branch, default_branch, private, can_push}``). Agents in its chats and tasks
work on them where their code runs, with the person's GitHub connection
(Settings > Connected apps) as the sign-in:

- In the sandbox (the default for projects): Open Project Repo clones the
  repository into the sandbox work folder, and every command a project turn
  runs there gets ``GH_TOKEN`` / ``GITHUB_TOKEN`` and a git credential helper,
  so ``git push`` and ``gh pr create`` just work. The token reaches the
  container only as a placeholder the key proxy fills in for GitHub's own
  sites (common/key_proxy.py).
- On this computer: the app clones it into the data folder with the token
  (never in an agent's command), and the chat's checkout becomes one of the
  turn's folders (common/folders.active_folders). Push Project Repo pushes
  with the token and can open the pull request.
- On a paired PC: agents clone it there with Bash and the PC's own git
  sign-in.

Every chat gets its own git worktree on its own branch (``cognitrix/<chat>``)
made from the latest base branch, so agents working in parallel chats never
edit the same files. The clone itself is shared by the project's chats.
"""
from __future__ import annotations

import base64
import logging
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger('cognitrix.projects')

MAX_REPOS = 10
API = 'https://api.github.com'
GITHUB_HOSTS = ('github.com', 'api.github.com', 'uploads.github.com', '*.githubusercontent.com')
"""Where the GitHub token may be sent from the sandbox."""
BRANCH_PREFIX = 'cognitrix/'
CLONE_TIMEOUT = 900
GIT_TIMEOUT = 300

_REPO = re.compile(r'^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$')
_URL = re.compile(r'^(?:https?://)?(?:www\.)?github\.com[/:]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?'
                  r'(?:(?:tree|blob)/[^?#]*)?(?:[?#].*)?$', re.IGNORECASE)
_SSH = re.compile(r'^git@github\.com:([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?$', re.IGNORECASE)
_BRANCH = re.compile(r'^(?!-)(?!.*\.\.)(?!.*//)[A-Za-z0-9._/-]{1,200}(?<![./])$')


class RepoError(ValueError):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# ---------------------------------------------------------------- names

def parse_repo(value: Any) -> str:
    """'owner/name' from 'owner/name', a github.com link or a git@ address."""
    text = str(value or '').strip()
    if not text:
        raise RepoError('repo_required', 'Name the repository as owner/name or paste its GitHub link.')
    for pattern in (_SSH, _URL):
        found = pattern.match(text)
        if found:
            text = f'{found.group(1)}/{found.group(2)}'
            break
    if text.endswith('.git'):
        text = text[:-4]
    if not _REPO.match(text) or text.split('/')[1] in ('.', '..'):
        raise RepoError('bad_repo', f"'{value}' isn't a GitHub repository. Use owner/name, like octocat/hello-world.")
    return text


def clean_branch(value: Any) -> str:
    text = str(value or '').strip()
    if text and (not _BRANCH.match(text) or text.endswith('.lock') or '@{' in text):
        raise RepoError('bad_branch', f"'{text}' isn't a branch name git accepts.")
    return text


def clean_repos(value: Any) -> list[dict[str, Any]]:
    """The submitted list, names checked and duplicates dropped (no network)."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in value or []:
        data = item if isinstance(item, dict) else {'repo': item}
        repo = parse_repo(data.get('repo') or data.get('full_name') or data.get('url'))
        if repo.lower() in seen:
            continue
        seen.add(repo.lower())
        out.append({
            'repo': repo,
            'branch': clean_branch(data.get('branch')),
            'default_branch': str(data.get('default_branch') or ''),
            'private': bool(data.get('private', False)),
            'can_push': bool(data.get('can_push', True)),
        })
    if len(out) > MAX_REPOS:
        raise RepoError('too_many_repos', f'A project can have at most {MAX_REPOS} repositories.')
    return out


def base_branch(entry: dict[str, Any]) -> str:
    return str(entry.get('branch') or entry.get('default_branch') or 'main')


def folder_name(repo: str) -> str:
    """A folder name for one repository from its full name, unique for every
    repository: owner__name (GitHub owners can't contain '_'), lowercased
    since GitHub names ignore case."""
    owner, _, name = str(repo).partition('/')
    return f'{owner}__{name}'.lower()


def folder_names(repos: Any) -> dict[str, str]:
    """A folder name per repository (folder_name)."""
    names = [str(r.get('repo') if isinstance(r, dict) else r) for r in repos or []]
    return {repo: folder_name(repo) for repo in names}


def chat_key(session_id: Any) -> str:
    safe = re.sub(r'[^A-Za-z0-9]', '', str(session_id or ''))
    return (safe[-8:] or 'task').lower()


def work_branch(session_id: Any) -> str:
    return f'{BRANCH_PREFIX}{chat_key(session_id)}'


def find(repos: Any, ref: Any) -> dict[str, Any] | None:
    """The project's repository named by ``ref`` (owner/name, name or link); the only one when ref is empty."""
    items = [r for r in repos or [] if isinstance(r, dict) and r.get('repo')]
    text = str(ref or '').strip()
    if not text:
        return items[0] if len(items) == 1 else None
    try:
        full = parse_repo(text).lower()
    except RepoError:
        full = ''
    for item in items:
        if str(item['repo']).lower() == full:
            return item
    short = text.lower().rstrip('/').split('/')[-1]
    matches = [i for i in items if str(i['repo']).split('/')[-1].lower() == short]
    return matches[0] if len(matches) == 1 else None


# ---------------------------------------------------------------- the person's GitHub sign-in

async def connection(owner: Any) -> Any | None:
    from cognitrix.tasks import pr_watch

    return await pr_watch.github_connection(str(owner or '') or None)


async def token_for(owner: Any) -> str:
    """A GitHub token for the person: their GitHub connection, else (desktop
    only, where Settings are the person's own) the GitHub token in Settings."""
    row = await connection(owner)
    if row is not None:
        from cognitrix.tasks import pr_watch

        try:
            return await pr_watch.connection_token(row)
        except Exception:
            logger.info('GitHub connection needs signing in again', exc_info=True)
    if os.environ.get('COGNITRIX_DESKTOP') == '1':
        try:
            from cognitrix.config import settings

            return settings.github_token or ''
        except Exception:
            return ''
    return ''


_tokens: dict[str, tuple[str, float]] = {}
_tokens_lock = threading.Lock()
TOKEN_TTL = 20 * 60


async def prime_token(owner: Any) -> str:
    """Look the token up once for a turn, so commands in the sandbox can use it
    without a trip back to the event loop."""
    token = await token_for(owner)
    with _tokens_lock:
        _tokens[str(owner)] = (token, time.monotonic() + TOKEN_TTL)
    return token


def cached_token(owner: Any) -> str:
    with _tokens_lock:
        token, until = _tokens.get(str(owner), ('', 0.0))
    return token if until > time.monotonic() else ''


async def _get(path: str, token: str, params: dict[str, Any] | None = None) -> Any:
    import httpx

    headers = {'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28',
               'User-Agent': 'cognitrix'}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    async with httpx.AsyncClient(timeout=20) as client:
        return await client.get(f'{API}{path}', headers=headers, params=params)


async def verify(owner: Any, repos: list[dict[str, Any]], known: list[dict[str, Any]] | None = None
                 ) -> list[dict[str, Any]]:
    """Check each repository with GitHub and fill in its default branch, whether
    it's private and whether the person can push. Repositories already on the
    project (``known``) with the same name aren't asked about again."""
    if not repos:
        return []
    old = {str(r.get('repo')).lower(): r for r in known or [] if isinstance(r, dict)}
    token = ''
    looked_up = False
    out: list[dict[str, Any]] = []
    for entry in repos:
        previous = old.get(entry['repo'].lower())
        if previous and previous.get('default_branch'):
            out.append({**previous, 'branch': entry.get('branch', previous.get('branch', ''))})
            continue
        if not looked_up:
            token, looked_up = await token_for(owner), True
        try:
            response = await _get(f"/repos/{entry['repo']}", token)
        except Exception as exc:
            raise RepoError('github_unreachable', f"Couldn't reach GitHub to check {entry['repo']} ({exc}).",
                            502) from None
        if response.status_code in (403, 429) and response.headers.get('x-ratelimit-remaining') == '0':
            raise RepoError('github_rate_limited', "GitHub's limit on requests ran out for now"
                            + ('' if token else ' (it is low without a sign-in: connect GitHub in Settings > '
                               'Connected apps)') + '. Try again in a few minutes.', 429)
        if response.status_code in (401, 403, 404):
            if not token:
                raise RepoError('github_not_connected', f"{entry['repo']} isn't a public repository. Connect "
                                'GitHub in Settings > Connected apps so agents can use private ones.')
            raise RepoError('repo_not_found', f"GitHub says {entry['repo']} doesn't exist or your GitHub account "
                            "can't see it.")
        if response.status_code >= 400:
            raise RepoError('github_error', f"GitHub answered {response.status_code} for {entry['repo']}.", 502)
        data = response.json()
        perms = data.get('permissions') or {}
        out.append({
            **entry,
            'repo': str(data.get('full_name') or entry['repo']),
            'default_branch': str(data.get('default_branch') or 'main'),
            'private': bool(data.get('private')),
            'can_push': bool(perms.get('push')) if token else False,
        })
    return out


async def list_github_repos(owner: Any, query: str = '') -> dict[str, Any]:
    """The person's repositories on GitHub, recently pushed first, for the picker."""
    token = await token_for(owner)
    if not token:
        return {'connected': False, 'repos': []}
    params: dict[str, Any] = {'per_page': 100, 'sort': 'pushed',
                              'affiliation': 'owner,collaborator,organization_member'}
    try:
        response = await _get('/user/repos', token, params)
    except Exception as exc:
        raise RepoError('github_unreachable', f"Couldn't reach GitHub ({exc}).", 502) from None
    if response.status_code >= 400:
        raise RepoError('github_error', f'GitHub answered {response.status_code}. Try connecting GitHub again.', 502)
    needle = str(query or '').strip().lower()
    repos = [{
        'repo': str(r.get('full_name') or ''), 'description': str(r.get('description') or '')[:200],
        'default_branch': str(r.get('default_branch') or 'main'), 'private': bool(r.get('private')),
        'can_push': bool((r.get('permissions') or {}).get('push')), 'pushed_at': str(r.get('pushed_at') or ''),
    } for r in response.json() or [] if isinstance(r, dict) and r.get('full_name')]
    if needle:
        repos = [r for r in repos if needle in r['repo'].lower() or needle in r['description'].lower()]
    return {'connected': True, 'repos': repos}


# ---------------------------------------------------------------- git with the token

def clone_url(repo: str) -> str:
    return f'https://github.com/{repo}.git'


def credential_env(token: Any) -> dict[str, Any]:
    """Variables that make git and gh sign in to GitHub with ``token`` without
    it being written anywhere: GH_TOKEN/GITHUB_TOKEN and a credential helper
    that reads GH_TOKEN. ``token`` may be a key-proxy placeholder value."""
    if not token:
        return {}
    helper = ('!f() { test "$1" = get || exit 0; echo username=x-access-token; '
              'echo "password=$GH_TOKEN"; }; f')
    return {
        'GH_TOKEN': token, 'GITHUB_TOKEN': token,
        'GIT_TERMINAL_PROMPT': '0',
        'GIT_CONFIG_COUNT': '2',
        'GIT_CONFIG_KEY_0': 'credential.https://github.com.helper', 'GIT_CONFIG_VALUE_0': '',
        'GIT_CONFIG_KEY_1': 'credential.https://github.com.helper', 'GIT_CONFIG_VALUE_1': helper,
    }


def sandbox_env(owner: Any) -> dict[str, Any]:
    """What every sandbox command in a project turn with repositories gets: the
    person's GitHub token, hidden behind the key proxy for GitHub's sites."""
    from cognitrix.projects.context import get as turn_project

    project = turn_project()
    if project is None or not project.repos:
        return {}
    token = cached_token(owner)
    if not token:
        return {}
    from cognitrix.common.key_proxy import HiddenValue

    return credential_env(HiddenValue(token, GITHUB_HOSTS, 'GITHUB_TOKEN'))


def _host_env(token: str) -> dict[str, str]:
    """git on this computer: the token goes in a header for github.com only, as
    variables of the one git process (never in its arguments or .git/config)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_CONFIG_')}
    env.update({'GIT_TERMINAL_PROMPT': '0', 'GIT_ASKPASS': '', 'SSH_ASKPASS': ''})
    if token:
        basic = base64.b64encode(f'x-access-token:{token}'.encode()).decode()
        env.update({'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'http.https://github.com/.extraheader',
                    'GIT_CONFIG_VALUE_0': f'AUTHORIZATION: basic {basic}'})
    return env


def _hide(text: str, token: str) -> str:
    if token:
        text = text.replace(token, '***')
        text = text.replace(base64.b64encode(f'x-access-token:{token}'.encode()).decode(), '***')
    return text


def _git(args: list[str], cwd: Path | None, token: str, timeout: int = GIT_TIMEOUT) -> subprocess.CompletedProcess:
    git = shutil.which('git')
    if not git:
        raise RepoError('no_git', "git isn't installed on this computer, so repositories can't be cloned here.")
    try:
        done = subprocess.run([git, *args], cwd=str(cwd) if cwd else None, env=_host_env(token),
                              capture_output=True, text=True, timeout=timeout, encoding='utf-8', errors='replace')
    except subprocess.TimeoutExpired:
        raise RepoError('git_timeout', f"git {args[0]} took longer than {timeout // 60} minutes and was stopped.") \
            from None
    return done


def _check(done: subprocess.CompletedProcess, what: str, token: str) -> str:
    if done.returncode != 0:
        detail = _hide((done.stderr or done.stdout or '').strip(), token)[-1500:]
        raise RepoError('git_failed', f'{what} failed: {detail or f"exit code {done.returncode}"}')
    return _hide((done.stdout or '').strip(), token)


# ---------------------------------------------------------------- checkouts on this computer

def repos_root() -> Path:
    """Where project repositories are cloned on this computer (in the data folder)."""
    from cognitrix.config import settings

    return (Path(settings.workdir) / 'repos').resolve()


def project_root(project_id: Any) -> Path:
    safe = re.sub(r'[^A-Za-z0-9_-]', '_', str(project_id or ''))[:80] or 'none'
    return repos_root() / safe


@dataclass
class Checkout:
    repo: str
    path: str
    branch: str
    base: str
    where: str  # 'sandbox' or 'computer'
    status: str = ''
    new: bool = False


_host_locks: dict[str, threading.Lock] = {}


def host_checkout(project_id: Any, session_id: Any, entry: dict[str, Any], folder: str, token: str) -> Checkout:
    """This chat's worktree of the repository on this computer, made on first use."""
    root = project_root(project_id)
    clone = root / '_clones' / folder
    tree = root / chat_key(session_id) / folder
    branch, base = work_branch(session_id), base_branch(entry)
    url = clone_url(entry['repo'])
    with _host_locks.setdefault(str(clone), threading.Lock()):
        if (clone / '.git').exists() and not _same_origin(clone, url, token):
            shutil.rmtree(clone, ignore_errors=True)  # not this repository's clone: start again
        if not (clone / '.git').exists():
            clone.parent.mkdir(parents=True, exist_ok=True)
            if clone.exists():
                shutil.rmtree(clone, ignore_errors=True)
            _check(_git(['clone', '--no-checkout', '--filter=blob:none', url, str(clone)], None, token,
                        CLONE_TIMEOUT), f"Cloning {entry['repo']}", token)
        if (tree / '.git').exists():
            status = _check(_git(['status', '--short', '--branch'], tree, token), 'git status', token)
            current = _check(_git(['rev-parse', '--abbrev-ref', 'HEAD'], tree, token), 'git rev-parse', token)
            return Checkout(entry['repo'], str(tree), current or branch, base, 'computer', status)
        _check(_git(['fetch', '--prune', 'origin'], clone, token, CLONE_TIMEOUT), f"Fetching {entry['repo']}", token)
        _git(['worktree', 'prune'], clone, token)
        start = f'origin/{base}'
        if _git(['rev-parse', '--verify', '--quiet', f'refs/remotes/origin/{branch}'], clone, token).returncode == 0:
            start = f'origin/{branch}'  # this chat pushed its branch before: carry on from it
        tree.parent.mkdir(parents=True, exist_ok=True)
        _check(_git(['worktree', 'add', '-B', branch, str(tree), start], clone, token),
               f'Making the worktree for {entry["repo"]}', token)
        _git(['branch', f'--set-upstream-to=origin/{branch}', branch], tree, token)
    return Checkout(entry['repo'], str(tree), branch, base, 'computer', '', new=True)


def _same_origin(clone: Path, url: str, token: str) -> bool:
    found = _git(['remote', 'get-url', 'origin'], clone, token)
    return found.returncode == 0 and found.stdout.strip().rstrip('/').lower() == url.rstrip('/').lower()


def host_folders(project_id: Any, session_id: Any) -> list[Path]:
    """The chat's repository worktrees on this computer that exist now."""
    if not project_id or not session_id:
        return []
    folder = project_root(project_id) / chat_key(session_id)
    try:
        return sorted(p for p in folder.iterdir() if (p / '.git').exists())
    except OSError:
        return []


def host_push(path: str, branch: str, token: str) -> str:
    tree = Path(path)
    out = _git(['push', '--set-upstream', 'origin', f'HEAD:refs/heads/{branch}'], tree, token, CLONE_TIMEOUT)
    _check(out, 'git push', token)
    return _hide((out.stderr or out.stdout or '').strip(), token)


def host_state(path: str, token: str = '') -> dict[str, Any]:
    tree = Path(path)
    branch = _check(_git(['rev-parse', '--abbrev-ref', 'HEAD'], tree, token), 'git rev-parse', token)
    dirty = _check(_git(['status', '--porcelain'], tree, token), 'git status', token)
    ahead = _git(['rev-list', '--count', '@{upstream}..HEAD'], tree, token)
    return {'branch': branch, 'dirty': bool(dirty.strip()), 'ahead': (ahead.stdout or '').strip()}


def host_subject(path: str, token: str = '') -> str:
    return (_git(['log', '-1', '--format=%s'], Path(path), token).stdout or '').strip()


def host_commit_all(path: str, message: str, token: str = '') -> str:
    tree = Path(path)
    _check(_git(['add', '-A'], tree, token), 'git add', token)
    env_name = ['-c', 'user.name=Cognitrix agent', '-c', 'user.email=agent@cognitrix.local']
    has_name = _git(['config', 'user.name'], tree, token).returncode == 0
    args = (['commit', '-m', message] if has_name else [*env_name, 'commit', '-m', message])
    return _check(_git(args, tree, token), 'git commit', token)


def remove_project(project_id: Any) -> None:
    """Remove a deleted project's clones and worktrees on this computer."""
    if not project_id:
        return
    shutil.rmtree(project_root(project_id), ignore_errors=True)


# ---------------------------------------------------------------- checkouts in the sandbox

def sandbox_script(entry: dict[str, Any], folder: str, session_id: Any, root: str) -> tuple[str, str, str]:
    """The shell script that makes (or reports) this chat's worktree in the
    sandbox, and the worktree's path and branch."""
    clone = f'{root}/repos/{folder}'
    tree = f'{root}/repos/{folder}--{chat_key(session_id)}'
    branch, base = work_branch(session_id), base_branch(entry)
    url = clone_url(entry['repo'])
    q = shlex.quote
    script = '\n'.join([
        'set -e',
        f'mkdir -p {q(root + "/repos")}',
        # One at a time per repository: the project's chats share this clone.
        f'exec 9>{q(f"{root}/repos/.{folder}.lock")}',
        'if command -v flock >/dev/null 2>&1; then flock -w 900 9 || true; fi',
        f'if [ -d {q(tree + "/.git")} ] || [ -f {q(tree + "/.git")} ]; then',
        f'  cd {q(tree)}; echo "COGNITRIX_EXISTING"; git status --short --branch; exit 0',
        'fi',
        f'if [ -d {q(clone + "/.git")} ] && [ "$(git -C {q(clone)} remote get-url origin 2>/dev/null)" != {q(url)} ]; '
        f'then rm -rf {q(clone)}; fi',
        f'if [ ! -d {q(clone + "/.git")} ]; then',
        f'  rm -rf {q(clone)}',
        f'  git clone --no-checkout --filter=blob:none {q(url)} {q(clone)}',
        'fi',
        f'cd {q(clone)}',
        'git fetch --prune origin',
        'git worktree prune || true',
        f'start={q("origin/" + base)}',
        f'if git rev-parse --verify --quiet {q("refs/remotes/origin/" + branch)} >/dev/null; then '
        f'start={q("origin/" + branch)}; fi',
        f'git worktree add -B {q(branch)} {q(tree)} "$start"',
        f'cd {q(tree)}',
        f'git branch --set-upstream-to={q("origin/" + branch)} {q(branch)} >/dev/null 2>&1 || true',
        'echo "COGNITRIX_NEW"',
    ])
    return script, tree, branch


def sandbox_checkout(ws: Any, entry: dict[str, Any], folder: str, session_id: Any, token: str) -> Checkout:
    from cognitrix.common.key_proxy import HiddenValue

    script, tree, branch = sandbox_script(entry, folder, session_id, ws.root)
    env = credential_env(HiddenValue(token, GITHUB_HOSTS, 'GITHUB_TOKEN')) if token else {'GIT_TERMINAL_PROMPT': '0'}
    out = ws.run(script, ws.root, CLONE_TIMEOUT, False, env=env, label=f"Open {entry['repo']}")
    text = str(out.get('output') or '')
    if out.get('exit_code') or out.get('killed'):
        raise RepoError('git_failed', f"Getting {entry['repo']} in the sandbox failed: {text.strip()[-1500:]}")
    existing = 'COGNITRIX_EXISTING' in text
    status = text.split('COGNITRIX_EXISTING', 1)[1].strip() if existing else ''
    return Checkout(entry['repo'], tree, branch, base_branch(entry), 'sandbox', status, new=not existing)


def sandbox_push(ws: Any, path: str, branch: str, token: str, message: str = '') -> str:
    from cognitrix.common.key_proxy import HiddenValue

    q = shlex.quote
    lines = ['set -e', f'cd {q(path)}']
    if message:
        lines += ['git add -A',
                  'if ! git diff --cached --quiet; then',
                  '  if git config user.name >/dev/null; then git commit -q -m ' + q(message) + '; else '
                  'git -c user.name="Cognitrix agent" -c user.email=agent@cognitrix.local commit -q -m '
                  + q(message) + '; fi',
                  'fi']
    lines.append(f'git push --set-upstream origin {q("HEAD:refs/heads/" + branch)} 2>&1')
    env = credential_env(HiddenValue(token, GITHUB_HOSTS, 'GITHUB_TOKEN')) if token else {'GIT_TERMINAL_PROMPT': '0'}
    out = ws.run('\n'.join(lines), path, CLONE_TIMEOUT, False, env=env, label='Push to GitHub')
    text = str(out.get('output') or '').strip()
    if out.get('exit_code') or out.get('killed'):
        raise RepoError('git_failed', f'git push failed: {text[-1500:]}')
    return text


def sandbox_subject(ws: Any, path: str) -> str:
    out = ws.run(f'cd {shlex.quote(path)} && git log -1 --format=%s', path, 60, False)
    return str(out.get('output') or '').strip().splitlines()[-1:][0] if str(out.get('output') or '').strip() else ''


def sandbox_state(ws: Any, path: str) -> dict[str, Any]:
    q = shlex.quote
    out = ws.run(f'cd {q(path)} && git rev-parse --abbrev-ref HEAD && git status --porcelain | head -1 | wc -l',
                 path, 60, False)
    lines = str(out.get('output') or '').split()
    return {'branch': lines[0] if lines else '', 'dirty': len(lines) > 1 and lines[1] != '0'}


# ---------------------------------------------------------------- pull requests

async def open_pull_request(token: str, repo: str, head: str, base: str, title: str, body: str = '',
                            draft: bool = False) -> dict[str, Any]:
    import httpx

    headers = {'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28',
               'User-Agent': 'cognitrix', 'Authorization': f'Bearer {token}'}
    payload = {'title': title, 'head': head, 'base': base, 'body': body, 'draft': bool(draft)}
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(f'{API}/repos/{repo}/pulls', headers=headers, json=payload)
        if response.status_code == 422 and 'already exists' in response.text:
            found = await client.get(f'{API}/repos/{repo}/pulls', headers=headers,
                                     params={'head': f"{repo.split('/')[0]}:{head}", 'state': 'open'})
            items = found.json() if found.status_code < 400 else []
            if items:
                return {**items[0], 'existing': True}
    if response.status_code >= 400:
        try:
            detail = response.json()
            message = detail.get('message') or ''
            errors = '; '.join(str(e.get('message') or e) for e in detail.get('errors') or [])
        except ValueError:
            message, errors = response.text[:300], ''
        raise RepoError('pr_failed', f"GitHub didn't open the pull request ({response.status_code}): "
                        f"{message}{' - ' + errors if errors else ''}")
    return response.json()


# ---------------------------------------------------------------- prompt

def prompt_lines(project: Any) -> list[str]:
    repos = [r for r in getattr(project, 'repos', ()) or () if isinstance(r, dict)]
    if not repos:
        return []
    lines = ['', 'GitHub repositories connected to this project:']
    for r in repos:
        bits = [f"base branch {base_branch(r)}"]
        if r.get('private'):
            bits.append('private')
        if not r.get('can_push', True):
            bits.append('no push access: open pull requests from a fork or ask the person')
        lines.append(f"- {r['repo']} ({', '.join(bits)})")
    computer = str(getattr(project, 'computer', '') or '')
    if computer and computer != 'sandbox':
        lines.append('This project works on a paired computer: clone a repository there with Bash '
                     '(git clone https://github.com/<owner>/<name>.git) in one of its shared folders; the computer\'s '
                     'own git sign-in is used.')
    else:
        lines.append('To work on one, call Open Project Repo first: you get your own checkout (a git worktree on '
                     "this chat's own branch, made from the latest base branch) and its path. Do the work there, then "
                     'call Push Project Repo: it commits what is left, pushes the branch and opens a pull request '
                     "(watched for reviews and checks). In the sandbox, git and gh are signed in to GitHub, so "
                     'you can also run them yourself.')
    return lines

