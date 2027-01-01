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

Every chat (and every task run, across its steps and retries) gets its own
git worktree on its own branch (``cognitrix/c-<chat>`` or ``cognitrix/r-<run>``)
made from the latest base branch, so agents working in parallel never edit the
same files. The clone itself is shared by the project's chats and is never
deleted while it may hold someone's work.
"""
from __future__ import annotations

import base64
import hashlib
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

from cognitrix.common.encoding import strip_pyinstaller_env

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
                  r'(?:(?:tree|blob|pulls?|issues|commits?)(?:/[^?#]*)?)?(?:[?#].*)?$', re.IGNORECASE)
_SSH = re.compile(r'^git@github\.com:([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?$', re.IGNORECASE)
_BARE = re.compile(r'^[A-Za-z0-9_.-]{1,100}$')
_BAD_BRANCH_CHARS = re.compile(r'[\x00-\x20\x7f~^:?*\[\\]')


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


def branch_ok(name: str) -> bool:
    """git check-ref-format --branch, for a branch name (refs/heads/<name>)."""
    if not name or len(name) > 200 or name in ('@', 'HEAD') or name.startswith('-'):
        return False
    if _BAD_BRANCH_CHARS.search(name) or '..' in name or '@{' in name or name.endswith('.'):
        return False
    parts = name.split('/')
    return all(p and not p.startswith('.') and not p.endswith('.lock') for p in parts)


def clean_branch(value: Any) -> str:
    text = str(value or '').strip()
    if text and not branch_ok(text):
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


_KEY = re.compile(r'^[a-z0-9][a-z0-9_-]{0,63}$')


def work_key(session_id: Any = None, run_id: Any = None) -> str:
    """Whose checkout this is: ``c-<chat id>`` for a chat, ``r-<run id>`` for a
    task run (the same for all its steps and retries). The whole id is used, so
    two chats never share a checkout; an id that isn't a plain lowercase name
    is replaced by a long digest of it. '' when there is neither."""
    for prefix, raw in (('c', session_id), ('r', run_id)):
        text = str(raw or '').strip()
        if not text:
            continue
        safe = text if _KEY.match(text) else hashlib.sha256(text.encode()).hexdigest()[:40]
        return f'{prefix}-{safe}'
    return ''


def context_key(ctx: Any) -> str:
    """work_key for a tool call's context."""
    return work_key(getattr(ctx, 'session_id', None), getattr(ctx, 'run_id', None))


def work_branch(key: str) -> str:
    return f'{BRANCH_PREFIX}{key}'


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
    if not _BARE.match(text):
        return None  # owner/name (or a link) names one repository exactly: never another owner's
    short = text.lower()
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
    it's private and whether the person can push, fresh on every save.
    A repository already on the project (``known``) keeps what was saved for it
    when GitHub can't be asked right now; a new one must check out."""
    if not repos:
        return []
    old = {str(r.get('repo')).lower(): r for r in known or [] if isinstance(r, dict)}
    token = await token_for(owner)
    out: list[dict[str, Any]] = []
    for entry in repos:
        previous = old.get(entry['repo'].lower())
        try:
            out.append(await _verify_one(entry, token))
        except RepoError as exc:
            if previous is None or not previous.get('default_branch'):
                raise
            logger.info('Keeping the saved details of %s: %s', entry['repo'], exc.message)
            out.append({**previous, 'branch': entry.get('branch', previous.get('branch', ''))})
    return out


async def _verify_one(entry: dict[str, Any], token: str) -> dict[str, Any]:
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
    return {
        **entry,
        'repo': str(data.get('full_name') or entry['repo']),
        'default_branch': str(data.get('default_branch') or 'main'),
        'private': bool(data.get('private')),
        'can_push': bool(perms.get('push')) if token else False,
    }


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
    project owner's GitHub token, only ever as a placeholder the key proxy
    fills in for GitHub's sites (never in plain text, even with hiding off)."""
    from cognitrix.projects.context import get as turn_project
    from cognitrix.tools.utils import current_execution_context

    project = turn_project()
    if project is None or not project.repos or not owner or str(project.user_id) != str(owner):
        return {}
    ctx = current_execution_context()
    if ctx.restricted or str(ctx.user_id or '') != str(project.user_id):
        return {}  # an API key's or a system job's command: no GitHub sign-in
    token = cached_token(owner)
    if not token:
        return {}
    return credential_env(hidden_token(token))


def hidden_token(token: str) -> Any:
    from cognitrix.common.key_proxy import ProxyOnlyValue

    return ProxyOnlyValue(token, GITHUB_HOSTS, 'GITHUB_TOKEN')


