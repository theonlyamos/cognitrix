"""A separate copy of a git repository for a swarm worker that edits files.

When several workers of one swarm may change files in the same repository,
each gets its own git worktree on its own branch, so they never touch the
same file. The worker's changes are committed on that branch when it
finishes, and the lead merges them back (``merge``).

Everything here is blocking git; call it with ``asyncio.to_thread``.
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from cognitrix.common.encoding import strip_pyinstaller_env

GIT_TIMEOUT = 60
BRANCH_PREFIX = 'cognitrix-swarm'


class WorktreeError(Exception):
    pass


def _git(cwd: str | Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    try:
        done = subprocess.run(
            ['git', '-C', str(cwd), *args],
            capture_output=True, text=True, timeout=GIT_TIMEOUT, encoding='utf-8', errors='replace',
            stdin=subprocess.DEVNULL, env=strip_pyinstaller_env(dict(os.environ)),
        )
    except FileNotFoundError:
        raise WorktreeError('git is not installed') from None
    except subprocess.TimeoutExpired:
        raise WorktreeError(f'git {args[0]} took too long') from None
    if check and done.returncode != 0:
        raise WorktreeError((done.stderr or done.stdout or f'git {args[0]} failed').strip()[:500])
    return done


def repo_root(folder: str | Path) -> str | None:
    """The top folder of the git repository ``folder`` is, or None when it
    is not the top of one (a subfolder gets no separate copy)."""
    try:
        path = Path(folder).resolve()
        if not path.is_dir():
            return None
        done = _git(path, 'rev-parse', '--show-toplevel', check=False)
    except (WorktreeError, OSError):
        return None
    if done.returncode != 0:
        return None
    try:
        top = Path(done.stdout.strip()).resolve()
    except OSError:
        return None
    return str(top) if top == path else None


def _safe(text: str) -> str:
    return re.sub(r'[^A-Za-z0-9_.-]', '-', text).strip('-.')[:40] or 'worker'


INSIDE_DIR = '.cognitrix-swarm'


def _ignore_locally(root: Path) -> None:
    """Keep the copies made inside a repository out of its ``git status``
    (in .git/info/exclude, which is never committed)."""
    try:
        common = _git(root, 'rev-parse', '--git-common-dir').stdout.strip()
        exclude = (root / common if not Path(common).is_absolute() else Path(common)) / 'info' / 'exclude'
        line = f'/{INSIDE_DIR}/'
        text = exclude.read_text(encoding='utf-8') if exclude.is_file() else ''
        if line not in text.splitlines():
            exclude.parent.mkdir(parents=True, exist_ok=True)
            exclude.write_text(text + ('' if not text or text.endswith('\n') else '\n') + line + '\n', encoding='utf-8')
    except (WorktreeError, OSError):
        pass


def create(repo: str, swarm_id: str, worker: str, *, inside: bool = False,
           bring: list[str] | None = None) -> dict[str, Any]:
    """Make a worktree for ``worker``: next to the repository, or with
    ``inside`` in a folder of the repository that git is told to ignore (for
    servers that only allow folders under the project). ``bring``: branches
    of workers it waited for, merged in first so it sees their code. Returns
    {'repo', 'path', 'branch', 'base', 'brought', 'not_brought'}."""
    root = Path(repo)
    short = _safe(swarm_id)[:8]
    branch = f'{BRANCH_PREFIX}/{short}/{_safe(worker)}'
    holder = root / INSIDE_DIR if inside else root.parent / f'.{root.name}-swarm'
    path = holder / f'{short}-{_safe(worker)}'
    if path.exists():
        raise WorktreeError(f'{path} already exists')
    base = _git(root, 'rev-parse', 'HEAD').stdout.strip()
    if inside:
        _ignore_locally(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    _git(root, 'worktree', 'add', '-b', branch, str(path), 'HEAD')
    brought: list[str] = []
    missed: list[str] = []
    for other in bring or []:
        done = _git(path, '-c', 'user.name=Cognitrix swarm', '-c', 'user.email=swarm@cognitrix.local',
                    'merge', '--no-ff', '--no-edit', other, check=False)
        if done.returncode == 0:
            brought.append(other)
        else:
            _git(path, 'merge', '--abort', check=False)
            missed.append(other)
    if brought:
        # Its own changes are counted from here, not the predecessors' too.
        base = _git(path, 'rev-parse', 'HEAD').stdout.strip()
    return {'repo': str(root), 'path': str(path), 'branch': branch, 'base': base,
            'brought': brought, 'not_brought': missed}


def commit(tree: dict[str, Any], message: str) -> dict[str, Any]:
    """Commit whatever the worker left in its worktree. Returns the tree with
    'changed' (files that differ from where it started) filled in."""
    path = tree.get('path') or ''
    if not path or not Path(path).is_dir():
        return {**tree, 'changed': []}
    _git(path, 'add', '-A')
    if _git(path, 'status', '--porcelain').stdout.strip():
        _git(path, '-c', 'user.name=Cognitrix swarm', '-c', 'user.email=swarm@cognitrix.local',
             'commit', '-q', '-m', message[:200] or 'Swarm worker changes')
    base = tree.get('base') or 'HEAD~1'
    names = _git(path, 'diff', '--name-only', base, 'HEAD', check=False).stdout.split('\n')
    return {**tree, 'changed': [n for n in (x.strip() for x in names) if n][:200]}


def merge(tree: dict[str, Any]) -> tuple[bool, str]:
    """Merge a worker's branch into the repository's current branch.

    (True, summary) when it merged; (False, why) when it could not, with the
    repository left as it was.
    """
    repo, branch = tree.get('repo') or '', tree.get('branch') or ''
    if not repo or not branch:
        return False, 'This worker has no separate copy to merge.'
    # Git is asked, never what was written down: a save may have failed, or
    # the app may have stopped before it noted what changed.
    path = tree.get('path') or ''
    if path and Path(path).is_dir() and _git(path, 'status', '--porcelain', check=False).stdout.strip():
        return False, ('Its copy has changes that are not committed (saving them failed). Nothing was merged; '
                       f'they are still in {path}.')
    head = tip(repo, branch)
    if head is None:
        return False, 'The project folder cannot be reached right now. Nothing was merged.'
    if not head:
        return True, 'It changed no files, so there was nothing to merge.'
    if not _has_own_commits(repo, branch, tree.get('base') or ''):
        return True, 'It changed no files, so there was nothing to merge.'
    if _git(repo, 'merge-base', '--is-ancestor', branch, 'HEAD', check=False).returncode == 0:
        return True, 'Its changes are already in the project.'
    if _git(repo, 'status', '--porcelain', '--untracked-files=no').stdout.strip():
        return False, ('The folder has changes that are not committed. Commit or put them aside first, '
                       'then merge again.')
    done = _git(repo, '-c', 'user.name=Cognitrix swarm', '-c', 'user.email=swarm@cognitrix.local',
                'merge', '--no-ff', '--no-edit', branch, check=False)
    if done.returncode != 0:
        conflicts = _git(repo, 'diff', '--name-only', '--diff-filter=U', check=False).stdout.split()
        _git(repo, 'merge', '--abort', check=False)
        listed = ', '.join(conflicts[:20]) or (done.stderr or done.stdout).strip()[:300]
        return False, f'Its changes clash with what is already there: {listed}. Nothing was merged.'
    names = [n for n in _git(repo, 'diff', '--name-only', 'HEAD^1', 'HEAD', check=False).stdout.split('\n') if n.strip()]
    return True, f'Merged {len(names)} changed file(s) from {branch}.'


def remove(tree: dict[str, Any], *, delete_branch: bool = True) -> None:
    """Take the worktree away (after a merge, or when its work is dropped)."""
    repo, path, branch = tree.get('repo') or '', tree.get('path') or '', tree.get('branch') or ''
    if not repo:
        return
    try:
        if path and Path(path).exists():
            _git(repo, 'worktree', 'remove', '--force', path, check=False)
        _git(repo, 'worktree', 'prune', check=False)
        if delete_branch and branch:
            _git(repo, 'branch', '-D', branch, check=False)
        parent = Path(path).parent if path else None
        if parent is not None and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
    except (WorktreeError, OSError):
        pass


def tip(repo: str, branch: str) -> str | None:
    """The commit a branch points at now; '' when git says there is no such
    branch; None when the repository can't be reached (never "missing")."""
    if not repo or not branch:
        return ''
    try:
        if not Path(repo).is_dir() or _git(repo, 'rev-parse', '--git-dir', check=False).returncode != 0:
            return None
        done = _git(repo, 'rev-parse', '--verify', '--quiet', f'refs/heads/{branch}', check=False)
    except (WorktreeError, OSError):
        return None
    if done.returncode == 0:
        return done.stdout.strip()
    return '' if done.returncode == 1 else None


