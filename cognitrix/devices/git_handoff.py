"""Self-contained git working-state handoff bundles for "Continue on another machine".

Packages a repository's current branch commits, binary-safe staged and unstaged
tracked changes, and non-ignored untracked files into a single verified transfer
bundle with SHA-256 checksums, secret exclusion by default, path/symlink/size
safety enforcement, clean-target validation, isolated staging, and rollback on
mid-apply failure.

Design invariants:
- Sender working tree is never modified when inspecting or building a bundle.
- Optional sender stashing runs only after receiver confirmation and never uses
  ``git reset --hard`` or deletes user work.
- Receiver refuses dirty, detached, mid-merge/rebase/cherry-pick/revert/bisect,
  mismatched, or diverged targets before touching the target repository.
- Every component and untracked file is SHA-256 verified and test-applied in an
  isolated shared clone before touching the target repository; any failure during
  the final apply phase rolls back cleanly without ``git reset --hard``.
"""
from __future__ import annotations

import contextlib
import gzip
import hashlib
import hmac
import io
import json
import logging
import os
import posixpath
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from cognitrix.common.encoding import strip_pyinstaller_env

logger = logging.getLogger('cognitrix.devices')

FORMAT_VERSION = 1
DEFAULT_MAX_FILE_BYTES = 10 * 1024 * 1024  # 10 MiB per untracked file
DEFAULT_MAX_BUNDLE_BYTES = 50 * 1024 * 1024  # 50 MiB total bundle / extracted cap
GIT_TIMEOUT = 120
READ_CHUNK = 64 * 1024

_HEX40_RE = re.compile(r'^[0-9a-f]{40}$')
_ZERO_SHA = '0' * 40
_BAD_BRANCH_CHARS = re.compile(r'[\x00-\x20\x7f~^:?*\[\\]')
_WIN_DRIVE_RE = re.compile(r'^[A-Za-z]:')

_REPO_LOCKS: dict[str, threading.Lock] = {}
_REPO_LOCKS_GUARD = threading.Lock()


@contextlib.contextmanager
def _repo_write_lock(repo_root: Path):
    """Prevent concurrent mutating handoff operations on the same checkout."""
    key = os.path.normcase(os.path.realpath(os.fspath(repo_root)))
    with _REPO_LOCKS_GUARD:
        lock = _REPO_LOCKS.setdefault(key, threading.Lock())
    if not lock.acquire(blocking=False):
        raise HandoffError(
            'repo_busy',
            'Another handoff operation is already in progress for this repository. Wait for it to finish.',
            status=409,
        )
    try:
        yield
    finally:
        lock.release()

_ALLOWED_OUTER_FILES = frozenset({
    'manifest.json',
    'commits.bundle',
    'staged.patch',
    'unstaged.patch',
    'untracked.tar.gz',
})

# High-precision secret/sensitive file detection (default excluded unless include_secrets=True).
_SECRET_EXTENSIONS = frozenset({
    '.pem', '.key', '.p12', '.pfx', '.jks', '.keystore', '.kdbx',
    '.ppk', '.ovpn', '.pkcs12', '.der',
})
_SSH_KEY_NAMES = frozenset({'id_rsa', 'id_dsa', 'id_ecdsa', 'id_ed25519'})
_AUTH_DOTFILES = frozenset({
    '.npmrc', '.pypirc', '.netrc', '.htpasswd', '.git-credentials',
    '.pgpass', '.dockercfg', '.secrets', '.credentials',
})
_SECRET_DATA_EXTS = frozenset({
    '', '.json', '.yaml', '.yml', '.toml', '.ini', '.cfg', '.conf',
    '.txt', '.xml', '.properties', '.env', '.local', '.bak', '.csv',
})
_CREDENTIAL_STEM_RE = re.compile(
    r'(?:^|[._-])(credentials?|service[_-]?account|private[_-]?key)(?:$|[._-])',
    re.IGNORECASE,
)
_SECRET_STEM_RE = re.compile(
    r'(?:^|[._-])secrets?(?:$|[._-])',
    re.IGNORECASE,
)

# Files inside .git that indicate an in-progress merge, rebase, cherry-pick, revert, or bisect.
_MID_OP_MARKERS: tuple[tuple[str, str], ...] = (
    ('MERGE_HEAD', 'a merge is in progress'),
    ('REBASE_HEAD', 'a rebase is in progress'),
    ('rebase-merge', 'a rebase is in progress'),
    ('rebase-apply', 'a rebase or am is in progress'),
    ('CHERRY_PICK_HEAD', 'a cherry-pick is in progress'),
    ('REVERT_HEAD', 'a revert is in progress'),
    ('BISECT_LOG', 'a bisect is in progress'),
)