def _host_env(token: str, isolated: bool = False) -> dict[str, str]:
    """git on this computer: the token goes in a header for github.com only, as
    variables of the one git process (never in its arguments or .git/config).
    ``isolated`` leaves out the person's own git settings (~/.gitconfig and the
    system's), for pushes: nothing there may send the token's work elsewhere."""
    env = strip_pyinstaller_env(
        {k: v for k, v in os.environ.items() if not k.startswith('GIT_CONFIG_')}
    )
    env.update({'GIT_TERMINAL_PROMPT': '0', 'GIT_ASKPASS': '', 'SSH_ASKPASS': ''})
    if isolated:
        env.update({'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'})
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


def _git(args: list[str], cwd: Path | None, token: str, timeout: int = GIT_TIMEOUT,
         isolated: bool = False) -> subprocess.CompletedProcess:
    git = shutil.which('git')
    if not git:
        raise RepoError('no_git', "git isn't installed on this computer, so repositories can't be cloned here.")
    try:
        done = subprocess.run([git, *args], cwd=str(cwd) if cwd else None, env=_host_env(token, isolated),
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
_host_locks_guard = threading.Lock()
BASE_KEY = 'cognitrixBase'
"""Recorded per work branch in the clone's config: the base it was made from,
so a later change of the project's base branch never retargets work in progress."""


def _lock(path: Path) -> threading.Lock:
    with _host_locks_guard:
        return _host_locks.setdefault(str(path), threading.Lock())


def _clone_error(repo: str, clone: Path, why: str) -> RepoError:
    return RepoError('clone_in_the_way', f"The project's clone of {repo} at {clone} {why}, so it was left as it is "
                     '(it may hold work). Move it away or delete it, then try again.', 409)


def host_checkout(project_id: Any, key: str, entry: dict[str, Any], folder: str, token: str) -> Checkout:
    """This chat's (or task run's) worktree of the repository on this computer,
    made on first use. The shared clone is never deleted or replaced here."""
    if not key:
        raise RepoError('no_chat', 'Project repositories are opened for a chat or a task run.')
    root = project_root(project_id)
    clone = root / '_clones' / folder
    tree = root / key / folder
    branch = work_branch(key)
    url = clone_url(entry['repo'])
    with _lock(clone):
        if (clone / '.git').exists():
            if not _same_origin(clone, url, token):
                raise _clone_error(entry['repo'], clone, f'is set to fetch from somewhere other than {url}')
        elif clone.exists():
            raise _clone_error(entry['repo'], clone, "is there but isn't a git clone")
        else:
            clone.parent.mkdir(parents=True, exist_ok=True)
            _check(_git(['clone', '--no-checkout', '--filter=blob:none', url, str(clone)], None, token,
                        CLONE_TIMEOUT), f"Cloning {entry['repo']}", token)
        if (tree / '.git').exists():
            status = _check(_git(['status', '--short', '--branch'], tree, token), 'git status', token)
            current = _check(_git(['rev-parse', '--abbrev-ref', 'HEAD'], tree, token), 'git rev-parse', token)
            return Checkout(entry['repo'], str(tree), current or branch, recorded_base(clone, branch, entry, token),
                            'computer', status)
        if tree.exists() and any(tree.iterdir()):
            raise RepoError('checkout_in_the_way', f"{tree} is there but isn't a git checkout, so it was left as it "
                            'is. Move it away or delete it, then try again.', 409)
        base = recorded_base(clone, branch, entry, token)
        _check(_git(['fetch', '--prune', 'origin'], clone, token, CLONE_TIMEOUT), f"Fetching {entry['repo']}", token)
        _git(['worktree', 'prune'], clone, token)
        start = f'origin/{base}'
        if _git(['rev-parse', '--verify', '--quiet', f'refs/remotes/origin/{branch}'], clone, token).returncode == 0:
            start = f'origin/{branch}'  # this chat pushed its branch before: carry on from it
        tree.parent.mkdir(parents=True, exist_ok=True)
        _check(_git(['worktree', 'add', '-B', branch, str(tree), start], clone, token),
               f'Making the worktree for {entry["repo"]}', token)
        _git(['config', f'branch.{branch}.{BASE_KEY}', base], clone, token)
    return Checkout(entry['repo'], str(tree), branch, base, 'computer', '', new=True)


def recorded_base(clone: Path, branch: str, entry: dict[str, Any], token: str = '') -> str:
    """The base the work branch was made from, else the project's base now."""
    found = _git(['config', '--get', f'branch.{branch}.{BASE_KEY}'], clone, token)
    value = (found.stdout or '').strip() if found.returncode == 0 else ''
    return value if branch_ok(value) else base_branch(entry)


def _same_origin(clone: Path, url: str, token: str) -> bool:
    found = _git(['remote', 'get-url', 'origin'], clone, token)
    return found.returncode == 0 and found.stdout.strip().rstrip('/').lower() == url.rstrip('/').lower()


def host_folders(project_id: Any, key: str, folders: Any = None) -> list[Path]:
    """The worktrees of this chat (or task run) on this computer that exist now,
    only of ``folders`` (folder names) when given: a repository taken off the
    project isn't reachable any more."""
    if not project_id or not key:
        return []
    allowed = None if folders is None else set(folders)
    folder = project_root(project_id) / key
    try:
        return sorted(p for p in folder.iterdir()
                      if (p / '.git').exists() and (allowed is None or p.name in allowed))
    except OSError:
        return []


def _rewrites(config: str, url: str) -> bool:
    """Whether ``git config --get-regexp '^url\\.'`` output has an insteadOf or
    pushInsteadOf rule that would change ``url``."""
    for line in (config or '').splitlines():
        key, _, prefix = line.partition(' ')
        if key.lower().endswith(('.insteadof', '.pushinsteadof')) and prefix and url.startswith(prefix):
            return True
    return False


def host_push(path: str, repo: str, branch: str, token: str) -> str:
    """Push the worktree's HEAD to ``branch`` of ``repo`` itself (its GitHub
    address, not whatever origin is set to), with the person's own git settings
    and hooks left out, and refuse when the clone's settings rewrite addresses."""
    tree = Path(path)
    found = _git(['config', '--get-regexp', r'^url\.'], tree, token, isolated=True)
    if _rewrites(found.stdout or '', clone_url(repo)):
        raise RepoError('push_redirected', "This checkout's git settings rewrite GitHub addresses (url.*.insteadOf), "
                        'so the push could go somewhere else. Remove them (git config --unset) and try again.')
    out = _git(['-c', f'core.hooksPath={os.devnull}', 'push', clone_url(repo), f'HEAD:refs/heads/{branch}'],
               tree, token, CLONE_TIMEOUT, isolated=True)
    _check(out, 'git push', token)
    # The remote-tracking branch follows, so the work counts as published.
    _git(['update-ref', f'refs/remotes/origin/{branch}', 'HEAD'], tree, token)
    return _hide((out.stderr or out.stdout or '').strip(), token)


def host_state(path: str, token: str = '') -> dict[str, Any]:
    tree = Path(path)
    branch = _check(_git(['rev-parse', '--abbrev-ref', 'HEAD'], tree, token), 'git rev-parse', token)
    dirty = _check(_git(['status', '--porcelain'], tree, token), 'git status', token)
    return {'branch': branch, 'dirty': bool(dirty.strip())}


def host_subject(path: str, token: str = '') -> str:
    return (_git(['log', '-1', '--format=%s'], Path(path), token).stdout or '').strip()


def host_commit_all(path: str, message: str, token: str = '') -> str:
    tree = Path(path)
    _check(_git(['add', '-A'], tree, token), 'git add', token)
    env_name = ['-c', 'user.name=Cognitrix agent', '-c', 'user.email=agent@cognitrix.local']
    has_name = _git(['config', 'user.name'], tree, token).returncode == 0
    args = (['commit', '-m', message] if has_name else [*env_name, 'commit', '-m', message])
    return _check(_git(args, tree, token), 'git commit', token)


def unpublished_work(project_id: Any) -> list[str]:
    """The project's checkouts on this computer with work that isn't on GitHub:
    changes not committed, or commits on no remote branch. A checkout that
    can't be read counts as having some."""
    root = project_root(project_id)
    out: list[str] = []
    try:
        keys = [p for p in root.iterdir() if p.is_dir() and not p.name.startswith('_')]
    except OSError:
        return []
    for key in keys:
        for tree in sorted(p for p in key.iterdir() if p.is_dir()):
            if not (tree / '.git').exists():
                if any(tree.iterdir()):
                    out.append(str(tree))
                continue
            dirty = _git(['status', '--porcelain'], tree, '')
            local = _git(['rev-list', '--count', 'HEAD', '--not', '--remotes'], tree, '')
            if dirty.returncode != 0 or dirty.stdout.strip() or local.returncode != 0 \
                    or (local.stdout.strip() or '0') != '0':
                out.append(str(tree))
    return out


def remove_project(project_id: Any) -> str:
    """A deleted project's clones and worktrees on this computer: removed when
    everything in them is on GitHub, else moved (whole) to repos/_kept so no
    work is lost. Returns where they were kept, or ''."""
    if not project_id:
        return ''
    root = project_root(project_id)
    if not root.exists():
        return ''
    try:
        unpublished = unpublished_work(project_id)
    except Exception:
        logger.warning('Could not check project checkouts for unpushed work', exc_info=True)
        unpublished = [str(root)]
    if not unpublished:
        shutil.rmtree(root, ignore_errors=True)
        return ''
    kept = repos_root() / '_kept' / f"{root.name}-{time.strftime('%Y%m%d-%H%M%S')}"
    kept.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(root), str(kept))
    # The worktrees point at their clone by full path: point them at the moved one.
    for clone in (kept / '_clones').glob('*'):
        trees = [str(t) for t in kept.glob(f'*/{clone.name}') if t.parent.name != '_clones']
        if trees:
            _git(['worktree', 'repair', *trees], clone, '')
    logger.info('Kept checkouts with unpushed work of deleted project %s in %s', project_id, kept)
    return str(kept)