def _has_own_commits(repo: str, branch: str, base: str) -> bool:
    """The branch holds commits its start does not (asked of git, not of what
    was written down about it)."""
    if not base:
        return bool(tip(repo, branch))
    done = _git(repo, 'rev-list', '--count', f'{base}..refs/heads/{branch}', check=False)
    try:
        return done.returncode != 0 or int(done.stdout.strip() or 0) > 0
    except ValueError:
        return True


def tidy(tree: dict[str, Any]) -> dict[str, Any]:
    """Free what a finished worker's copy takes once its swarm is over.

    Whatever it left is committed first; if that fails (a hook, a full disk)
    nothing is removed. The folder goes; the branch stays while git says it
    holds commits of its own (merging works from the branch alone), and goes
    when there is nothing on it. ``tip`` records the commit it was kept at."""
    if not tree or tree.get('removed') or not tree.get('repo'):
        return tree
    repo, branch, path = tree.get('repo') or '', tree.get('branch') or '', tree.get('path') or ''
    if tree.get('merged'):
        remove(tree)
        return {**tree, 'removed': True, 'kept_branch': False}
    if path and Path(path).is_dir():
        try:
            tree = commit(tree, 'Swarm worker changes')
            if _git(path, 'status', '--porcelain').stdout.strip():
                raise WorktreeError('changes are still not saved')
        except (WorktreeError, OSError) as exc:
            # Never take away the only copy of work that could not be saved.
            return {**tree, 'tidy_error': str(exc)[:300]}
    head = tip(repo, branch)
    if head is None:
        return {**tree, 'tidy_error': 'the project folder cannot be reached'}
    keep = bool(head) and _has_own_commits(repo, branch, tree.get('base') or '')
    remove(tree, delete_branch=not keep)
    return {**tree, 'removed': True, 'kept_branch': keep, 'tip': tip(repo, branch) if keep else '',
            'removed_at': time.time(), 'tidy_error': ''}


