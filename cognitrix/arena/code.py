"""Code matches: each contender's own git copy, what it changed, its tests.

Everything here that touches git runs with repository-controlled execution
off (hooks and fsmonitor), so a code match never runs a project's hooks as
the engine. Blocking git: call it with ``asyncio.to_thread``.

What a contender did is pinned as a commit after every round (``snapshot``):
the stats, the diff the person compares and the merge all use that commit, so
nothing written after the person looked (by the tests, say) is merged.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

logger = logging.getLogger('cognitrix.log')

TEST_TIMEOUT = 15 * 60.0
TEST_OUTPUT_CHARS = 4000
DIFF_CHARS = 12_000
GIT_TIMEOUT = 60
BRANCH_PREFIX = 'cognitrix-arena'
INSIDE_DIR = '.cognitrix-arena'
IS_WINDOWS = sys.platform.startswith('win')
_NO_HOOKS = tempfile.mkdtemp(prefix='cognitrix-arena-nohooks-')
_WHO = ('-c', 'user.name=Cognitrix arena', '-c', 'user.email=arena@cognitrix.local')
# Environment variables a test command never gets: the engine's own keys and
# secrets. The rest (PATH, HOME, toolchains) stays so the tests can run.
_SECRET = re.compile(r'(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE|AUTH|COOKIE|SESSION|DSN|'
                     r'DATABASE_URL|MONGO|REDIS_URL)', re.I)


class CodeError(Exception):
    pass


def _env() -> dict[str, str]:
    from cognitrix.common.shell import child_env

    return child_env()


def git(cwd: str | Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """git with the repository's hooks and fsmonitor off."""
    try:
        done = subprocess.run(
            ['git', '-c', f'core.hooksPath={_NO_HOOKS}', '-c', 'core.fsmonitor=false', '-C', str(cwd), *args],
            capture_output=True, text=True, timeout=GIT_TIMEOUT, encoding='utf-8', errors='replace',
            stdin=subprocess.DEVNULL, env=_env())
    except FileNotFoundError:
        raise CodeError('git is not installed') from None
    except subprocess.TimeoutExpired:
        raise CodeError(f'git {args[0]} took too long') from None
    if check and done.returncode != 0:
        raise CodeError((done.stderr or done.stdout or f'git {args[0]} failed').strip()[:500])
    return done


def repo_root(folder: str | Path) -> str | None:
    """The top folder of the repository ``folder`` is, or None when it is not the top of one."""
    try:
        path = Path(folder).resolve()
        if not path.is_dir():
            return None
        done = git(path, 'rev-parse', '--show-toplevel', check=False)
    except (CodeError, OSError):
        return None
    if done.returncode != 0:
        return None
    try:
        top = Path(done.stdout.strip()).resolve()
    except OSError:
        return None
    return str(top) if top == path else None


def head(repo: str) -> str:
    return git(repo, 'rev-parse', 'HEAD').stdout.strip()


def branch_of(repo: str) -> str:
    """The branch the project has checked out ('' when detached)."""
    done = git(repo, 'symbolic-ref', '--quiet', '--short', 'HEAD', check=False)
    return done.stdout.strip() if done.returncode == 0 else ''


def place_allowed(path: Path) -> bool:
    """Whether a chat could be given ``path`` (made or not) as a folder:
    checked before anything is made there."""
    from cognitrix.common import folders as f

    try:
        resolved = f._norm(path.resolve())
    except OSError:
        return False
    if f.is_blocked(resolved) or f._inside(resolved, f._norm(f.workspaces_root())):
        return False
    roots = f.allowed_roots()
    return roots is None or any(f._inside(resolved, r) for r in roots)


def _ignore_locally(root: Path) -> None:
    try:
        common = git(root, 'rev-parse', '--git-common-dir').stdout.strip()
        exclude = (root / common if not Path(common).is_absolute() else Path(common)) / 'info' / 'exclude'
        line = f'/{INSIDE_DIR}/'
        text = exclude.read_text(encoding='utf-8') if exclude.is_file() else ''
        if line not in text.splitlines():
            exclude.parent.mkdir(parents=True, exist_ok=True)
            exclude.write_text(text + ('' if not text or text.endswith('\n') else '\n') + line + '\n', encoding='utf-8')
    except (CodeError, OSError):
        pass


def _safe(text: str) -> str:
    return re.sub(r'[^A-Za-z0-9_.-]', '-', text).strip('-.') or 'x'