class HandoffError(Exception):
    """Structured, actionable failure during handoff inspect, build, verify, or apply."""

    def __init__(self, code: str, message: str, *, status: int = 400, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = dict(details or {})


@dataclass
class BuiltBundle:
    path: Path
    archive_sha256: str
    archive_size: int
    manifest: dict[str, Any]
    transferred_paths: list[str] = field(default_factory=list)


@dataclass
class VerifiedBundle:
    manifest: dict[str, Any]
    staging_dir: Path
    commits_bundle: Path | None
    staged_patch: Path | None
    unstaged_patch: Path | None
    untracked_dir: Path | None


# ---------------------------------------------------------------------------
# Path, branch, URL, and secret validation helpers
# ---------------------------------------------------------------------------


def branch_name_valid(name: str) -> bool:
    """Validate a git branch name (without refs/heads/ prefix)."""
    if not isinstance(name, str) or not name or len(name) > 200 or name in ('@', 'HEAD') or name.startswith('-'):
        return False
    if _BAD_BRANCH_CHARS.search(name) or '..' in name or '@{' in name or name.endswith('.'):
        return False
    parts = name.split('/')
    return all(p and not p.startswith('.') and not p.endswith('.lock') for p in parts)


def sha_valid(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX40_RE.match(value))


def sanitize_remote_url(raw_url: str) -> tuple[str, str]:
    """Return (sanitized_display_url, canonical_identity) without embedded credentials."""
    text = str(raw_url or '').strip()
    if not text:
        return '', ''
    # SCP-style SSH URL: [user@]host:path
    scp = re.match(r'^(?:[^@/\s]+@)?([A-Za-z0-9._-]+):(.+)$', text)
    if scp and '://' not in text and not _WIN_DRIVE_RE.match(text):
        host = scp.group(1).lower()
        path = scp.group(2).strip().lstrip('/').rstrip('/')
        display = f'{host}:{path}'
        canon = f'{host}/{path[:-4] if path.endswith(".git") else path}'.lower()
        return display, canon
    if '://' in text:
        parsed = urlsplit(text)
        host = (parsed.hostname or '').lower()
        port = f':{parsed.port}' if parsed.port else ''
        netloc = f'{host}{port}' if host else ''
        path = (parsed.path or '').rstrip('/')
        display = urlunsplit((parsed.scheme.lower(), netloc, path, '', ''))
        clean_path = path.lstrip('/')
        if clean_path.endswith('.git'):
            clean_path = clean_path[:-4]
        canon = f'{host}/{clean_path}'.lower() if host else clean_path.lower()
        return display, canon
    # Local filesystem remote (e.g. test bare repo path)
    clean = text.rstrip('/')
    if clean.endswith('.git'):
        clean = clean[:-4]
    return text, clean.lower()


def validate_rel_path(rel_path: str) -> PurePosixPath:
    """Validate that a repo-relative path is clean, relative, and cannot escape repo root."""
    if not isinstance(rel_path, str) or not rel_path:
        raise HandoffError('unsafe_path', 'Empty path is not allowed.')
    if '\x00' in rel_path:
        raise HandoffError('unsafe_path', 'Path contains a NUL byte.', details={'path': rel_path})
    if '\\' in rel_path:
        raise HandoffError('unsafe_path', f"Backslash path '{rel_path}' is not allowed.", details={'path': rel_path})
    if rel_path.startswith('/') or _WIN_DRIVE_RE.match(rel_path):
        raise HandoffError('unsafe_path', f"Absolute path '{rel_path}' is not allowed.", details={'path': rel_path})
    parts = rel_path.split('/')
    if any(p in ('', '.', '..') for p in parts):
        raise HandoffError('unsafe_path', f"Path traversal or empty segment in '{rel_path}' is not allowed.",
                           details={'path': rel_path})
    if any(p.lower() == '.git' for p in parts):
        raise HandoffError('unsafe_path', f"Paths inside '.git' ('{rel_path}') are not allowed.",
                           details={'path': rel_path})
    normalized = posixpath.normpath(rel_path)
    if normalized != rel_path or normalized.startswith('..') or normalized.startswith('/'):
        raise HandoffError('unsafe_path', f"Unsafe path '{rel_path}' is not allowed.", details={'path': rel_path})
    return PurePosixPath(rel_path)


def match_secret_path(rel_path: str) -> str | None:
    """Return a non-empty reason if ``rel_path`` matches a default-excluded sensitive file pattern."""
    clean = rel_path.replace('\\', '/').lstrip('/')
    if not clean:
        return None
    parts = [p.lower() for p in clean.split('/') if p]
    if not parts:
        return None
    name = parts[-1]
    if any(seg == '.secrets' for seg in parts[:-1]):
        return 'secrets_directory'
    if len(parts) >= 2 and parts[-2] == '.kube' and name == 'config':
        return 'kube_config'
    if len(parts) >= 2 and parts[-2] == '.docker' and name == 'config.json':
        return 'docker_config'
    if name in ('.env', '.envrc') or name.startswith(('.env.', '.envrc.')):
        return 'dotenv'
    if name in _AUTH_DOTFILES:
        return 'auth_config'
    if name in _SSH_KEY_NAMES or (name.startswith('id_') and name.endswith('_sk') and len(name) >= 6):
        return 'ssh_key'
    if name.endswith('.tfvars'):
        return 'terraform_vars'
    if name.endswith('.tfstate') or '.tfstate.' in name:
        return 'terraform_state'
    _, ext = posixpath.splitext(name)
    if ext in _SECRET_EXTENSIONS:
        return 'private_key_or_cert'
    if ext in ('.secret', '.secrets', '.credentials'):
        return 'secrets_file' if 'secret' in ext else 'credentials_file'
    stem = name[:-len(ext)] if ext else name
    if ext in _SECRET_DATA_EXTS:
        if _CREDENTIAL_STEM_RE.search(stem):
            return 'credentials_file'
        if _SECRET_STEM_RE.search(stem):
            return 'secrets_file'
    return None


def assert_safe_host_file(repo_root: Path, rel_path: str) -> os.stat_result:
    """Ensure ``repo_root / rel_path`` is a regular, non-hardlinked file without symlink traversal."""
    parsed = validate_rel_path(rel_path)
    root_real = os.path.realpath(os.fspath(repo_root))
    cur = repo_root
    for part in parsed.parts[:-1]:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except OSError as exc:
            raise HandoffError('unsafe_path', f"Cannot inspect directory '{cur.relative_to(repo_root)}': {exc}",
                               details={'path': rel_path}) from None
        if stat.S_ISLNK(st.st_mode):
            raise HandoffError('unsafe_path', f"Symlink directory in path '{rel_path}' is not allowed.",
                               details={'path': rel_path, 'kind': 'symlink'})
        if not stat.S_ISDIR(st.st_mode):
            raise HandoffError('unsafe_path', f"Non-directory parent in path '{rel_path}' is not allowed.",
                               details={'path': rel_path})
    target = cur / parsed.parts[-1]
    try:
        st = os.lstat(target)
    except OSError as exc:
        raise HandoffError('unsafe_path', f"Cannot inspect file '{rel_path}': {exc}",
                           details={'path': rel_path}) from None
    if stat.S_ISLNK(st.st_mode):
        raise HandoffError('unsafe_path', f"Symlink '{rel_path}' cannot be packaged in a handoff bundle.",
                           details={'path': rel_path, 'kind': 'symlink'})
    if not stat.S_ISREG(st.st_mode):
        raise HandoffError('unsafe_path', f"Special or non-regular file '{rel_path}' cannot be packaged.",
                           details={'path': rel_path, 'kind': 'special_file'})
    if st.st_nlink > 1:
        raise HandoffError('unsafe_path', f"Hardlinked file '{rel_path}' cannot be packaged.",
                           details={'path': rel_path, 'kind': 'hardlink'})
    parent_real = os.path.realpath(os.fspath(target.parent))
    if parent_real != root_real and not parent_real.startswith(root_real + os.sep):
        raise HandoffError('unsafe_path', f"Path '{rel_path}' escapes the repository root.",
                           details={'path': rel_path, 'kind': 'escape'})
    return st


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open('rb') as handle:
        while True:
            chunk = handle.read(READ_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


# ---------------------------------------------------------------------------
# Git subprocess execution helpers (binary-safe, no universal-newline mangling)
# ---------------------------------------------------------------------------


def _git_env() -> dict[str, str]:
    env = strip_pyinstaller_env(dict(os.environ))
    env.update({
        'GIT_TERMINAL_PROMPT': '0',
        'GIT_ASKPASS': '',
        'SSH_ASKPASS': '',
        'LC_ALL': 'C',
    })
    return env


def _git_bytes(args: list[str], cwd: Path, *, timeout: int = GIT_TIMEOUT) -> subprocess.CompletedProcess[bytes]:
    git = shutil.which('git')
    if not git:
        raise HandoffError('no_git', "git isn't installed on this machine.", status=503)
    try:
        return subprocess.run(
            [git, *args],
            cwd=os.fspath(cwd),
            env=_git_env(),
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise HandoffError('git_failed', f'git {args[0]} timed out after {timeout}s.', status=504) from None


def _git_bytes_bounded(
    args: list[str],
    cwd: Path,
    *,
    max_bytes: int,
    label: str,
    timeout: int | float = GIT_TIMEOUT,
) -> bytes:
    """Run git and stream stdout up to ``max_bytes`` bytes, terminating early if exceeded or stalled."""
    git = shutil.which('git')
    if not git:
        raise HandoffError('no_git', "git isn't installed on this machine.", status=503)
    cmd_label = args[0] if args else 'command'
    chunks: list[bytes] = []
    total = 0
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryFile() as stderr_file:
        proc = subprocess.Popen(
            [git, *args],
            cwd=os.fspath(cwd),
            env=_git_env(),
            stdout=subprocess.PIPE,
            stderr=stderr_file,
        )
        assert proc.stdout is not None
        timed_out = threading.Event()

        def _kill_on_timeout() -> None:
            if proc.poll() is not None:
                return
            timed_out.set()
            with contextlib.suppress(OSError):
                proc.kill()

        watchdog = threading.Timer(timeout, _kill_on_timeout)
        watchdog.daemon = True
        watchdog.start()
        try:
            stdout_fd = proc.stdout.fileno()
            while True:
                if timed_out.is_set() or time.monotonic() > deadline:
                    timed_out.set()
                    with contextlib.suppress(OSError):
                        proc.kill()
                    proc.wait()
                    raise HandoffError('git_failed', f'git {cmd_label} timed out after {timeout}s.', status=504)
                chunk = os.read(stdout_fd, READ_CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    watchdog.cancel()
                    with contextlib.suppress(OSError):
                        proc.kill()
                    proc.wait()
                    raise HandoffError(
                        'bundle_too_large',
                        f'{label} exceeds the {max_bytes}-byte bundle cap.',
                        status=413,
                        details={'label': label, 'limit': max_bytes},
                    )
                chunks.append(chunk)
            if timed_out.is_set():
                proc.wait()
                raise HandoffError('git_failed', f'git {cmd_label} timed out after {timeout}s.', status=504)
            remaining = max(0.05, deadline - time.monotonic())
            try:
                rc = proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                timed_out.set()
                with contextlib.suppress(OSError):
                    proc.kill()
                proc.wait()
                raise HandoffError('git_failed', f'git {cmd_label} timed out after {timeout}s.', status=504) from None
            watchdog.cancel()
            if timed_out.is_set():
                raise HandoffError('git_failed', f'git {cmd_label} timed out after {timeout}s.', status=504)
        finally:
            watchdog.cancel()
            with contextlib.suppress(OSError):
                proc.stdout.close()
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.kill()
                with contextlib.suppress(OSError):
                    proc.wait()
        if rc != 0:
            stderr_file.seek(0)
            err_text = stderr_file.read(4096).decode('utf-8', errors='replace').strip()
            raise HandoffError('git_failed', f'Failed to build {label}: {err_text or f"exit code {rc}"}')
    return b''.join(chunks)


def _git_text(args: list[str], cwd: Path, *, timeout: int = GIT_TIMEOUT) -> subprocess.CompletedProcess[str]:
    done = _git_bytes(args, cwd, timeout=timeout)
    return subprocess.CompletedProcess(
        args=done.args,
        returncode=done.returncode,
        stdout=done.stdout.decode('utf-8', errors='replace'),
        stderr=done.stderr.decode('utf-8', errors='replace'),
    )


def _git_ok(args: list[str], cwd: Path, what: str, *, status: int = 500, code: str = 'git_failed') -> str:
    done = _git_text(args, cwd)
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or '').strip()[-1500:]
        raise HandoffError(code, f'{what} failed: {detail or f"exit code {done.returncode}"}', status=status)
    return done.stdout.strip()


def _resolve_repo_root(repo_path: Path) -> Path:
    if not repo_path.exists() or not repo_path.is_dir():
        raise HandoffError('not_a_git_repo', f"'{repo_path}' is not an existing directory.", status=400)
    done = _git_text(['rev-parse', '--is-inside-work-tree'], repo_path)
    if done.returncode != 0 or done.stdout.strip() != 'true':
        raise HandoffError('not_a_git_repo', f"'{repo_path}' is not a git working tree.", status=400)
    top = _git_ok(['rev-parse', '--show-toplevel'], repo_path, 'git rev-parse --show-toplevel', status=400,
                  code='not_a_git_repo')
    return Path(top).resolve()


def _git_dir(repo_root: Path) -> Path:
    raw = _git_ok(['rev-parse', '--git-dir'], repo_root, 'git rev-parse --git-dir')
    path = Path(raw)
    return path.resolve() if path.is_absolute() else (repo_root / path).resolve()


def _git_common_dir(repo_root: Path) -> Path:
    raw = _git_ok(['rev-parse', '--git-common-dir'], repo_root, 'git rev-parse --git-common-dir')
    path = Path(raw)
    return path.resolve() if path.is_absolute() else (repo_root / path).resolve()


def _check_repo_operation_state(repo_root: Path) -> tuple[str, str]:
    """Verify repo is on a named branch with commits and not mid-merge/rebase/etc.
    Returns ``(branch_name, head_sha)``."""
    gdir = _git_dir(repo_root)
    for marker, desc in _MID_OP_MARKERS:
        if (gdir / marker).exists():
            raise HandoffError(
                'invalid_repo_state',
                f'Cannot transfer while {desc}. Finish or abort it first.',
                status=409,
                details={'state': marker},
            )
    unmerged = _git_bytes(['ls-files', '--unmerged', '-z'], repo_root)
    if unmerged.returncode == 0 and unmerged.stdout:
        raise HandoffError(
            'invalid_repo_state',
            'Repository has unresolved merge conflicts in the index. Resolve them first.',
            status=409,
            details={'state': 'unmerged'},
        )
    sym = _git_text(['symbolic-ref', '-q', '--short', 'HEAD'], repo_root)
    if sym.returncode != 0 or not sym.stdout.strip():
        raise HandoffError(
            'invalid_repo_state',
            'Repository is in a detached HEAD state. Check out a named branch before transferring.',
            status=409,
            details={'state': 'detached_head'},
        )
    branch = sym.stdout.strip()
    if not branch_name_valid(branch):
        raise HandoffError('invalid_repo_state', f"Branch name '{branch}' is not valid.", status=400)
    head = _git_text(['rev-parse', '--verify', '--quiet', 'HEAD^{commit}'], repo_root)
    if head.returncode != 0 or not sha_valid(head.stdout.strip()):
        raise HandoffError(
            'invalid_repo_state',
            'Repository has no commits yet. Make an initial commit before transferring.',
            status=409,
            details={'state': 'unborn_head'},
        )
    return branch, head.stdout.strip()


def _repo_identity(repo_root: Path) -> dict[str, Any]:
    origin_done = _git_text(['remote', 'get-url', 'origin'], repo_root)
    origin_raw = origin_done.stdout.strip() if origin_done.returncode == 0 else ''
    origin_url, origin_canonical = sanitize_remote_url(origin_raw)
    roots_done = _git_text(['rev-list', '--max-parents=0', 'HEAD'], repo_root)
    root_commits = sorted(
        line.strip() for line in (roots_done.stdout or '').splitlines() if sha_valid(line.strip())
    ) if roots_done.returncode == 0 else []
    return {
        'name': repo_root.name,
        'origin_url': origin_url,
        'origin_canonical': origin_canonical,
        'root_commits': root_commits,
    }


def _all_root_commits(repo_root: Path) -> set[str]:
    done = _git_text(['rev-list', '--max-parents=0', '--all'], repo_root)
    if done.returncode != 0:
        return set()
    return {line.strip() for line in done.stdout.splitlines() if sha_valid(line.strip())}


def _is_shallow(repo_root: Path) -> bool:
    done = _git_text(['rev-parse', '--is-shallow-repository'], repo_root)
    return done.returncode == 0 and done.stdout.strip() == 'true'


def _commit_exists(repo_root: Path, sha: str) -> bool:
    if not sha_valid(sha):
        return False
    return _git_bytes(['cat-file', '-e', f'{sha}^{{commit}}'], repo_root).returncode == 0


def _is_ancestor(repo_root: Path, ancestor: str, descendant: str) -> bool:
    if not sha_valid(ancestor) or not sha_valid(descendant):
        return False
    return _git_bytes(['merge-base', '--is-ancestor', ancestor, descendant], repo_root).returncode == 0


def _commit_count(repo_root: Path, base_sha: str, head_sha: str) -> int:
    spec = f'{base_sha}..{head_sha}' if base_sha else head_sha
    done = _git_text(['rev-list', '--count', spec], repo_root)
    if done.returncode != 0:
        return 0
    try:
        return int(done.stdout.strip() or '0')
    except ValueError:
        return 0


def _commit_summaries(repo_root: Path, base_sha: str, head_sha: str, *, limit: int = 50) -> list[dict[str, str]]:
    if base_sha and base_sha == head_sha:
        return []
    spec = f'{base_sha}..{head_sha}' if base_sha else head_sha
    done = _git_text(['log', f'-n{limit}', '--format=%H%x1f%s', spec], repo_root)
    if done.returncode != 0:
        return []
    out: list[dict[str, str]] = []
    for line in done.stdout.splitlines():
        sha, _, subject = line.partition('\x1f')
        if sha_valid(sha):
            out.append({'sha': sha, 'subject': subject[:200]})
    return out


def _branch_tip(repo_root: Path, branch: str) -> str | None:
    if not branch_name_valid(branch):
        return None
    done = _git_text(['rev-parse', '--verify', '--quiet', f'refs/heads/{branch}^{{commit}}'], repo_root)
    sha = done.stdout.strip()
    return sha if done.returncode == 0 and sha_valid(sha) else None


def _branch_other_worktree(repo_root: Path, branch: str) -> str | None:
    """Return another worktree's path if ``refs/heads/<branch>`` is checked out elsewhere."""
    done = _git_text(['worktree', 'list', '--porcelain'], repo_root)
    if done.returncode != 0:
        return None
    target_ref = f'refs/heads/{branch}'
    resolved_self = os.path.realpath(os.fspath(repo_root))
    current_wt = ''
    for raw_line in done.stdout.splitlines():
        line = raw_line.strip()
        if line.startswith('worktree '):
            current_wt = line[len('worktree '):].strip()
        elif line.startswith('branch ') and current_wt:
            ref = line[len('branch '):].strip()
            if ref == target_ref and os.path.realpath(current_wt) != resolved_self:
                return current_wt
        elif not line:
            current_wt = ''
    return None


def _parse_porcelain_z(raw: bytes) -> list[dict[str, str]]:
    """Parse ``git status --porcelain=v1 -uall -z`` into entries."""
    if not raw:
        return []
    tokens = raw.split(b'\x00')
    entries: list[dict[str, str]] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        idx += 1
        if not tok:
            continue
        text = tok.decode('utf-8', errors='surrogateescape')
        if len(text) < 3:
            continue
        xy = text[:2]
        path = text[3:]
        orig_path = ''
        if xy[0] in ('R', 'C') or xy[1] in ('R', 'C'):
            if idx < len(tokens):
                orig_path = tokens[idx].decode('utf-8', errors='surrogateescape')
                idx += 1
        entries.append({'status': xy, 'path': path, 'orig_path': orig_path})
    return entries


def _parse_name_status_z(raw: bytes) -> list[dict[str, str]]:
    """Parse ``git diff --name-status -z`` into [{status, path, (orig_path)}]."""
    if not raw:
        return []
    tokens = [t.decode('utf-8', errors='surrogateescape') for t in raw.split(b'\x00')]
    entries: list[dict[str, str]] = []
    idx = 0
    while idx < len(tokens):
        status = tokens[idx]
        idx += 1
        if not status:
            continue
        code = status[0]
        if code in ('R', 'C'):
            if idx + 1 >= len(tokens):
                break
            old_path = tokens[idx]
            new_path = tokens[idx + 1]
            idx += 2
            entries.append({'status': code, 'path': new_path, 'orig_path': old_path})
        else:
            if idx >= len(tokens):
                break
            path = tokens[idx]
            idx += 1
            entries.append({'status': code, 'path': path})
    return entries


def _parse_nul_paths(raw: bytes) -> list[str]:
    if not raw:
        return []
    return [t.decode('utf-8', errors='surrogateescape') for t in raw.split(b'\x00') if t]


def _resolve_base_commit(
    repo_root: Path,
    branch: str,
    head_sha: str,
    *,
    base_ref: str | None = None,
    known_target_commits: list[str] | None = None,
    target_branch_sha: str | None = None,
) -> str:
    """Choose the base commit SHA for the git bundle (or '' for a full-branch bundle)."""
    if target_branch_sha:
        if not sha_valid(target_branch_sha):
            raise HandoffError('invalid_repo_state', 'Target branch commit SHA is invalid.', status=400)
        if not _commit_exists(repo_root, target_branch_sha) or not _is_ancestor(repo_root, target_branch_sha, head_sha):
            raise HandoffError(
                'branch_diverged',
                f"Target branch '{branch}' has diverged from this machine's '{branch}' "
                f'(target is at {target_branch_sha[:10]}). Reconcile or switch branches before transferring.',
                status=409,
                details={'branch': branch, 'target_branch_sha': target_branch_sha, 'head_sha': head_sha},
            )
        return target_branch_sha

    if base_ref is not None:
        done = _git_text(['rev-parse', '--verify', '--quiet', f'{base_ref}^{{commit}}'], repo_root)
        if done.returncode != 0 or not sha_valid(done.stdout.strip()):
            raise HandoffError('missing_base_commit', f"Base reference '{base_ref}' could not be resolved.", status=400)
        base_sha = done.stdout.strip()
        if not _is_ancestor(repo_root, base_sha, head_sha):
            raise HandoffError(
                'branch_diverged',
                f"Base reference '{base_ref}' ({base_sha[:10]}) is not an ancestor of HEAD ({head_sha[:10]}).",
                status=409,
            )
        return base_sha

    if known_target_commits:
        ancestors = [
            sha for sha in dict.fromkeys(known_target_commits)
            if sha_valid(sha) and _commit_exists(repo_root, sha) and _is_ancestor(repo_root, sha, head_sha)
        ]
        if ancestors:
            return min(ancestors, key=lambda sha: _commit_count(repo_root, sha, head_sha))

    # Standalone fallback: pick closest remote-tracking ancestor (or main/master for a feature branch).
    candidates: list[str] = []
    for ref in ('@{upstream}', f'refs/remotes/origin/{branch}', 'refs/remotes/origin/HEAD',
                'refs/remotes/origin/main', 'refs/remotes/origin/master'):
        done = _git_text(['rev-parse', '--verify', '--quiet', f'{ref}^{{commit}}'], repo_root)
        if done.returncode == 0 and sha_valid(done.stdout.strip()):
            candidates.append(done.stdout.strip())
    remotes_done = _git_text(['for-each-ref', '--count=32', '--format=%(objectname)', 'refs/remotes'], repo_root)
    if remotes_done.returncode == 0:
        for line in remotes_done.stdout.splitlines():
            sha = line.strip()
            if sha_valid(sha):
                candidates.append(sha)
    for local_default in ('main', 'master'):
        if local_default != branch:
            tip = _branch_tip(repo_root, local_default)
            if tip:
                candidates.append(tip)

    merge_bases: list[str] = []
    for sha in dict.fromkeys(candidates):
        if sha == head_sha:
            return head_sha
        mb_done = _git_text(['merge-base', head_sha, sha], repo_root)
        mb = mb_done.stdout.strip()
        if mb_done.returncode == 0 and sha_valid(mb) and _is_ancestor(repo_root, mb, head_sha):
            merge_bases.append(mb)
    if merge_bases:
        return min(dict.fromkeys(merge_bases), key=lambda sha: _commit_count(repo_root, sha, head_sha))
    return ''


def _parse_diff_raw_z(raw: bytes) -> list[dict[str, str]]:
    """Parse ``git diff --raw --no-abbrev -z`` into entries with modes, SHAs, status, and paths."""
    if not raw:
        return []
    tokens = [t.decode('utf-8', errors='surrogateescape') for t in raw.split(b'\x00')]
    entries: list[dict[str, str]] = []
    idx = 0
    while idx < len(tokens):
        meta = tokens[idx]
        idx += 1
        if not meta or not meta.startswith(':'):
            continue
        fields = meta[1:].split()
        if len(fields) < 5:
            continue
        old_mode, new_mode, old_sha, new_sha, status = fields[:5]
        code = status[0]
        if code in ('R', 'C'):
            if idx + 1 >= len(tokens):
                break
            old_path = tokens[idx]
            new_path = tokens[idx + 1]
            idx += 2
            entries.append({
                'status': code,
                'path': new_path,
                'orig_path': old_path,
                'old_mode': old_mode,
                'new_mode': new_mode,
                'old_sha': old_sha,
                'new_sha': new_sha,
            })
        else:
            if idx >= len(tokens):
                break
            path = tokens[idx]
            idx += 1
            entries.append({
                'status': code,
                'path': path,
                'old_mode': old_mode,
                'new_mode': new_mode,
                'old_sha': old_sha,
                'new_sha': new_sha,
            })
    return entries


def _git_blob_sizes(repo_root: Path, shas: list[str]) -> dict[str, int]:
    """Query git object sizes in a single ``cat-file --batch-check`` invocation."""
    unique = [sha for sha in dict.fromkeys(shas) if sha_valid(sha) and sha != _ZERO_SHA]
    if not unique:
        return {}
    git = shutil.which('git')
    if not git:
        raise HandoffError('no_git', "git isn't installed on this machine.", status=503)
    payload = ('\n'.join(unique) + '\n').encode('ascii')
    try:
        done = subprocess.run(
            [git, 'cat-file', '--batch-check=%(objectsize)'],
            cwd=os.fspath(repo_root),
            env=_git_env(),
            input=payload,
            capture_output=True,
            timeout=GIT_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise HandoffError('git_failed', f'git cat-file timed out after {GIT_TIMEOUT}s.', status=504) from None
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or b'').decode('utf-8', errors='replace').strip()[-800:]
        raise HandoffError('git_failed', f'Failed to inspect git blob sizes: {detail or f"exit code {done.returncode}"}')
    lines = done.stdout.decode('utf-8', errors='replace').splitlines()
    sizes: dict[str, int] = {}
    for sha, line in zip(unique, lines, strict=False):
        text = line.strip()
        if text.isdigit():
            sizes[sha] = int(text)
    return sizes


def _check_tracked_diff_sizes(
    repo_root: Path,
    staged_entries: list[dict[str, str]],
    unstaged_entries: list[dict[str, str]],
    *,
    max_file_bytes: int,
    max_bundle_bytes: int,
) -> None:
    """Enforce per-file and total size caps before running ``git diff --binary``."""
    shas_to_query: list[str] = []
    for entry in staged_entries:
        if entry.get('old_mode') != '160000' and entry.get('old_sha') not in (None, '', _ZERO_SHA):
            shas_to_query.append(entry['old_sha'])
        if entry.get('new_mode') != '160000' and entry.get('new_sha') not in (None, '', _ZERO_SHA):
            shas_to_query.append(entry['new_sha'])
    for entry in unstaged_entries:
        if entry.get('old_mode') != '160000' and entry.get('old_sha') not in (None, '', _ZERO_SHA):
            shas_to_query.append(entry['old_sha'])

    blob_sizes = _git_blob_sizes(repo_root, shas_to_query)
    tracked_raw_total = 0

    for entry in staged_entries:
        old_size = blob_sizes.get(entry['old_sha'], 0) if entry.get('old_mode') != '160000' else 0
        new_size = blob_sizes.get(entry['new_sha'], 0) if entry.get('new_mode') != '160000' else 0
        size = max(old_size, new_size)
        if size > max_file_bytes:
            raise HandoffError(
                'file_too_large',
                f"Staged file '{entry['path']}' ({size} bytes) exceeds the per-file limit ({max_file_bytes} bytes).",
                status=413,
                details={'path': entry['path'], 'size': size, 'limit': max_file_bytes, 'scope': 'staged'},
            )
        tracked_raw_total += size
        if tracked_raw_total > max_bundle_bytes:
            raise HandoffError(
                'bundle_too_large',
                f'Tracked changes exceed the total bundle cap ({max_bundle_bytes} bytes).',
                status=413,
                details={'size': tracked_raw_total, 'limit': max_bundle_bytes},
            )

    for entry in unstaged_entries:
        old_size = blob_sizes.get(entry['old_sha'], 0) if entry.get('old_mode') != '160000' else 0
        wt_size = 0
        if entry.get('status') != 'D' and entry.get('new_mode') != '160000':
            try:
                parsed = validate_rel_path(entry['path'])
                wt_size = os.lstat(repo_root / parsed).st_size
            except (HandoffError, OSError):
                wt_size = 0
        size = max(old_size, wt_size)
        if size > max_file_bytes:
            raise HandoffError(
                'file_too_large',
                f"Modified file '{entry['path']}' ({size} bytes) exceeds the per-file limit ({max_file_bytes} bytes).",
                status=413,
                details={'path': entry['path'], 'size': size, 'limit': max_file_bytes, 'scope': 'unstaged'},
            )
        tracked_raw_total += size
        if tracked_raw_total > max_bundle_bytes:
            raise HandoffError(
                'bundle_too_large',
                f'Tracked changes exceed the total bundle cap ({max_bundle_bytes} bytes).',
                status=413,
                details={'size': tracked_raw_total, 'limit': max_bundle_bytes},
            )


def _public_diff_entry(entry: dict[str, str]) -> dict[str, str]:
    out = {'status': entry['status'], 'path': entry['path']}
    if entry.get('orig_path'):
        out['orig_path'] = entry['orig_path']
    return out


def _collect_tracked_diffs(
    repo_root: Path,
    *,
    include_secrets: bool,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_bundle_bytes: int = DEFAULT_MAX_BUNDLE_BYTES,
) -> tuple[list[dict[str, str]], list[dict[str, str]], list[dict[str, Any]], bytes, bytes]:
    """Collect staged and unstaged tracked changes, filtering secret paths by default."""
    staged_raw = _git_bytes(['-c', 'core.quotePath=false', 'diff', '--cached', '--raw', '--no-abbrev', '-z'], repo_root)
    if staged_raw.returncode != 0:
        raise HandoffError('git_failed', 'Failed to inspect staged changes.')
    unstaged_raw = _git_bytes(['-c', 'core.quotePath=false', 'diff', '--raw', '--no-abbrev', '-z'], repo_root)
    if unstaged_raw.returncode != 0:
        raise HandoffError('git_failed', 'Failed to inspect unstaged changes.')

    staged_all = _parse_diff_raw_z(staged_raw.stdout)
    unstaged_all = _parse_diff_raw_z(unstaged_raw.stdout)

    excluded_files: list[dict[str, Any]] = []
    staged_exclude_paths: list[str] = []
    unstaged_exclude_paths: list[str] = []
    staged_kept_raw: list[dict[str, str]] = []
    unstaged_kept_raw: list[dict[str, str]] = []

    def _check_entry(entry: dict[str, str], scope: str, excl_list: list[str], kept_list: list[dict[str, str]]) -> None:
        paths = [entry['path']] + ([entry['orig_path']] if entry.get('orig_path') else [])
        reason = None
        secret_path = ''
        for p in paths:
            matched = match_secret_path(p)
            if matched:
                reason = matched
                secret_path = p
                break
        if reason and not include_secrets:
            excl_list.extend(paths)
            excluded_files.append({'path': secret_path, 'reason': reason, 'scope': scope})
        else:
            kept_list.append(entry)

    for entry in staged_all:
        _check_entry(entry, 'staged', staged_exclude_paths, staged_kept_raw)
    for entry in unstaged_all:
        _check_entry(entry, 'unstaged', unstaged_exclude_paths, unstaged_kept_raw)

    _check_tracked_diff_sizes(
        repo_root,
        staged_kept_raw,
        unstaged_kept_raw,
        max_file_bytes=max_file_bytes,
        max_bundle_bytes=max_bundle_bytes,
    )

    base_diff_args = [
        '-c', 'core.autocrlf=false',
        '-c', 'core.safecrlf=false',
        '-c', 'core.quotePath=false',
        'diff',
        '--binary',
        '--full-index',
        '--no-ext-diff',
        '--no-color',
    ]
    if staged_kept_raw:
        args = [*base_diff_args, '--cached', '--', '.']
        for p in dict.fromkeys(staged_exclude_paths):
            args.append(f':(literal,exclude){p}')
        staged_patch = _git_bytes_bounded(args, repo_root, max_bytes=max_bundle_bytes, label='staged.patch')
    else:
        staged_patch = b''

    if unstaged_kept_raw:
        args = [*base_diff_args, '--', '.']
        for p in dict.fromkeys(unstaged_exclude_paths):
            args.append(f':(literal,exclude){p}')
        unstaged_patch = _git_bytes_bounded(
            args,
            repo_root,
            max_bytes=max(0, max_bundle_bytes - len(staged_patch)),
            label='unstaged.patch',
        )
    else:
        unstaged_patch = b''

    staged_kept = [_public_diff_entry(e) for e in staged_kept_raw]
    unstaged_kept = [_public_diff_entry(e) for e in unstaged_kept_raw]
    return staged_kept, unstaged_kept, excluded_files, staged_patch, unstaged_patch


def _list_untracked(repo_root: Path) -> list[str]:
    done = _git_bytes(['-c', 'core.quotePath=false', 'ls-files', '--others', '--exclude-standard', '-z'], repo_root)
    if done.returncode != 0:
        raise HandoffError('git_failed', 'Failed to list untracked files.')
    return sorted(_parse_nul_paths(done.stdout))


def _list_all_untracked(repo_root: Path) -> list[str]:
    """List all untracked files in ``repo_root``, including gitignored paths."""
    done = _git_bytes(['-c', 'core.quotePath=false', 'ls-files', '--others', '-z'], repo_root)
    if done.returncode != 0:
        raise HandoffError('git_failed', 'Failed to list untracked files.')
    return sorted(_parse_nul_paths(done.stdout))


def _check_for_special_untracked_nodes(repo_root: Path) -> None:
    """Reject non-ignored FIFOs, sockets, and device nodes that ``git ls-files`` omits."""
    ignored_done = _git_bytes(
        ['-c', 'core.quotePath=false', 'ls-files', '--others', '--ignored', '--exclude-standard', '--directory', '-z'],
        repo_root,
    )
    ignored_dirs: set[str] = set()
    if ignored_done.returncode == 0:
        for rel in _parse_nul_paths(ignored_done.stdout):
            if rel.endswith('/'):
                ignored_dirs.add(rel.rstrip('/'))

    specials: list[tuple[str, int]] = []
    stack: list[tuple[Path, str]] = [(repo_root, '')]
    while stack:
        cur_dir, rel_prefix = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    name = entry.name
                    if name == '.git':
                        continue
                    rel = f'{rel_prefix}/{name}' if rel_prefix else name
                    try:
                        st = os.lstat(entry.path)
                    except OSError:
                        continue
                    mode = st.st_mode
                    if stat.S_ISDIR(mode):
                        if rel not in ignored_dirs:
                            stack.append((Path(entry.path), rel))
                    elif stat.S_ISFIFO(mode) or stat.S_ISCHR(mode) or stat.S_ISBLK(mode) or stat.S_ISSOCK(mode):
                        specials.append((rel, mode))
        except OSError:
            continue

    if not specials:
        return
    # Ignore any special node that matches .gitignore.
    payload = b'\x00'.join(rel.encode('utf-8', errors='surrogateescape') for rel, _ in specials) + b'\x00'
    git = shutil.which('git')
    ignored_specials: set[str] = set()
    if git:
        chk = subprocess.run(
            [git, '-c', 'core.quotePath=false', 'check-ignore', '--stdin', '-z'],
            cwd=os.fspath(repo_root),
            env=_git_env(),
            input=payload,
            capture_output=True,
            timeout=GIT_TIMEOUT,
        )
        if chk.returncode == 0:
            ignored_specials = set(_parse_nul_paths(chk.stdout))
    for rel, _ in specials:
        if rel not in ignored_specials:
            raise HandoffError(
                'unsafe_path',
                f"Special file or device node '{rel}' cannot be packaged in a handoff bundle.",
                details={'path': rel, 'kind': 'device_node'},
            )


def _split_diff_git_header(rest: bytes) -> list[str]:
    """Extract the two paths from ``diff --git <a/path> <b/path>`` (handles quoted paths)."""
    paths: list[str] = []
    i = 0
    n = len(rest)
    while i < n and len(paths) < 2:
        while i < n and rest[i] == ord(' '):
            i += 1
        if i >= n:
            break
        if rest[i] == ord('"'):
            j = i + 1
            while j < n:
                if rest[j] == ord('\\') and j + 1 < n:
                    j += 2
                    continue
                if rest[j] == ord('"'):
                    j += 1
                    break
                j += 1
            paths.append(_unquote_git_path(rest[i:j]))
            i = j
        else:
            # For unquoted paths with possible spaces, split around " b/" when finding the first path.
            if len(paths) == 0:
                sep = rest.find(b' b/', i)
                if sep != -1:
                    paths.append(_unquote_git_path(rest[i:sep]))
                    i = sep + 1
                    continue
            end = rest.find(b' ', i)
            if end == -1 or len(paths) == 1:
                paths.append(_unquote_git_path(rest[i:]))
                i = n
            else:
                paths.append(_unquote_git_path(rest[i:end]))
                i = end + 1
    return paths


def _validate_patch_paths(patch_bytes: bytes, label: str, *, secrets_permitted: bool = True) -> None:
    """Defense-in-depth check that patch headers contain no traversal, absolute, .git, or disallowed secret paths."""
    if not patch_bytes:
        return

    def _check_path(raw_text: str) -> None:
        text = raw_text[2:] if raw_text.startswith(('a/', 'b/')) else raw_text
        validate_rel_path(text)
        if not secrets_permitted and match_secret_path(text):
            raise HandoffError(
                'unsafe_path',
                f"Sensitive file '{text}' in {label} is not permitted unless include_secrets is enabled.",
                details={'path': text, 'kind': 'secret'},
            )

    in_header = True
    for raw_line in patch_bytes.splitlines():
        if raw_line.startswith(b'diff --git '):
            in_header = True
            for p in _split_diff_git_header(raw_line[len(b'diff --git '):].strip()):
                _check_path(p)
            continue
        if raw_line.startswith(b'@@ ') or raw_line == b'GIT binary patch':
            in_header = False
            continue
        if not in_header:
            continue
        if raw_line.startswith((b'+++ ', b'--- ')):
            target = raw_line[4:].split(b'\t', 1)[0].strip()
            if target == b'/dev/null':
                continue
            _check_path(_unquote_git_path(target))
        elif raw_line.startswith((b'rename from ', b'rename to ', b'copy from ', b'copy to ')):
            parts = raw_line.split(b' ', 2)
            if len(parts) == 3:
                _check_path(_unquote_git_path(parts[2].strip()))


def _unquote_git_path(raw: bytes) -> str:
    if len(raw) >= 2 and raw[0:1] == b'"' and raw[-1:] == b'"':
        inner = raw[1:-1]
        out = bytearray()
        i = 0
        while i < len(inner):
            b = inner[i]
            if b == ord('\\') and i + 1 < len(inner):
                nxt = inner[i + 1]
                escapes = {
                    ord('n'): ord('\n'),
                    ord('r'): ord('\r'),
                    ord('t'): ord('\t'),
                    ord('\\'): ord('\\'),
                    ord('"'): ord('"'),
                }
                if nxt in escapes:
                    out.append(escapes[nxt])
                    i += 2
                elif i + 3 < len(inner) and all(ord('0') <= inner[j] <= ord('7') for j in range(i + 1, i + 4)):
                    out.append(int(inner[i + 1:i + 4].decode('ascii'), 8))
                    i += 4
                else:
                    out.append(nxt)
                    i += 2
            else:
                out.append(b)
                i += 1
        return out.decode('utf-8', errors='surrogateescape')
    return raw.decode('utf-8', errors='surrogateescape')


# ---------------------------------------------------------------------------
# Inspection APIs (Sender & Receiver)
# ---------------------------------------------------------------------------


def inspect_repo(
    repo_path: Path,
    *,
    include_secrets: bool = False,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_bundle_bytes: int = DEFAULT_MAX_BUNDLE_BYTES,
    known_target_commits: list[str] | None = None,
    target_branch_sha: str | None = None,
) -> dict[str, Any]:
    """Read-only preview of a sender repository's transferable state."""
    root = _resolve_repo_root(repo_path)
    blockers: list[dict[str, str]] = []
    branch = ''
    head_sha = ''
    try:
        branch, head_sha = _check_repo_operation_state(root)
    except HandoffError as exc:
        blockers.append({'code': exc.code, 'message': exc.message})

    identity = _repo_identity(root) if head_sha else {
        'name': root.name, 'origin_url': '', 'origin_canonical': '', 'root_commits': [],
    }

    base_head_sha = ''
    commit_count = 0
    commits: list[dict[str, str]] = []
    if head_sha:
        try:
            base_head_sha = _resolve_base_commit(
                root, branch, head_sha,
                known_target_commits=known_target_commits,
                target_branch_sha=target_branch_sha,
            )
            commit_count = 0 if base_head_sha == head_sha else _commit_count(root, base_head_sha, head_sha)
            commits = _commit_summaries(root, base_head_sha, head_sha)
        except HandoffError as exc:
            blockers.append({'code': exc.code, 'message': exc.message})

    staged_files: list[dict[str, str]] = []
    unstaged_files: list[dict[str, str]] = []
    excluded_files: list[dict[str, Any]] = []
    staged_bytes = 0
    unstaged_bytes = 0
    if head_sha:
        try:
            staged_files, unstaged_files, excluded_files, sp, up = _collect_tracked_diffs(
                root,
                include_secrets=include_secrets,
                max_file_bytes=max_file_bytes,
                max_bundle_bytes=max_bundle_bytes,
            )
            staged_bytes = len(sp)
            unstaged_bytes = len(up)
        except HandoffError as exc:
            blockers.append({'code': exc.code, 'message': exc.message})

    untracked_files: list[dict[str, Any]] = []
    untracked_bytes = 0
    try:
        _check_for_special_untracked_nodes(root)
    except HandoffError as exc:
        blockers.append({'code': exc.code, 'message': exc.message})
    for rel in _list_untracked(root):
        try:
            st = assert_safe_host_file(root, rel)
        except HandoffError as exc:
            blockers.append({'code': exc.code, 'message': exc.message})
            continue
        reason = match_secret_path(rel)
        if reason and not include_secrets:
            excluded_files.append({'path': rel, 'reason': reason, 'scope': 'untracked', 'size': st.st_size})
            continue
        if st.st_size > max_file_bytes:
            blockers.append({
                'code': 'file_too_large',
                'message': f"Untracked file '{rel}' is {st.st_size} bytes, exceeding the {max_file_bytes}-byte limit.",
            })
            continue
        untracked_bytes += st.st_size
        untracked_files.append({'path': rel, 'size': st.st_size})

    estimated_bytes = staged_bytes + unstaged_bytes + untracked_bytes
    if estimated_bytes > max_bundle_bytes:
        blockers.append({
            'code': 'bundle_too_large',
            'message': f'Transfer payload ({estimated_bytes} bytes) exceeds the {max_bundle_bytes}-byte bundle cap.',
        })

    return {
        'path': str(root),
        'repo': identity,
        'branch': branch,
        'head_sha': head_sha,
        'base_head_sha': base_head_sha,
        'commit_count': commit_count,
        'commits': commits,
        'staged': staged_files,
        'unstaged': unstaged_files,
        'untracked': untracked_files,
        'excluded_secrets': excluded_files,
        'include_secrets': include_secrets,
        'estimated_bytes': estimated_bytes,
        'limits': {'max_file_bytes': max_file_bytes, 'max_bundle_bytes': max_bundle_bytes},
        'ready': len(blockers) == 0,
        'blockers': blockers,
    }


def _known_target_commits(repo_root: Path, expected_branch: str | None = None) -> list[str]:
    """Collect commit SHAs already present in target repo so sender can build a minimal bundle."""
    shas: list[str] = []
    head_done = _git_text(['rev-parse', '--verify', '--quiet', 'HEAD^{commit}'], repo_root)
    if head_done.returncode == 0 and sha_valid(head_done.stdout.strip()):
        shas.append(head_done.stdout.strip())
    if expected_branch:
        tip = _branch_tip(repo_root, expected_branch)
        if tip:
            shas.append(tip)
    refs_done = _git_text(
        ['for-each-ref', '--sort=-committerdate', '--count=60', '--format=%(objectname)', 'refs/heads', 'refs/remotes'],
        repo_root,
    )
    if refs_done.returncode == 0:
        for line in refs_done.stdout.splitlines():
            sha = line.strip()
            if sha_valid(sha):
                shas.append(sha)
    return list(dict.fromkeys(shas))


def inspect_target_repo(
    repo_path: Path,
    *,
    expected_branch: str | None = None,
    expected_origin_canonical: str = '',
    expected_root_commits: list[str] | None = None,
) -> dict[str, Any]:
    """Read-only preflight check of a receiver target checkout."""
    blockers: list[dict[str, str]] = []
    if not repo_path.exists() or not repo_path.is_dir():
        return {
            'path': str(repo_path),
            'exists': False,
            'is_git_repo': False,
            'clean': False,
            'ready': False,
            'blockers': [{'code': 'not_a_git_repo', 'message': f"'{repo_path}' does not exist on the target device."}],
        }
    try:
        root = _resolve_repo_root(repo_path)
    except HandoffError as exc:
        return {
            'path': str(repo_path),
            'exists': True,
            'is_git_repo': False,
            'clean': False,
            'ready': False,
            'blockers': [{'code': exc.code, 'message': exc.message}],
        }

    current_branch = ''
    head_sha = ''
    try:
        current_branch, head_sha = _check_repo_operation_state(root)
    except HandoffError as exc:
        blockers.append({'code': exc.code, 'message': exc.message})

    porcelain = _git_bytes(['-c', 'core.quotePath=false', 'status', '--porcelain=v1', '-uall', '-z'], root)
    dirty_entries = _parse_porcelain_z(porcelain.stdout) if porcelain.returncode == 0 else []
    clean = porcelain.returncode == 0 and len(dirty_entries) == 0
    if not clean:
        sample = [e['path'] for e in dirty_entries[:10]]
        suffix = f' (+{len(dirty_entries) - len(sample)} more)' if len(dirty_entries) > len(sample) else ''
        blockers.append({
            'code': 'target_dirty',
            'message': f"Target checkout has uncommitted or untracked changes ({', '.join(sample)}{suffix}). "
                       'Commit, stash, or clean it before transferring.',
        })

    identity = _repo_identity(root) if head_sha else {
        'name': root.name, 'origin_url': '', 'origin_canonical': '', 'root_commits': [],
    }
    repo_matches = True
    if expected_root_commits or expected_origin_canonical:
        target_roots = _all_root_commits(root)
        roots_overlap = bool(set(expected_root_commits or []) & target_roots)
        origin_match = bool(
            expected_origin_canonical
            and identity['origin_canonical']
            and expected_origin_canonical == identity['origin_canonical']
        )
        if not roots_overlap and not (_is_shallow(root) and origin_match):
            repo_matches = False
            blockers.append({
                'code': 'repo_mismatch',
                'message': 'Target folder is a different git repository than the source checkout.',
            })

    branch_sha = _branch_tip(root, expected_branch) if expected_branch else None
    if expected_branch:
        other_wt = _branch_other_worktree(root, expected_branch)
        if other_wt:
            blockers.append({
                'code': 'branch_in_other_worktree',
                'message': f"Branch '{expected_branch}' is already checked out in another worktree ({other_wt}).",
            })

    known_commits = _known_target_commits(root, expected_branch) if head_sha else []
    return {
        'path': str(root),
        'exists': True,
        'is_git_repo': True,
        'clean': clean,
        'dirty_count': len(dirty_entries),
        'dirty_files': [e['path'] for e in dirty_entries[:20]],
        'repo': identity,
        'repo_matches': repo_matches,
        'current_branch': current_branch,
        'head_sha': head_sha,
        'branch_exists': branch_sha is not None,
        'branch_sha': branch_sha,
        'known_commits': known_commits,
        'ready': len(blockers) == 0,
        'blockers': blockers,
    }


# ---------------------------------------------------------------------------
# Building the self-contained transfer bundle
# ---------------------------------------------------------------------------


def build_bundle(
    repo_path: Path,
    output_path: Path,
    *,
    base_ref: str | None = None,
    known_target_commits: list[str] | None = None,
    target_branch_sha: str | None = None,
    include_secrets: bool = False,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_bundle_bytes: int = DEFAULT_MAX_BUNDLE_BYTES,
    handoff_id: str | None = None,
) -> BuiltBundle:
    """Package sender repo state into a self-contained transfer bundle tar archive.

    Never modifies the sender's working tree, index, or refs.
    """
    if max_file_bytes <= 0 or max_bundle_bytes <= 0:
        raise HandoffError('invalid_bundle', 'Size caps must be positive integers.')
    root = _resolve_repo_root(repo_path)
    branch, head_sha = _check_repo_operation_state(root)
    identity = _repo_identity(root)
    base_head_sha = _resolve_base_commit(
        root,
        branch,
        head_sha,
        base_ref=base_ref,
        known_target_commits=known_target_commits,
        target_branch_sha=target_branch_sha,
    )
    hid = handoff_id or uuid.uuid4().hex

    staged_files, unstaged_files, excluded_files, staged_bytes, unstaged_bytes = _collect_tracked_diffs(
        root,
        include_secrets=include_secrets,
        max_file_bytes=max_file_bytes,
        max_bundle_bytes=max_bundle_bytes,
    )
    _validate_patch_paths(staged_bytes, 'staged.patch')
    _validate_patch_paths(unstaged_bytes, 'unstaged.patch')

    with tempfile.TemporaryDirectory(prefix='cognitrix-handoff-build-') as tmp_str:
        tmp = Path(tmp_str)
        components: dict[str, dict[str, Any] | None] = {
            'commits_bundle': None,
            'staged_patch': None,
            'unstaged_patch': None,
            'untracked_archive': None,
        }
        component_files: list[tuple[str, Path]] = []

        # 1. Git bundle for branch commits not yet on base/target
        commit_count = 0 if base_head_sha == head_sha else _commit_count(root, base_head_sha, head_sha)
        commits = _commit_summaries(root, base_head_sha, head_sha)
        if commit_count > 0:
            bundle_file = tmp / 'commits.bundle'
            rev_spec = f'{base_head_sha}..refs/heads/{branch}' if base_head_sha else f'refs/heads/{branch}'
            _git_ok(['bundle', 'create', os.fspath(bundle_file), rev_spec], root, 'git bundle create')
            sha, size = _sha256_file(bundle_file)
            components['commits_bundle'] = {'filename': 'commits.bundle', 'size': size, 'sha256': sha}
            component_files.append(('commits.bundle', bundle_file))

        # 2. Binary-safe staged & unstaged patches
        if staged_bytes:
            staged_file = tmp / 'staged.patch'
            staged_file.write_bytes(staged_bytes)
            sha, size = _sha256_file(staged_file)
            components['staged_patch'] = {'filename': 'staged.patch', 'size': size, 'sha256': sha}
            component_files.append(('staged.patch', staged_file))

        if unstaged_bytes:
            unstaged_file = tmp / 'unstaged.patch'
            unstaged_file.write_bytes(unstaged_bytes)
            sha, size = _sha256_file(unstaged_file)
            components['unstaged_patch'] = {'filename': 'unstaged.patch', 'size': size, 'sha256': sha}
            component_files.append(('unstaged.patch', unstaged_file))

        # 3. Untracked files archive (respecting .gitignore, security checks, secret exclusion, size caps)
        _check_for_special_untracked_nodes(root)
        untracked_entries: list[dict[str, Any]] = []
        untracked_paths = _list_untracked(root)
        untracked_raw_total = 0
        untracked_to_pack: list[tuple[str, Path, os.stat_result]] = []

        for rel in untracked_paths:
            st = assert_safe_host_file(root, rel)
            reason = match_secret_path(rel)
            if reason and not include_secrets:
                excluded_files.append({'path': rel, 'reason': reason, 'scope': 'untracked', 'size': st.st_size})
                continue
            if st.st_size > max_file_bytes:
                raise HandoffError(
                    'file_too_large',
                    f"Untracked file '{rel}' ({st.st_size} bytes) exceeds the per-file limit ({max_file_bytes} bytes).",
                    status=413,
                    details={'path': rel, 'size': st.st_size, 'limit': max_file_bytes},
                )
            untracked_raw_total += st.st_size
            if untracked_raw_total > max_bundle_bytes:
                raise HandoffError(
                    'bundle_too_large',
                    f'Untracked files exceed the total bundle cap ({max_bundle_bytes} bytes).',
                    status=413,
                    details={'size': untracked_raw_total, 'limit': max_bundle_bytes},
                )
            untracked_to_pack.append((rel, root / rel, st))

        if untracked_to_pack:
            untracked_tar = tmp / 'untracked.tar.gz'
            with tarfile.open(untracked_tar, 'w:gz') as tf:
                for rel, full_path, _st in untracked_to_pack:
                    # Re-open with O_NOFOLLOW when available to close TOCTOU symlink swaps.
                    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                    try:
                        fd = os.open(os.fspath(full_path), flags)
                    except OSError as exc:
                        raise HandoffError('unsafe_path', f"Could not safely open '{rel}': {exc}",
                                           details={'path': rel}) from None
                    try:
                        fst = os.fstat(fd)
                        if not stat.S_ISREG(fst.st_mode) or fst.st_nlink > 1:
                            raise HandoffError('unsafe_path', f"File '{rel}' is not a regular single-link file.",
                                               details={'path': rel})
                        if fst.st_size > max_file_bytes:
                            raise HandoffError('file_too_large', f"Untracked file '{rel}' exceeds the per-file cap.",
                                               status=413, details={'path': rel, 'size': fst.st_size, 'limit': max_file_bytes})
                        with os.fdopen(fd, 'rb') as fobj:
                            fd = -1
                            data = fobj.read(max_file_bytes + 1)
                    finally:
                        if fd >= 0:
                            os.close(fd)
                    if len(data) > max_file_bytes:
                        raise HandoffError('file_too_large', f"Untracked file '{rel}' exceeds the per-file cap.",
                                           status=413, details={'path': rel, 'size': len(data), 'limit': max_file_bytes})
                    mode = 0o755 if (fst.st_mode & 0o111) else 0o644
                    info = tarfile.TarInfo(name=rel)
                    info.type = tarfile.REGTYPE
                    info.size = len(data)
                    info.mode = mode
                    info.mtime = int(fst.st_mtime)
                    info.uid = 0
                    info.gid = 0
                    info.uname = ''
                    info.gname = ''
                    tf.addfile(info, io.BytesIO(data))
                    file_sha = hashlib.sha256(data).hexdigest()
                    untracked_entries.append({
                        'path': rel,
                        'size': len(data),
                        'sha256': file_sha,
                        'mode': f'{mode:04o}',
                    })
            sha, size = _sha256_file(untracked_tar)
            components['untracked_archive'] = {'filename': 'untracked.tar.gz', 'size': size, 'sha256': sha}
            component_files.append(('untracked.tar.gz', untracked_tar))

        total_component_size = sum(c['size'] for c in components.values() if c is not None)
        manifest: dict[str, Any] = {
            'format_version': FORMAT_VERSION,
            'handoff_id': hid,
            'created_at': datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'repo': identity,
            'git': {
                'branch': branch,
                'head_sha': head_sha,
                'base_head_sha': base_head_sha,
                'commit_count': commit_count,
                'commits': commits,
            },
            'include_secrets': bool(include_secrets),
            'excluded_secrets': excluded_files,
            'limits': {
                'max_file_bytes': max_file_bytes,
                'max_bundle_bytes': max_bundle_bytes,
            },
            'components': components,
            'files': {
                'staged': staged_files,
                'unstaged': unstaged_files,
                'untracked': untracked_entries,
            },
            'total_component_size': total_component_size,
            'untracked_raw_size': untracked_raw_total,
        }
        manifest_bytes = json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=False).encode('utf-8')
        manifest_path = tmp / 'manifest.json'
        manifest_path.write_bytes(manifest_bytes)

        # Write outer self-contained bundle archive atomically
        output_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = output_path.with_name(f'.{output_path.name}.{uuid.uuid4().hex}.part')
        try:
            with tarfile.open(part_path, 'w') as outer:
                for arcname, src in [('manifest.json', manifest_path), *component_files]:
                    st = src.stat()
                    info = tarfile.TarInfo(name=arcname)
                    info.type = tarfile.REGTYPE
                    info.size = st.st_size
                    info.mode = 0o644
                    info.mtime = 0
                    info.uid = 0
                    info.gid = 0
                    info.uname = ''
                    info.gname = ''
                    with src.open('rb') as handle:
                        outer.addfile(info, handle)
            archive_sha, archive_size = _sha256_file(part_path)
            if archive_size > max_bundle_bytes:
                raise HandoffError(
                    'bundle_too_large',
                    f'Transfer bundle ({archive_size} bytes) exceeds the {max_bundle_bytes}-byte limit.',
                    status=413,
                    details={'size': archive_size, 'limit': max_bundle_bytes},
                )
            os.replace(part_path, output_path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                part_path.unlink()

    transferred_paths = sorted({
        *(e['path'] for e in staged_files),
        *(e['orig_path'] for e in staged_files if e.get('orig_path')),
        *(e['path'] for e in unstaged_files),
        *(e['orig_path'] for e in unstaged_files if e.get('orig_path')),
        *(e['path'] for e in untracked_entries),
    })
    return BuiltBundle(
        path=output_path,
        archive_sha256=archive_sha,
        archive_size=archive_size,
        manifest=manifest,
        transferred_paths=transferred_paths,
    )


# ---------------------------------------------------------------------------
# Verifying a bundle safely in an isolated temporary directory
# ---------------------------------------------------------------------------


class _CappedReader:
    """Byte-capped stream wrapper that aborts gzip decompression bombs (including PAX/GNU headers)."""

    def __init__(self, stream: Any, max_bytes: int, *, label: str = 'untracked.tar.gz') -> None:
        self._stream = stream
        self._max_bytes = max_bytes
        self._label = label
        self._read_bytes = 0

    def read(self, size: int | None = -1) -> bytes:
        if size == 0:
            return b''
        remaining = self._max_bytes - self._read_bytes
        if remaining < 0:
            raise HandoffError(
                'bundle_too_large',
                f"Decompressed '{self._label}' exceeds the {self._max_bytes}-byte safety cap.",
                status=413,
                details={'component': self._label, 'limit': self._max_bytes},
            )
        to_read = remaining + 1 if (size is None or size < 0) else min(size, remaining + 1)
        chunk = self._stream.read(to_read)
        self._read_bytes += len(chunk)
        if self._read_bytes > self._max_bytes:
            raise HandoffError(
                'bundle_too_large',
                f"Decompressed '{self._label}' exceeds the {self._max_bytes}-byte safety cap.",
                status=413,
                details={'component': self._label, 'limit': self._max_bytes},
            )
        return chunk


def _read_bounded_stream(
    stream: Any,
    dest: Path,
    *,
    per_file_limit: int,
    remaining_total: int,
    label: str,
) -> tuple[str, int]:
    """Copy bytes from a tar member stream to ``dest`` while enforcing size caps and computing SHA-256."""
    digest = hashlib.sha256()
    written = 0
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open('wb') as out:
        while True:
            chunk = stream.read(READ_CHUNK)
            if not chunk:
                break
            written += len(chunk)
            if written > per_file_limit:
                raise HandoffError(
                    'file_too_large',
                    f"File '{label}' exceeds the per-file limit ({per_file_limit} bytes).",
                    status=413,
                    details={'path': label, 'limit': per_file_limit},
                )
            if written > remaining_total:
                raise HandoffError(
                    'bundle_too_large',
                    f"Extracted contents exceed the total bundle cap while reading '{label}'.",
                    status=413,
                    details={'path': label},
                )
            digest.update(chunk)
            out.write(chunk)
    return digest.hexdigest(), written


def _reject_unsafe_tar_member(member: tarfile.TarInfo) -> None:
    if member.issym():
        raise HandoffError('unsafe_path', f"Symlink '{member.name}' is not allowed in transfer archive.",
                           details={'path': member.name, 'kind': 'symlink'})
    if member.islnk():
        raise HandoffError('unsafe_path', f"Hardlink '{member.name}' is not allowed in transfer archive.",
                           details={'path': member.name, 'kind': 'hardlink'})
    if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
        raise HandoffError('unsafe_path', f"Device or FIFO node '{member.name}' is not allowed in transfer archive.",
                           details={'path': member.name, 'kind': 'device_node'})
    if not member.isfile():
        raise HandoffError('unsafe_path', f"Non-regular archive member '{member.name}' is not allowed.",
                           details={'path': member.name, 'kind': 'non_regular'})


def verify_bundle(
    bundle_path: Path,
    dest_dir: Path,
    *,
    expected_sha256: str | None = None,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_bundle_bytes: int = DEFAULT_MAX_BUNDLE_BYTES,
    allow_secrets: bool | None = None,
) -> VerifiedBundle:
    """Unpack and cryptographically verify every component and untracked file in ``dest_dir``."""
    if not bundle_path.exists() or not bundle_path.is_file():
        raise HandoffError('invalid_bundle', 'Transfer bundle file is missing.')
    archive_sha, archive_size = _sha256_file(bundle_path)
    if archive_size > max_bundle_bytes:
        raise HandoffError(
            'bundle_too_large',
            f'Transfer bundle ({archive_size} bytes) exceeds the {max_bundle_bytes}-byte limit.',
            status=413,
        )
    if expected_sha256 is not None:
        if not isinstance(expected_sha256, str) or not hmac.compare_digest(archive_sha, expected_sha256.lower()):
            raise HandoffError(
                'checksum_mismatch',
                'Transfer bundle SHA-256 checksum mismatch; refusing to apply.',
                status=400,
                details={'expected': expected_sha256, 'actual': archive_sha},
            )

    dest_dir.mkdir(parents=True, exist_ok=True)
    extracted_outer: dict[str, tuple[Path, str, int]] = {}
    outer_total = 0

    try:
        outer_seen = 0
        with tarfile.open(bundle_path, 'r:') as outer:
            while True:
                member = outer.next()
                if member is None:
                    break
                outer.members.clear()
                outer_seen += 1
                _reject_unsafe_tar_member(member)
                name = member.name
                if name not in _ALLOWED_OUTER_FILES:
                    raise HandoffError('unsafe_path', f"Unexpected member '{name}' in transfer bundle.",
                                       details={'path': name})
                if name in extracted_outer:
                    raise HandoffError('invalid_bundle', f"Duplicate member '{name}' in transfer bundle.")
                if outer_seen > len(_ALLOWED_OUTER_FILES):
                    raise HandoffError('invalid_bundle', 'Transfer bundle contains too many archive members.')
                if member.size < 0 or member.size > max_bundle_bytes:
                    raise HandoffError('bundle_too_large', f"Member '{name}' exceeds bundle cap.", status=413)
                stream = outer.extractfile(member)
                if stream is None:
                    raise HandoffError('invalid_bundle', f"Could not read '{name}' from transfer bundle.")
                out_file = dest_dir / name
                sha, written = _read_bounded_stream(
                    stream,
                    out_file,
                    per_file_limit=max_bundle_bytes,
                    remaining_total=max_bundle_bytes - outer_total,
                    label=name,
                )
                outer_total += written
                extracted_outer[name] = (out_file, sha, written)
    except HandoffError:
        raise
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise HandoffError('invalid_bundle', f'Could not read transfer bundle archive: {exc}') from None

    if 'manifest.json' not in extracted_outer:
        raise HandoffError('invalid_bundle', 'Transfer bundle is missing manifest.json.')

    try:
        manifest = json.loads(extracted_outer['manifest.json'][0].read_text(encoding='utf-8'))
    except (ValueError, OSError) as exc:
        raise HandoffError('invalid_bundle', f'Invalid manifest.json: {exc}') from None
    if not isinstance(manifest, dict) or manifest.get('format_version') != FORMAT_VERSION:
        raise HandoffError('invalid_bundle', 'Unsupported or invalid transfer bundle manifest version.')

    git_meta = manifest.get('git')
    if not isinstance(git_meta, dict):
        raise HandoffError('invalid_bundle', 'Manifest is missing git metadata.')
    branch = str(git_meta.get('branch') or '')
    head_sha = str(git_meta.get('head_sha') or '')
    base_head_sha = str(git_meta.get('base_head_sha') or '')
    if not branch_name_valid(branch) or not sha_valid(head_sha):
        raise HandoffError('invalid_bundle', 'Manifest contains an invalid branch name or commit SHA.')
    if base_head_sha and not sha_valid(base_head_sha):
        raise HandoffError('invalid_bundle', 'Manifest contains an invalid base commit SHA.')

    components = manifest.get('components')
    if not isinstance(components, dict):
        raise HandoffError('invalid_bundle', 'Manifest is missing component checksums.')

    expected_component_names = {'manifest.json'}
    resolved_components: dict[str, Path | None] = {}
    component_map = (
        ('commits_bundle', 'commits.bundle'),
        ('staged_patch', 'staged.patch'),
        ('unstaged_patch', 'unstaged.patch'),
        ('untracked_archive', 'untracked.tar.gz'),
    )
    for key, filename in component_map:
        meta = components.get(key)
        if meta is None:
            resolved_components[key] = None
            continue
        if not isinstance(meta, dict) or meta.get('filename') != filename:
            raise HandoffError('invalid_bundle', f"Invalid component metadata for '{key}'.")
        expected_component_names.add(filename)
        entry = extracted_outer.get(filename)
        if entry is None:
            raise HandoffError('invalid_bundle', f"Manifest references '{filename}', which is missing from the bundle.")
        path, actual_sha, actual_size = entry
        expected_size = meta.get('size')
        expected_comp_sha = str(meta.get('sha256') or '').lower()
        if not isinstance(expected_size, int) or isinstance(expected_size, bool) or expected_size != actual_size:
            raise HandoffError(
                'checksum_mismatch',
                f"Size mismatch for '{filename}' (expected {expected_size}, got {actual_size}).",
                details={'component': filename},
            )
        if not expected_comp_sha or not hmac.compare_digest(actual_sha, expected_comp_sha):
            raise HandoffError(
                'checksum_mismatch',
                f"SHA-256 checksum mismatch for '{filename}'.",
                details={'component': filename, 'expected': expected_comp_sha, 'actual': actual_sha},
            )
        resolved_components[key] = path

    unexpected_outer = set(extracted_outer) - expected_component_names
    if unexpected_outer:
        raise HandoffError(
            'invalid_bundle',
            f"Transfer bundle contains undeclared files: {', '.join(sorted(unexpected_outer))}.",
        )

    # Validate patches for path and secret safety
    manifest_include_secrets = bool(manifest.get('include_secrets', False))
    secrets_permitted = manifest_include_secrets if allow_secrets is None else (manifest_include_secrets and allow_secrets)
    if resolved_components['staged_patch'] is not None:
        _validate_patch_paths(resolved_components['staged_patch'].read_bytes(), 'staged.patch',
                              secrets_permitted=secrets_permitted)
    if resolved_components['unstaged_patch'] is not None:
        _validate_patch_paths(resolved_components['unstaged_patch'].read_bytes(), 'unstaged.patch',
                              secrets_permitted=secrets_permitted)

    # Verify and safely extract untracked archive into dest_dir / 'untracked'
    files_meta = manifest.get('files') if isinstance(manifest.get('files'), dict) else {}
    manifest_untracked_raw = files_meta.get('untracked') if isinstance(files_meta.get('untracked'), list) else []
    manifest_untracked: dict[str, dict[str, Any]] = {}
    for item in manifest_untracked_raw:
        if not isinstance(item, dict) or not isinstance(item.get('path'), str):
            raise HandoffError('invalid_bundle', 'Manifest untracked file entry is malformed.')
        validate_rel_path(item['path'])
        if item['path'] in manifest_untracked:
            raise HandoffError('invalid_bundle', f"Duplicate untracked file entry '{item['path']}' in manifest.")
        manifest_untracked[item['path']] = item

    untracked_dir: Path | None = None
    untracked_archive = resolved_components['untracked_archive']
    if untracked_archive is not None:
        untracked_dir = dest_dir / 'untracked'
        untracked_dir.mkdir(parents=True, exist_ok=True)
        seen_untracked: set[str] = set()
        extracted_untracked_total = 0
        expected_untracked_count = len(manifest_untracked)
        seen_count = 0
        untracked_stream_cap = max_bundle_bytes + max(65536, 512 * (expected_untracked_count * 4 + 4))
        try:
            with gzip.open(untracked_archive, 'rb') as gz_stream:
                capped_stream = _CappedReader(gz_stream, untracked_stream_cap, label='untracked.tar.gz')
                with tarfile.open(fileobj=capped_stream, mode='r|') as tf:
                    while True:
                        member = tf.next()
                        if member is None:
                            break
                        tf.members.clear()
                        seen_count += 1
                        _reject_unsafe_tar_member(member)
                        rel = member.name
                        validate_rel_path(rel)
                        if seen_count > expected_untracked_count:
                            raise HandoffError(
                                'invalid_bundle',
                                f'Untracked archive contains more entries than declared in manifest ({expected_untracked_count}).',
                                details={'path': rel},
                            )
                        if rel in seen_untracked:
                            raise HandoffError('invalid_bundle', f"Duplicate untracked file '{rel}' in archive.")
                        if not secrets_permitted and match_secret_path(rel):
                            raise HandoffError(
                                'unsafe_path',
                                f"Sensitive file '{rel}' is not permitted unless include_secrets is enabled.",
                                details={'path': rel, 'kind': 'secret'},
                            )
                        expected_entry = manifest_untracked.get(rel)
                        if expected_entry is None:
                            raise HandoffError(
                                'invalid_bundle',
                                f"Untracked archive contains undeclared file '{rel}'.",
                                details={'path': rel},
                            )
                        if member.size < 0 or member.size > max_file_bytes:
                            raise HandoffError(
                                'file_too_large',
                                f"Untracked file '{rel}' exceeds per-file limit ({max_file_bytes} bytes).",
                                status=413,
                                details={'path': rel, 'limit': max_file_bytes},
                            )
                        stream = tf.extractfile(member)
                        if stream is None:
                            raise HandoffError('invalid_bundle', f"Could not read untracked file '{rel}'.")
                        staged_file = untracked_dir / rel
                        actual_sha, actual_size = _read_bounded_stream(
                            stream,
                            staged_file,
                            per_file_limit=max_file_bytes,
                            remaining_total=max_bundle_bytes - extracted_untracked_total,
                            label=rel,
                        )
                        extracted_untracked_total += actual_size
                        exp_size = expected_entry.get('size')
                        exp_sha = str(expected_entry.get('sha256') or '').lower()
                        if not isinstance(exp_size, int) or isinstance(exp_size, bool) or exp_size != actual_size:
                            raise HandoffError(
                                'checksum_mismatch',
                                f"Size mismatch for untracked file '{rel}'.",
                                details={'path': rel, 'expected': exp_size, 'actual': actual_size},
                            )
                        if not exp_sha or not hmac.compare_digest(actual_sha, exp_sha):
                            raise HandoffError(
                                'checksum_mismatch',
                                f"SHA-256 checksum mismatch for untracked file '{rel}'.",
                                details={'path': rel, 'expected': exp_sha, 'actual': actual_sha},
                            )
                        seen_untracked.add(rel)
        except HandoffError:
            raise
        except (tarfile.TarError, OSError, EOFError, zlib.error) as exc:
            raise HandoffError('invalid_bundle', f'Could not read untracked archive: {exc}') from None
        if seen_untracked != set(manifest_untracked):
            missing = sorted(set(manifest_untracked) - seen_untracked)
            raise HandoffError(
                'invalid_bundle',
                f"Untracked archive is missing files declared in manifest: {', '.join(missing)}.",
            )
    elif manifest_untracked:
        raise HandoffError('invalid_bundle', 'Manifest lists untracked files but untracked.tar.gz is missing.')

    return VerifiedBundle(
        manifest=manifest,
        staging_dir=dest_dir,
        commits_bundle=resolved_components['commits_bundle'],
        staged_patch=resolved_components['staged_patch'],
        unstaged_patch=resolved_components['unstaged_patch'],
        untracked_dir=untracked_dir,
    )


# ---------------------------------------------------------------------------
# Receiver atomic staging, apply, and rollback
# ---------------------------------------------------------------------------


def _path_exists_lstat(path: Path) -> bool:
    try:
        os.lstat(path)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


def _non_dir_exists_lstat(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return not stat.S_ISDIR(st.st_mode)


def _assert_no_path_collisions(
    target_root: Path,
    rel_paths: Iterable[str],
    *,
    label: str = 'Incoming file',
    tracked_in_head: set[str] | None = None,
    deleted_tracked_paths: set[str] | None = None,
) -> None:
    """Ensure none of ``rel_paths`` collide with pre-existing files in ``target_root`` or traverse a symlink.

    When ``tracked_in_head`` and ``deleted_tracked_paths`` are provided, legitimate tracked
    file<->directory replacements (where the replaced tracked file or all tracked files under a
    directory without any untracked/ignored siblings are deleted before/with this step) are allowed.
    """
    root_real = os.path.realpath(os.fspath(target_root))
    for rel in rel_paths:
        parsed = validate_rel_path(rel)
        cur = target_root
        ancestor_parts: list[str] = []
        parent_replaced = False
        for part in parsed.parts[:-1]:
            cur = cur / part
            ancestor_parts.append(part)
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                break
            except OSError as exc:
                raise HandoffError('unsafe_path', f"Cannot inspect target path '{rel}': {exc}",
                                   details={'path': rel}) from None
            if stat.S_ISLNK(st.st_mode):
                raise HandoffError('unsafe_path', f"Target directory for '{rel}' traverses a symlink.",
                                   details={'path': rel})
            if not stat.S_ISDIR(st.st_mode):
                ancestor_rel = '/'.join(ancestor_parts)
                if (
                    tracked_in_head is not None
                    and deleted_tracked_paths is not None
                    and ancestor_rel in tracked_in_head
                    and ancestor_rel in deleted_tracked_paths
                ):
                    parent_replaced = True
                    break
                raise HandoffError('untracked_conflict', f"Target path '{rel}' conflicts with an existing file.",
                                   status=409, details={'path': rel})
        dest = target_root / parsed
        if not parent_replaced:
            try:
                dest_st: os.stat_result | None = os.lstat(dest)
            except FileNotFoundError:
                dest_st = None
            except OSError as exc:
                raise HandoffError('unsafe_path', f"Cannot inspect target path '{rel}': {exc}",
                                   details={'path': rel}) from None
            if dest_st is not None:
                allow_dir_replacement = False
                if (
                    stat.S_ISDIR(dest_st.st_mode)
                    and tracked_in_head is not None
                    and deleted_tracked_paths is not None
                ):
                    prefix = f'{rel}/'
                    tracked_under = {p for p in tracked_in_head if p.startswith(prefix)}
                    if tracked_under and tracked_under <= deleted_tracked_paths:
                        others = _git_bytes(
                            [
                                '--literal-pathspecs',
                                '-c', 'core.quotePath=false',
                                'ls-files', '--others', '-z', '--', rel,
                            ],
                            target_root,
                        )
                        if others.returncode != 0:
                            raise HandoffError('git_failed', f"Failed to inspect target directory '{rel}'.")
                        if not _parse_nul_paths(others.stdout):
                            allow_dir_replacement = True
                if not allow_dir_replacement:
                    raise HandoffError(
                        'untracked_conflict',
                        f"{label} '{rel}' already exists in the target checkout; refusing to overwrite.",
                        status=409,
                        details={'path': rel},
                    )
        existing_ancestor = dest.parent
        while not _path_exists_lstat(existing_ancestor) and existing_ancestor != target_root:
            existing_ancestor = existing_ancestor.parent
        anc_real = os.path.realpath(os.fspath(existing_ancestor))
        if anc_real != root_real and not anc_real.startswith(root_real + os.sep):
            raise HandoffError('unsafe_path', f"Target path '{rel}' escapes the repository root.",
                               details={'path': rel})


def _assert_no_untracked_collisions(target_root: Path, untracked_entries: list[dict[str, Any]]) -> None:
    """Ensure none of the incoming untracked files exist in ``target_root`` or traverse a symlink."""
    _assert_no_path_collisions(
        target_root,
        (entry['path'] for entry in untracked_entries),
        label='Incoming untracked file',
    )


def _copy_verified_untracked(
    src_dir: Path,
    target_root: Path,
    untracked_entries: list[dict[str, Any]],
    copied_files: list[Path],
    created_dirs: list[Path],
) -> None:
    """Copy verified untracked files exclusively (O_CREAT|O_EXCL) without following symlinks."""
    root_real = os.path.realpath(os.fspath(target_root))
    for entry in untracked_entries:
        rel = entry['path']
        parsed = validate_rel_path(rel)
        cur = target_root
        for part in parsed.parts[:-1]:
            cur = cur / part
            try:
                st = os.lstat(cur)
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                    raise HandoffError('unsafe_path', f"Target parent for '{rel}' is a symlink or not a directory.",
                                       details={'path': rel})
            except FileNotFoundError:
                cur.mkdir()
                created_dirs.append(cur)
        parent_real = os.path.realpath(os.fspath(cur))
        if parent_real != root_real and not parent_real.startswith(root_real + os.sep):
            raise HandoffError('unsafe_path', f"Target path '{rel}' escapes the repository root.",
                               details={'path': rel})
        dest = cur / parsed.parts[-1]
        src = src_dir / parsed
        data = src.read_bytes()
        mode = 0o755 if str(entry.get('mode') or '') == '0755' else 0o644
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
        try:
            fd = os.open(os.fspath(dest), flags, mode)
        except FileExistsError:
            raise HandoffError(
                'untracked_conflict',
                f"Target file '{rel}' already exists; refusing to overwrite.",
                status=409,
                details={'path': rel},
            ) from None
        try:
            copied_files.append(dest)
            with os.fdopen(fd, 'wb') as out:
                fd = -1
                out.write(data)
        finally:
            if fd >= 0:
                os.close(fd)
        with contextlib.suppress(OSError):
            os.chmod(dest, mode)


def _remove_empty_parents(
    path: Path,
    stop_at: Path,
    *,
    preserve_dirs: set[Path] | None = None,
) -> None:
    cur = path.parent
    stop_real = os.path.realpath(os.fspath(stop_at))
    preserve_reals = (
        {os.path.realpath(os.fspath(d)) for d in preserve_dirs}
        if preserve_dirs
        else set()
    )
    while True:
        cur_real = os.path.realpath(os.fspath(cur))
        if cur_real == stop_real or cur_real in preserve_reals:
            break
        try:
            cur.rmdir()
        except OSError:
            break
        if cur.parent == cur:
            break
        cur = cur.parent


def _rollback_target(
    target_root: Path,
    *,
    orig_branch: str,
    orig_head_sha: str,
    branch: str,
    orig_target_branch_exists: bool,
    orig_target_branch_sha: str | None,
    temp_ref: str,
    copied_untracked: list[Path],
    created_dirs: list[Path],
    created_by_patches: list[str],
    patches_applied: bool,
    branch_changed: bool,
    preexisting_patch_dirs: set[Path] | None = None,
) -> tuple[bool, list[str]]:
    """Restore a previously clean target repo back to its exact pre-apply state without ``git reset --hard``."""
    failures: list[str] = []

    def _run_step(label: str, args: list[str]) -> bool:
        try:
            done = _git_bytes(args, target_root)
        except HandoffError as exc:
            failures.append(f'{label}: {exc.message}')
            return False
        if done.returncode != 0:
            detail = (done.stderr or done.stdout or b'').decode('utf-8', errors='replace').strip()[-300:]
            failures.append(f'{label} (exit {done.returncode}): {detail}' if detail else f'{label} (exit {done.returncode})')
            return False
        return True

    # 1. Remove untracked files we wrote
    for fpath in reversed(copied_untracked):
        try:
            fpath.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            failures.append(f'unlink {fpath.name}: {exc}')
    for dpath in sorted(created_dirs, key=lambda p: len(p.parts), reverse=True):
        with contextlib.suppress(OSError):
            dpath.rmdir()

    # 2. Undo applied patches cleanly (without git reset --hard).
    # Reset the index to HEAD first (without touching the working tree) so
    # git restore --worktree will not rmdir pre-existing empty directories that
    # held newly staged files. Then unlink only files newly created in
    # target_root during Phase 4 before restoring tracked working-tree files.
    if patches_applied:
        _run_step(
            'git restore --staged',
            ['-c', 'core.autocrlf=false', 'restore', '--staged', '--source=HEAD', '--', '.'],
        )
        for rel in created_by_patches:
            try:
                parsed = validate_rel_path(rel)
            except HandoffError:
                continue
            target_file = target_root / parsed
            try:
                target_file.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                failures.append(f'unlink {rel}: {exc}')
            _remove_empty_parents(target_file, target_root, preserve_dirs=preexisting_patch_dirs)
        _run_step(
            'git restore --worktree',
            ['-c', 'core.autocrlf=false', 'restore', '--worktree', '--source=HEAD', '--', '.'],
        )

    # 3. Restore branch ref and checked-out branch
    if branch_changed:
        if orig_branch == branch:
            _run_step('git checkout --detach', ['checkout', '--detach', orig_head_sha])
            _run_step(
                f'git update-ref refs/heads/{orig_branch}',
                ['update-ref', f'refs/heads/{orig_branch}', orig_head_sha],
            )
            _run_step(f'git checkout {orig_branch}', ['checkout', orig_branch])
        else:
            _run_step(f'git checkout {orig_branch}', ['checkout', orig_branch])
            if orig_target_branch_exists and orig_target_branch_sha:
                _run_step(
                    f'git update-ref refs/heads/{branch}',
                    ['update-ref', f'refs/heads/{branch}', orig_target_branch_sha],
                )
            else:
                try:
                    branch_tip = _branch_tip(target_root, branch)
                except HandoffError as exc:
                    failures.append(f'inspect branch {branch}: {exc.message}')
                    branch_tip = None
                if branch_tip is not None:
                    _run_step(f'git branch -D {branch}', ['branch', '-D', branch])

    # 4. Clean up temporary bundle ref
    if temp_ref:
        _run_step(f'git update-ref -d {temp_ref}', ['update-ref', '-d', temp_ref])

    return len(failures) == 0, failures


def apply_bundle(
    bundle_path: Path,
    target_repo: Path,
    *,
    expected_sha256: str | None = None,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_bundle_bytes: int = DEFAULT_MAX_BUNDLE_BYTES,
    allow_secrets: bool | None = None,
    _on_apply_step: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Verify, stage-validate, and atomically apply a transfer bundle to a clean target checkout."""
    with tempfile.TemporaryDirectory(prefix='cognitrix-handoff-apply-') as tmp_str:
        tmp = Path(tmp_str)

        # Phase 1: Unpack and verify every SHA-256 checksum & security constraint before touching target.
        verified = verify_bundle(
            bundle_path,
            tmp / 'verified',
            expected_sha256=expected_sha256,
            max_file_bytes=max_file_bytes,
            max_bundle_bytes=max_bundle_bytes,
            allow_secrets=allow_secrets,
        )

        # Phase 2: Inspect and validate target repo (read-only) under per-repo write lock.
        target_root = _resolve_repo_root(target_repo)
        with _repo_write_lock(target_root):
            return _apply_verified_locked(
                verified,
                target_root,
                tmp,
                _on_apply_step=_on_apply_step,
            )


def _apply_verified_locked(
    verified: VerifiedBundle,
    target_root: Path,
    tmp: Path,
    *,
    _on_apply_step: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    manifest = verified.manifest
    git_meta = manifest['git']
    branch = str(git_meta['branch'])
    head_sha = str(git_meta['head_sha'])
    base_head_sha = str(git_meta.get('base_head_sha') or '')
    untracked_entries = list(manifest.get('files', {}).get('untracked') or [])
    repo_meta = manifest.get('repo') if isinstance(manifest.get('repo'), dict) else {}
    orig_branch, orig_head_sha = _check_repo_operation_state(target_root)

    porcelain = _git_bytes(['-c', 'core.quotePath=false', 'status', '--porcelain=v1', '-uall', '-z'], target_root)
    if porcelain.returncode != 0:
        raise HandoffError('git_failed', 'Failed to inspect target repository status.')
    dirty_entries = _parse_porcelain_z(porcelain.stdout)
    if dirty_entries:
        sample = [e['path'] for e in dirty_entries[:10]]
        raise HandoffError(
            'target_dirty',
            f"Target checkout has uncommitted or untracked changes ({', '.join(sample)}). "
            'Refusing to overwrite; commit, stash, or clean the target checkout first.',
            status=409,
            details={'dirty_files': [e['path'] for e in dirty_entries[:20]]},
        )

    # Repo identity check
    expected_roots = set(repo_meta.get('root_commits') or [])
    expected_canon = str(repo_meta.get('origin_canonical') or '')
    target_identity = _repo_identity(target_root)
    target_roots = _all_root_commits(target_root)
    if expected_roots or expected_canon:
        roots_overlap = bool(expected_roots & target_roots)
        origin_match = bool(expected_canon and target_identity['origin_canonical'] == expected_canon)
        if not roots_overlap and not (_is_shallow(target_root) and origin_match):
            raise HandoffError(
                'repo_mismatch',
                'Target checkout belongs to a different git repository than the transfer bundle.',
                status=409,
            )

    other_wt = _branch_other_worktree(target_root, branch)
    if other_wt:
        raise HandoffError(
            'branch_in_other_worktree',
            f"Branch '{branch}' is currently checked out in another worktree ({other_wt}).",
            status=409,
        )

    orig_target_branch_sha = _branch_tip(target_root, branch)
    orig_target_branch_exists = orig_target_branch_sha is not None

    if verified.commits_bundle is not None:
        v_done = _git_text(['bundle', 'verify', os.fspath(verified.commits_bundle)], target_root)
        if v_done.returncode != 0:
            detail = (v_done.stderr or v_done.stdout or '').strip()[-800:]
            raise HandoffError(
                'missing_base_commit',
                f'Target repository is missing base commits required by this transfer bundle. '
                f'Fetch from remote and retry. ({detail})',
                status=409,
            )
    else:
        if not _commit_exists(target_root, head_sha):
            raise HandoffError(
                'missing_base_commit',
                f'Target repository does not contain commit {head_sha[:10]}. Fetch from remote and retry.',
                status=409,
            )

    # Phase 3: Stage and validate everything in a temporary shared clone (target repo stays untouched!).
    stage_repo = tmp / 'stage_repo'
    common_git_dir = _git_common_dir(target_root)
    _git_ok(
        ['clone', '--shared', '--no-checkout', '--quiet', os.fspath(common_git_dir), os.fspath(stage_repo)],
        tmp,
        'creating staging clone',
    )
    if verified.commits_bundle is not None:
        _git_ok(
            ['fetch', '--no-tags', os.fspath(verified.commits_bundle),
             f'refs/heads/{branch}:refs/handoff/incoming'],
            stage_repo,
            'staging commits from bundle',
            status=409,
            code='invalid_bundle',
        )
        fetched_sha = _git_ok(['rev-parse', 'refs/handoff/incoming^{commit}'], stage_repo,
                              'verifying bundled commit tip')
        if fetched_sha != head_sha:
            raise HandoffError(
                'checksum_mismatch',
                f'Bundled branch tip ({fetched_sha[:10]}) does not match manifest HEAD ({head_sha[:10]}).',
                status=400,
            )
    else:
        if not _commit_exists(stage_repo, head_sha):
            raise HandoffError(
                'missing_base_commit',
                f'Commit {head_sha[:10]} is not present in target repository.',
                status=409,
            )

    # Divergence check (now that bundled commits exist in stage_repo)
    if base_head_sha and not _is_ancestor(stage_repo, base_head_sha, head_sha):
        raise HandoffError(
            'invalid_bundle',
            f'Manifest base commit {base_head_sha[:10]} is not an ancestor of {head_sha[:10]}.',
            status=400,
        )
    if orig_target_branch_exists and orig_target_branch_sha:
        if not _is_ancestor(stage_repo, orig_target_branch_sha, head_sha):
            raise HandoffError(
                'branch_diverged',
                f"Target branch '{branch}' ({orig_target_branch_sha[:10]}) has diverged from or is ahead of "
                f"the incoming branch ({head_sha[:10]}). Reconcile changes first; refusing to overwrite.",
                status=409,
                details={
                    'branch': branch,
                    'target_branch_sha': orig_target_branch_sha,
                    'incoming_head_sha': head_sha,
                },
            )

    # Compute files added/deleted by incoming commits relative to target_root's current HEAD
    added_by_commits: set[str] = set()
    deleted_by_commits: set[str] = set()
    if orig_head_sha != head_sha:
        commit_added_raw = _git_bytes(
            ['-c', 'core.quotePath=false', 'diff', '--no-renames', '--name-only', '--diff-filter=A', '-z',
             orig_head_sha, head_sha],
            stage_repo,
        )
        if commit_added_raw.returncode != 0:
            raise HandoffError('git_failed', 'Failed to inspect files added by incoming commits.')
        added_by_commits.update(_parse_nul_paths(commit_added_raw.stdout))

        commit_deleted_raw = _git_bytes(
            ['-c', 'core.quotePath=false', 'diff', '--no-renames', '--name-only', '--diff-filter=D', '-z',
             orig_head_sha, head_sha],
            stage_repo,
        )
        if commit_deleted_raw.returncode != 0:
            raise HandoffError('git_failed', 'Failed to inspect files deleted by incoming commits.')
        deleted_by_commits.update(_parse_nul_paths(commit_deleted_raw.stdout))

    # Checkout incoming HEAD and test-apply staged + unstaged patches in stage_repo
    _git_ok(['-c', 'core.autocrlf=false', 'checkout', '--quiet', '--detach', head_sha], stage_repo,
            'staging checkout')
    added_by_staged: set[str] = set()
    deleted_by_staged: set[str] = set()
    added_by_unstaged: set[str] = set()
    if verified.staged_patch is not None:
        _git_ok(
            ['-c', 'core.autocrlf=false', '-c', 'core.safecrlf=false',
             'apply', '--index', os.fspath(verified.staged_patch)],
            stage_repo,
            'staging staged changes',
            status=409,
            code='apply_failed',
        )
        added_raw = _git_bytes(['-c', 'core.quotePath=false', 'diff', '--cached', '--no-renames',
                                '--name-only', '--diff-filter=A', '-z'], stage_repo)
        if added_raw.returncode != 0:
            raise HandoffError('git_failed', 'Failed to inspect files added by staged patch.')
        added_by_staged.update(_parse_nul_paths(added_raw.stdout))
        deleted_raw = _git_bytes(['-c', 'core.quotePath=false', 'diff', '--cached', '--no-renames',
                                  '--name-only', '--diff-filter=D', '-z'], stage_repo)
        if deleted_raw.returncode != 0:
            raise HandoffError('git_failed', 'Failed to inspect files deleted by staged patch.')
        deleted_by_staged.update(_parse_nul_paths(deleted_raw.stdout))
    if verified.unstaged_patch is not None:
        before_untracked = set(_list_all_untracked(stage_repo))
        _git_ok(
            ['-c', 'core.autocrlf=false', '-c', 'core.safecrlf=false',
             'apply', os.fspath(verified.unstaged_patch)],
            stage_repo,
            'staging unstaged changes',
            status=409,
            code='apply_failed',
        )
        after_untracked = set(_list_all_untracked(stage_repo))
        added_by_unstaged.update(after_untracked - before_untracked)

    # Verify untracked files won't collide with any file at incoming HEAD or created by patches
    _assert_no_untracked_collisions(stage_repo, untracked_entries)

    # Verify NO incoming file (from commits, staged/unstaged patches, or untracked archive)
    # collides with any pre-existing file in target_root (including gitignored files!) before mutating anything.
    tracked_head_raw = _git_bytes(
        ['-c', 'core.quotePath=false', 'ls-tree', '-r', '--name-only', '-z', orig_head_sha],
        stage_repo,
    )
    if tracked_head_raw.returncode != 0:
        raise HandoffError('git_failed', 'Failed to inspect tracked files in target HEAD.')
    tracked_in_target_head = set(_parse_nul_paths(tracked_head_raw.stdout))
    deleted_tracked_by_commits = deleted_by_commits & tracked_in_target_head
    deleted_tracked_by_commits_or_staged = (deleted_by_commits | deleted_by_staged) & tracked_in_target_head

    untracked_rel_paths = {e['path'] for e in untracked_entries}
    _assert_no_path_collisions(
        target_root,
        sorted(added_by_commits),
        label='Incoming file',
        tracked_in_head=tracked_in_target_head,
        deleted_tracked_paths=deleted_tracked_by_commits,
    )
    post_commit_candidates = sorted(
        (added_by_staged - deleted_tracked_by_commits)
        | (added_by_unstaged - deleted_tracked_by_commits_or_staged)
        | (untracked_rel_paths - deleted_tracked_by_commits_or_staged)
    )
    _assert_no_path_collisions(
        target_root,
        post_commit_candidates,
        label='Incoming file',
        tracked_in_head=tracked_in_target_head,
        deleted_tracked_paths=deleted_tracked_by_commits_or_staged,
    )

    # Phase 4: Apply to target_root atomically with full rollback on any failure.
    handoff_id = str(manifest.get('handoff_id') or uuid.uuid4().hex)
    safe_hid = re.sub(r'[^A-Za-z0-9_-]', '', handoff_id)[:40] or uuid.uuid4().hex
    temp_ref = f'refs/handoff-tmp/{safe_hid}'
    temp_ref_created = False
    copied_untracked: list[Path] = []
    created_dirs: list[Path] = []
    created_by_patches: set[str] = set()
    patches_applied = False
    branch_changed = False

    # Snapshot parent directories of patch-added files that already exist before Phase 4
    # so rollback never removes pre-existing empty directories on the receiver.
    preexisting_patch_dirs: set[Path] = set()
    for rel in added_by_staged | added_by_unstaged:
        parsed_rel = validate_rel_path(rel)
        cur_dir = target_root
        for part in parsed_rel.parts[:-1]:
            cur_dir = cur_dir / part
            try:
                dir_st = os.lstat(cur_dir)
            except OSError:
                break
            if stat.S_ISDIR(dir_st.st_mode):
                preexisting_patch_dirs.add(cur_dir)
            else:
                break

    try:
        # 4a. Load bundled commits into a temporary ref
        if verified.commits_bundle is not None:
            if _on_apply_step:
                _on_apply_step('commits')
            temp_ref_created = True
            _git_ok(
                ['fetch', '--no-tags', os.fspath(verified.commits_bundle),
                 f'refs/heads/{branch}:{temp_ref}'],
                target_root,
                'importing commits into target repository',
            )
            imported_sha = _git_ok(['rev-parse', f'{temp_ref}^{{commit}}'], target_root,
                                   'verifying imported commit tip')
            if imported_sha != head_sha:
                raise HandoffError('checksum_mismatch', 'Imported commit tip does not match manifest HEAD.')

        # 4b. Fast-forward or switch to target branch (never git reset --hard)
        if _on_apply_step:
            _on_apply_step('branch')
        if orig_branch == branch:
            if orig_head_sha != head_sha:
                _git_ok(['-c', 'core.autocrlf=false', 'merge', '--ff-only', '--quiet', head_sha],
                        target_root, 'fast-forwarding target branch', status=409, code='branch_diverged')
                branch_changed = True
        else:
            if orig_target_branch_exists and orig_target_branch_sha:
                if orig_target_branch_sha != head_sha:
                    _git_ok(['update-ref', f'refs/heads/{branch}', head_sha, orig_target_branch_sha],
                            target_root, 'updating target branch ref', status=409, code='branch_diverged')
                branch_changed = True
                _git_ok(['-c', 'core.autocrlf=false', 'checkout', '--quiet', branch],
                        target_root, f"checking out branch '{branch}'")
            else:
                branch_changed = True
                _git_ok(['-c', 'core.autocrlf=false', 'checkout', '--quiet', '-b', branch, head_sha],
                        target_root, f"creating branch '{branch}'")

        # 4c. Apply staged tracked changes (preserving staged index state)
        if verified.staged_patch is not None:
            if _on_apply_step:
                _on_apply_step('staged')
            staged_candidates = [
                (rel, target_root / validate_rel_path(rel))
                for rel in sorted(added_by_staged)
            ]
            existed_before_staged = {
                rel for rel, path in staged_candidates if _non_dir_exists_lstat(path)
            }
            patches_applied = True
            try:
                _git_ok(
                    ['-c', 'core.autocrlf=false', '-c', 'core.safecrlf=false',
                     'apply', '--index', os.fspath(verified.staged_patch)],
                    target_root,
                    'applying staged changes',
                )
            finally:
                for rel, path in staged_candidates:
                    if rel not in existed_before_staged and _non_dir_exists_lstat(path):
                        created_by_patches.add(rel)

        # 4d. Apply unstaged tracked changes (working tree only)
        if verified.unstaged_patch is not None:
            if _on_apply_step:
                _on_apply_step('unstaged')
            unstaged_candidates = [
                (rel, target_root / validate_rel_path(rel))
                for rel in sorted(added_by_unstaged)
            ]
            existed_before_unstaged = {
                rel for rel, path in unstaged_candidates if _non_dir_exists_lstat(path)
            }
            patches_applied = True
            try:
                _git_ok(
                    ['-c', 'core.autocrlf=false', '-c', 'core.safecrlf=false',
                     'apply', os.fspath(verified.unstaged_patch)],
                    target_root,
                    'applying unstaged changes',
                )
            finally:
                for rel, path in unstaged_candidates:
                    if rel not in existed_before_unstaged and _non_dir_exists_lstat(path):
                        created_by_patches.add(rel)

        # 4e. Copy verified untracked files exclusively
        if verified.untracked_dir is not None and untracked_entries:
            if _on_apply_step:
                _on_apply_step('untracked')
            _copy_verified_untracked(
                verified.untracked_dir,
                target_root,
                untracked_entries,
                copied_untracked,
                created_dirs,
            )

        # 4f. Clean up temp ref
        if temp_ref_created:
            cleanup = _git_bytes(['update-ref', '-d', temp_ref], target_root)
            if cleanup.returncode != 0:
                detail = (cleanup.stderr or cleanup.stdout or b'').decode('utf-8', errors='replace').strip()[-300:]
                logger.warning(
                    'Failed to delete temporary handoff ref %s in %s (exit %d): %s',
                    temp_ref,
                    target_root,
                    cleanup.returncode,
                    detail or 'unknown error',
                )
    except BaseException as exc:
        rollback_ok, rollback_failures = _rollback_target(
            target_root,
            orig_branch=orig_branch,
            orig_head_sha=orig_head_sha,
            branch=branch,
            orig_target_branch_exists=orig_target_branch_exists,
            orig_target_branch_sha=orig_target_branch_sha,
            temp_ref=temp_ref if temp_ref_created else '',
            copied_untracked=copied_untracked,
            created_dirs=created_dirs,
            created_by_patches=sorted(created_by_patches),
            patches_applied=patches_applied,
            branch_changed=branch_changed,
            preexisting_patch_dirs=preexisting_patch_dirs,
        )
        if isinstance(exc, HandoffError):
            exc.details['rolled_back'] = rollback_ok
            if not rollback_ok:
                exc.details['rollback_failures'] = rollback_failures
                exc.message = f'{exc.message} (rollback incomplete: {"; ".join(rollback_failures)})'
            raise
        if rollback_ok:
            msg = f'Failed while applying transfer bundle (target rolled back cleanly): {exc}'
            details: dict[str, Any] = {'rolled_back': True, 'cause': str(exc)}
        else:
            msg = (
                f'Failed while applying transfer bundle and rollback did not fully succeed '
                f'({"; ".join(rollback_failures)}): {exc}'
            )
            details = {
                'rolled_back': False,
                'rollback_failures': rollback_failures,
                'cause': str(exc),
            }
        raise HandoffError(
            'apply_failed',
            msg,
            status=500,
            details=details,
        ) from None

    return {
        'ok': True,
        'handoff_id': handoff_id,
        'target_path': str(target_root),
        'branch': branch,
        'head_sha': head_sha,
        'base_head_sha': base_head_sha,
        'commit_count': int(git_meta.get('commit_count') or 0),
        'staged_count': len(manifest.get('files', {}).get('staged') or []),
        'unstaged_count': len(manifest.get('files', {}).get('unstaged') or []),
        'untracked_count': len(untracked_entries),
        'excluded_secrets': list(manifest.get('excluded_secrets') or []),
        'include_secrets': bool(manifest.get('include_secrets', False)),
    }


# ---------------------------------------------------------------------------
# Optional sender stash (ONLY called after confirmed receiver apply)
# ---------------------------------------------------------------------------


def stash_sender_changes(
    repo_path: Path,
    *,
    handoff_id: str,
    target_device_name: str,
    transferred_paths: list[str] | None = None,
    excluded_secrets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Stash uncommitted changes on the sender after a confirmed transfer.

    Never deletes files or runs ``git reset --hard``. When secret files were
    excluded from the transfer, only stashes the paths that were transferred so
    excluded local secrets stay intact on the sender.
    """
    root = _resolve_repo_root(repo_path)
    with _repo_write_lock(root):
        porcelain = _git_bytes(['-c', 'core.quotePath=false', 'status', '--porcelain=v1', '-uall', '-z'], root)
        dirty = _parse_porcelain_z(porcelain.stdout) if porcelain.returncode == 0 else []
        if not dirty:
            return {'stashed': False, 'reason': 'clean', 'stash_ref': '', 'message': ''}

        msg = f'cognitrix-handoff: transferred to {target_device_name} ({handoff_id[:12]})'
        env_args: list[str] = []
        if _git_bytes(['config', 'user.name'], root).returncode != 0:
            env_args += ['-c', 'user.name=Cognitrix', '-c', 'user.email=handoff@cognitrix.local']

        if excluded_secrets:
            paths_to_stash = [p for p in (transferred_paths or []) if p]
            if not paths_to_stash:
                return {'stashed': False, 'reason': 'only_excluded_secrets', 'stash_ref': '', 'message': ''}
            args = ['--literal-pathspecs', *env_args, 'stash', 'push', '-u', '-m', msg, '--', *paths_to_stash]
        else:
            args = [*env_args, 'stash', 'push', '-u', '-m', msg]

        _git_ok(args, root, 'git stash push')
        return {'stashed': True, 'reason': 'stashed', 'stash_ref': 'stash@{0}', 'message': msg}