# ---------------------------------------------------------------- checkouts in the sandbox

def sandbox_script(entry: dict[str, Any], folder: str, key: str, root: str) -> tuple[str, str, str]:
    """The shell script that makes (or reports) this chat's worktree in the
    sandbox, and the worktree's path and branch. Clones live in repos/_clones,
    worktrees in repos/<c-chat or r-run>/, so the two can never meet; nothing
    found in the way is deleted."""
    if not key:
        raise RepoError('no_chat', 'Project repositories are opened for a chat or a task run.')
    clones = f'{root}/repos/_clones'
    clone = f'{clones}/{folder}'
    tree = f'{root}/repos/{key}/{folder}'
    branch, base = work_branch(key), base_branch(entry)
    url = clone_url(entry['repo'])
    base_key = f'branch.{branch}.{BASE_KEY}'
    q = shlex.quote
    script = '\n'.join([
        'set -e',
        f'mkdir -p {q(clones)} {q(root + "/repos/" + key)}',
        # One at a time per repository: the project's chats share this clone.
        f'exec 9>{q(f"{clones}/.{folder}.lock")}',
        'if command -v flock >/dev/null 2>&1; then flock -w 900 9 || true; fi',
        f'if [ -e {q(tree + "/.git")} ]; then',
        f'  cd {q(tree)}; echo "COGNITRIX_BASE=$(git config --get {q(base_key)} || echo {q(base)})"',
        '  echo "COGNITRIX_EXISTING"; git status --short --branch; exit 0',
        'fi',
        f'if [ -e {q(tree)} ] && [ -n "$(ls -A {q(tree)} 2>/dev/null)" ]; then',
        f'  echo {q(f"{tree} is there but is not a git checkout, so it was left as it is. Move it away or delete it.")}'
        ' >&2; exit 3',
        'fi',
        f'if [ -d {q(clone + "/.git")} ]; then',
        f'  if [ "$(git -C {q(clone)} remote get-url origin 2>/dev/null)" != {q(url)} ]; then',
        f'    echo {q(f"The clone at {clone} fetches from somewhere other than {url}, so it was left as it is (it may hold work). Move it away or delete it.")} >&2; exit 3',  # noqa: E501
        '  fi',
        f'elif [ -e {q(clone)} ]; then',
        f'  echo {q(f"{clone} is there but is not a git clone, so it was left as it is. Move it away or delete it.")}'
        ' >&2; exit 3',
        'else',
        f'  git clone --no-checkout --filter=blob:none {q(url)} {q(clone)}',
        'fi',
        f'cd {q(clone)}',
        f'base=$(git config --get {q(base_key)} || echo {q(base)})',
        'git fetch --prune origin',
        'git worktree prune || true',
        'start="origin/$base"',
        f'if git rev-parse --verify --quiet {q("refs/remotes/origin/" + branch)} >/dev/null; then '
        f'start={q("origin/" + branch)}; fi',
        f'git worktree add -B {q(branch)} {q(tree)} "$start"',
        f'git config {q(base_key)} "$base"',
        f'cd {q(tree)}',
        'echo "COGNITRIX_BASE=$base"',
        'echo "COGNITRIX_NEW"',
    ])
    return script, tree, branch