def copy_for(repo: str, match_id: str, label: str, base: str) -> dict[str, Any]:
    """A worktree of ``repo`` at commit ``base`` for one contender: next to the
    project when a chat may use that place, else inside it (ignored by git).
    Names carry the whole match id. Raises CodeError."""
    root = Path(repo)
    mid, who = _safe(str(match_id)), _safe(label.lower())
    branch = f'{BRANCH_PREFIX}/{mid}/{who}'
    why = 'no place this server allows'
    for path, inside in ((root.parent / f'.{root.name}-arena' / f'{mid}-{who}', False),
                         (root / INSIDE_DIR / f'{mid}-{who}', True)):
        if not place_allowed(path):
            continue
        if path.exists():
            why = f'{path} already exists'
            continue
        try:
            if inside:
                _ignore_locally(root)
            path.parent.mkdir(parents=True, exist_ok=True)
            git(root, 'worktree', 'add', '-b', branch, str(path), base)
        except (CodeError, OSError) as exc:
            why = str(exc)
            with contextlib.suppress(CodeError, OSError):
                git(root, 'worktree', 'prune', check=False)
                git(root, 'branch', '-D', branch, check=False)
            continue
        return {'repo': str(root), 'path': str(path), 'branch': branch, 'base': base, 'commit': base}
    raise CodeError(f'Could not make a copy of the project for contender {label}: {why}')


# Caches and build leftovers a contender's own test runs make: never part of its
# answer, even in a project whose .gitignore doesn't list them.
JUNK = ('__pycache__', '*.pyc', '.pytest_cache', '.mypy_cache', '.ruff_cache', 'node_modules', '.venv',
        '.tox', '.coverage', '.DS_Store', '.cache')
_JUNK_SPECS = tuple(spec for name in JUNK for spec in (f':(exclude,glob)**/{name}', f':(exclude,glob)**/{name}/**'))


def snapshot(tree: dict[str, Any], message: str = 'Arena contender changes') -> str:
    """Commit whatever the contender left and return the commit (its work as of now)."""
    path = str(tree.get('path') or '')
    if not path or not Path(path).is_dir():
        return str(tree.get('commit') or tree.get('base') or '')
    git(path, 'add', '-A', '--', '.', *_JUNK_SPECS)
    if git(path, 'diff', '--cached', '--quiet', check=False).returncode:
        git(path, *_WHO, 'commit', '-q', '--no-verify', '-m', message[:200])
    return git(path, 'rev-parse', 'HEAD').stdout.strip()


def restore(tree: dict[str, Any], commit: str) -> None:
    """Put the copy back exactly at ``commit`` (what the tests left behind goes)."""
    path = str(tree.get('path') or '')
    if path and commit and Path(path).is_dir():
        git(path, 'reset', '-q', '--hard', commit, check=False)
        git(path, 'clean', '-q', '-fd', check=False)


def stats(tree: dict[str, Any], commit: str) -> dict[str, Any]:
    """Files and lines changed from the match's start to ``commit``."""
    repo, base = str(tree.get('repo') or ''), str(tree.get('base') or '')
    if not repo or not base or not commit:
        return {'files': 0, 'added': 0, 'removed': 0, 'changed': []}
    added = removed = 0
    names: list[str] = []
    for line in git(repo, 'diff', '--numstat', base, commit, check=False).stdout.splitlines():
        parts = line.split('\t')
        if len(parts) != 3:
            continue
        a, r, name = parts
        added += int(a) if a.isdigit() else 0
        removed += int(r) if r.isdigit() else 0
        names.append(name)
    return {'files': len(names), 'added': added, 'removed': removed, 'changed': names[:200]}


def diff(tree: dict[str, Any], commit: str, limit: int = DIFF_CHARS) -> str:
    """The changes from the match's start to ``commit`` (read from the
    repository, so it holds still while the copy changes)."""
    repo, base = str(tree.get('repo') or ''), str(tree.get('base') or '')
    if not repo or not base or not commit:
        return ''
    text = git(repo, 'diff', base, commit, check=False).stdout
    return text if len(text) <= limit else text[:limit] + '\n… (diff cut short)'


def merge(tree: dict[str, Any], commit: str, target: str) -> tuple[bool, str]:
    """Merge exactly ``commit`` into the project's ``target`` branch.

    (True, summary) when merged; (False, why) with the project left as it was.
    """
    repo = str(tree.get('repo') or '')
    if not repo or not commit:
        return False, 'This contender has nothing to merge.'
    now = branch_of(repo)
    if target and now != target:
        return False, (f'The project is on {now or "a detached commit"} now, not {target} where the match '
                       f'started. Switch back to {target} to merge, then try again.')
    if commit == str(tree.get('base') or ''):
        return True, 'It changed no files, so there was nothing to merge.'
    if git(repo, 'merge-base', '--is-ancestor', commit, 'HEAD', check=False).returncode == 0:
        return True, 'Its changes are already in the project.'
    if git(repo, 'status', '--porcelain', '--untracked-files=no').stdout.strip():
        return False, 'The folder has changes that are not committed. Commit or put them aside first, then merge again.'
    done = git(repo, *_WHO, 'merge', '--no-ff', '--no-verify', '-m',
               f'Merge arena contender {tree.get("label") or ""} ({commit[:10]})', commit, check=False)
    if done.returncode != 0:
        conflicts = git(repo, 'diff', '--name-only', '--diff-filter=U', check=False).stdout.split()
        git(repo, 'merge', '--abort', check=False)
        listed = ', '.join(conflicts[:20]) or (done.stderr or done.stdout).strip()[:300]
        return False, f'Its changes clash with what is already there: {listed}. Nothing was merged.'
    names = [n for n in git(repo, 'diff', '--name-only', 'HEAD^1', 'HEAD', check=False).stdout.split('\n') if n.strip()]
    return True, f'Merged {len(names)} changed file(s) into {target or "the project"}.'