def drop_branch(tree: dict[str, Any]) -> dict[str, Any] | None:
    """Delete the branch a tidied copy kept (never merged), once it is old.

    When someone added commits to it since it was kept, it is not deleted:
    its clock starts again (the tree returned has the new tip). None when git
    would not delete it (checked out somewhere): nothing changes."""
    repo, branch = tree.get('repo') or '', tree.get('branch') or ''
    now = tip(repo, branch)
    if now is None:
        return None  # the repository is away: try again another time
    if not now:
        return {**tree, 'kept_branch': False, 'dropped': True, 'tip': ''}
    if tree.get('tip') and now != tree.get('tip'):
        return {**tree, 'tip': now, 'removed_at': time.time()}
    try:
        done = _git(repo, 'branch', '-D', branch, check=False)
    except WorktreeError:
        return None
    if done.returncode != 0 or tip(repo, branch) != '':
        return None
    return {**tree, 'kept_branch': False, 'changed': [], 'dropped': True, 'tip': ''}


def reopen(tree: dict[str, Any]) -> dict[str, Any]:
    """Bring back the folder of a tidied copy when its worker is asked for
    more: from its branch while git still has it unmerged, else afresh from
    the project's last commit (after a merge, a discard or an expiry)."""
    if not tree or not tree.get('removed'):
        return tree
    repo, path, branch = tree.get('repo') or '', tree.get('path') or '', tree.get('branch') or ''
    if not repo or not path or not branch:
        return tree
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    _git(repo, 'worktree', 'prune', check=False)
    fresh = {k: v for k, v in tree.items()
             if k not in ('removed', 'removed_at', 'kept_branch', 'dropped', 'tip', 'tidy_error')}
    head = tip(repo, branch)
    if head is None:
        raise WorktreeError('the project folder cannot be reached')
    if head:
        merged_in = _git(repo, 'merge-base', '--is-ancestor', branch, 'HEAD', check=False).returncode == 0
        if not merged_in:
            # Work only this branch holds: never deleted, the copy carries on from it.
            _git(repo, 'worktree', 'add', path, branch)
            return {**fresh, 'merged': False}
        _git(repo, 'branch', '-D', branch)  # all of it is in the project already
    base = _git(repo, 'rev-parse', 'HEAD').stdout.strip()
    _git(repo, 'worktree', 'add', '-b', branch, path, 'HEAD')
    return {**fresh, 'base': base, 'changed': [], 'merged': False}