def _sandbox_base(text: str, entry: dict[str, Any]) -> str:
    found = re.search(r'^COGNITRIX_BASE=(.*)$', text, re.MULTILINE)
    value = found.group(1).strip() if found else ''
    return value if branch_ok(value) else base_branch(entry)


def sandbox_checkout(ws: Any, entry: dict[str, Any], folder: str, key: str, token: str) -> Checkout:
    script, tree, branch = sandbox_script(entry, folder, key, ws.root)
    env = credential_env(hidden_token(token)) if token else {'GIT_TERMINAL_PROMPT': '0'}
    out = ws.run(script, ws.root, CLONE_TIMEOUT, False, env=env, label=f"Open {entry['repo']}")
    text = str(out.get('output') or '')
    if out.get('exit_code') or out.get('killed'):
        raise RepoError('git_failed', f"Getting {entry['repo']} in the sandbox failed: {text.strip()[-1500:]}")
    existing = 'COGNITRIX_EXISTING' in text
    status = text.split('COGNITRIX_EXISTING', 1)[1].strip() if existing else ''
    return Checkout(entry['repo'], tree, branch, _sandbox_base(text, entry), 'sandbox', status, new=not existing)


def sandbox_push(ws: Any, path: str, repo: str, branch: str, token: str, message: str = '') -> str:
    """Like host_push, in the sandbox: to ``repo``'s own address, without the
    computer's git settings or hooks, refused when the clone rewrites addresses."""
    q = shlex.quote
    lines = ['set -e', f'cd {q(path)}']
    if message:
        lines += ['git add -A',
                  'if ! git diff --cached --quiet; then',
                  '  if git config user.name >/dev/null; then git commit -q -m ' + q(message) + '; else '
                  'git -c user.name="Cognitrix agent" -c user.email=agent@cognitrix.local commit -q -m '
                  + q(message) + '; fi',
                  'fi']
    lines += [
        'export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null',
        f'url={q(clone_url(repo))}',
        "if git config --get-regexp '^url\\.' 2>/dev/null | awk -v u=\"$url\" '{ k = tolower($1); "
        "p = substr($0, length($1) + 2) } k ~ /\\.(push)?insteadof$/ && p != \"\" && index(u, p) == 1 { f = 1 } "
        "END { exit !f }'; then",
        "  echo 'COGNITRIX_REDIRECTED: the git settings of this checkout rewrite GitHub addresses (url.*.insteadOf), "
        "so the push could go somewhere else. Remove them (git config --unset) and try again.' >&2; exit 3",
        'fi',
        f'git -c core.hooksPath=/dev/null push "$url" {q("HEAD:refs/heads/" + branch)} 2>&1',
        f'git update-ref {q("refs/remotes/origin/" + branch)} HEAD',
    ]
    env = credential_env(hidden_token(token)) if token else {'GIT_TERMINAL_PROMPT': '0'}
    out = ws.run('\n'.join(lines), path, CLONE_TIMEOUT, False, env=env, label='Push to GitHub')
    text = str(out.get('output') or '').strip()
    if out.get('exit_code') or out.get('killed'):
        if 'COGNITRIX_REDIRECTED' in text:
            raise RepoError('push_redirected', text.split('COGNITRIX_REDIRECTED:', 1)[1].strip())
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
                                     params={'head': f"{repo.split('/')[0]}:{head}", 'base': base, 'state': 'open'})
            items = found.json() if found.status_code < 400 else []
            for item in items if isinstance(items, list) else []:
                if _same_pr(item, repo, head, base):
                    return {**item, 'existing': True}
            raise RepoError('pr_failed', f'GitHub says a pull request from {head} already exists, but none is open '
                            f'from {head} into {base} on {repo}. Check the pull requests on GitHub.')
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


def _same_pr(item: Any, repo: str, head: str, base: str) -> bool:
    if not isinstance(item, dict):
        return False
    h, b = item.get('head') or {}, item.get('base') or {}
    head_repo = str((h.get('repo') or {}).get('full_name') or '').lower()
    return (str(h.get('ref') or '') == head and str(b.get('ref') or '') == base
            and head_repo == repo.lower())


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
        return lines
    lines.append('To work on one, call Open Project Repo first: you get your own checkout (a git worktree on '
                 "your own branch, made from the latest base branch) and its path. Do the work there, then call "
                 'Push Project Repo: it commits what is left, pushes your branch and opens a pull request (watched '
                 'for reviews and checks).')
    if cached_token(getattr(project, 'user_id', '')):
        lines.append('In the sandbox, git is signed in to GitHub (GH_TOKEN is set), so you can also run git '
                     'yourself there.')
    else:
        lines.append("GitHub isn't connected: public repositories can be opened, but nothing can be pushed until the "
                     'person connects GitHub in Settings > Connected apps.')
    return lines