def remove(tree: dict[str, Any]) -> bool:
    """Take a contender's copy and branch away. True only when both are gone."""
    repo, path, branch = str(tree.get('repo') or ''), str(tree.get('path') or ''), str(tree.get('branch') or '')
    if not repo:
        return True
    try:
        if path and Path(path).exists():
            git(repo, 'worktree', 'remove', '--force', path, check=False)
        git(repo, 'worktree', 'prune', check=False)
        if branch:
            git(repo, 'branch', '-D', branch, check=False)
        parent = Path(path).parent if path else None
        if parent is not None and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
        left_branch = bool(branch) and git(repo, 'rev-parse', '--verify', '--quiet', f'refs/heads/{branch}',
                                           check=False).returncode == 0
        return not (path and Path(path).exists()) and not left_branch
    except (CodeError, OSError) as exc:
        logger.info('Could not remove arena copy %s: %s', path, exc)
        return False


_COUNTS = (
    ('passed', re.compile(r'(\d+)\s+(?:passed|passing)\b', re.I)),
    ('failed', re.compile(r'(\d+)\s+(?:failed|failing)\b', re.I)),
    ('errors', re.compile(r'(\d+)\s+errors?\b', re.I)),
)


def parse_counts(output: str) -> dict[str, int]:
    """Passed and failed counts from a test runner's summary (pytest, jest,
    vitest, mocha, cargo, go): the last numbers it printed win."""
    found: dict[str, int] = {}
    for name, pattern in _COUNTS:
        hits = pattern.findall(output or '')
        if hits:
            found[name] = int(hits[-1])
    go_ok = len(re.findall(r'^ok\s', output or '', re.M))
    go_fail = len(re.findall(r'^FAIL\s', output or '', re.M))
    if not found and (go_ok or go_fail):
        found = {'passed': go_ok, 'failed': go_fail}
    errors = found.pop('errors', 0)
    if errors:
        found['failed'] = found.get('failed', 0) + errors
    if found:
        found['total'] = found.get('passed', 0) + found.get('failed', 0)
    return found


def commands_allowed() -> bool:
    from cognitrix.common.process_security import HostProcessMode
    from cognitrix.tools.utils import signed_in_host_process_mode

    return signed_in_host_process_mode() != HostProcessMode.DENY


def test_env() -> dict[str, str]:
    """The environment a test command gets: the engine's, without its keys and secrets."""
    return {k: v for k, v in _env().items() if not _SECRET.search(k)}


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    with contextlib.suppress(ProcessLookupError, OSError, subprocess.SubprocessError):
        if IS_WINDOWS:
            subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)], capture_output=True, timeout=10)
        else:
            os.killpg(proc.pid, signal.SIGKILL)


async def run_tests(tree: dict[str, Any], command: str, timeout: float = TEST_TIMEOUT) -> dict[str, Any]:
    """Run the person's test command in a contender's copy, on this computer.

    It runs in a process group of its own (all of it is stopped on a timeout
    or when the round is stopped), without the engine's keys in its
    environment, and only the end of what it prints is kept."""
    path = str(tree.get('path') or '')
    command = (command or '').strip()
    if not command:
        return {}
    if not commands_allowed():
        return {'skipped': 'Commands can only run in the desktop app, so the tests were not run here.'}
    if not path or not Path(path).is_dir():
        return {'skipped': 'Its copy of the project is gone.'}
    kwargs: dict[str, Any] = {}
    if IS_WINDOWS:
        kwargs['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs['start_new_session'] = True
    try:
        proc = await asyncio.create_subprocess_shell(
            command, cwd=path, env=test_env(), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, **kwargs)
    except OSError as exc:
        return {'ok': False, 'error': f'Could not start the tests: {exc}'}
    tail = bytearray()  # the end of the output, long enough for a runner's summary lines

    async def read() -> None:
        assert proc.stdout is not None
        while chunk := await proc.stdout.read(65536):
            tail.extend(chunk)
            if len(tail) > 256_000:
                del tail[:-128_000]
        await proc.wait()

    try:
        await asyncio.wait_for(read(), timeout=timeout)
    except TimeoutError:
        _kill_group(proc)
        return {'ok': False, 'error': f'The tests took longer than {int(timeout // 60)} minutes and were stopped.'}
    finally:
        if proc.returncode is None:
            _kill_group(proc)
    text = tail.decode('utf-8', errors='replace')
    return {'ok': proc.returncode == 0, 'exit': proc.returncode, **parse_counts(text),
            'output': text[-TEST_OUTPUT_CHARS:]}
