"""What changed in a chat's folders on a real computer, whoever changed it.

Write and Edit record their own changes (record.py), but an agent also
changes files with shell commands, and a coding agent CLI (Claude Code,
Codex...) edits with its own tools, which never pass through Cognitrix. So,
like the sandbox's copy of a folder, each chat keeps a baseline of its
writable folders here: the files as they were when the chat first worked
there. After every turn the folders are compared with it and every file that
differs is a change the person can review, accept or put back.

The baseline is cheap where it can be: a file git already keeps, unchanged
since the last ``git add``, is only noted by its blob id; other text files are
copied into a small content store under ``~/.cognitrix/file-history``. A file
the person changes between turns becomes part of the baseline again, unless
the chat already changed it.

This runs where the files are: on this machine, or on a paired PC / group
device (``FILE_SNAPSHOT`` calls, computer/paired/connector.py). All of it
blocks; callers use ``asyncio.to_thread``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import threading
import time
import uuid
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cognitrix.common.encoding import strip_pyinstaller_env

logger = logging.getLogger('cognitrix.log')

# The call a server makes to a paired PC (cognitrix/computer/paired/connector.py).
FILE_SNAPSHOT = '__file_snapshot__'

MAX_TEXT = 400_000          # bytes: bigger files are noted, not diffed
MAX_FILES = 30_000          # files listed per chat (every folder together)
MAX_BASELINE_BYTES = 150 * 1024 * 1024   # copied per baseline; past it, files are noted only
MAX_REPORT = 300            # changed files reported per turn
LIST_SECONDS = 30           # a listing stops after this long (huge folders)
COPY_SECONDS = 30           # copying texts into a baseline stops after this long
LOCK_SECONDS = 20           # a turn waits this long for the chat's baseline, then goes on without it
KEEP_DAYS = 30
SKIP_DIRS = frozenset({
    'node_modules', 'venv', 'env', '__pycache__', 'site-packages', 'dist', 'build', 'target', 'coverage',
    'Pods', 'DerivedData', 'bower_components', '$RECYCLE.BIN', 'System Volume Information', 'AppData', 'Library',
})
SKIP_FILES = frozenset({'.DS_Store', 'Thumbs.db', 'desktop.ini'})

# A baseline entry's ``ref``: where its text from before lives.
BIG = 'big'          # too big to diff
BINARY = 'bin'       # not text
UNKEPT = ''          # past the copy budget: changed, but the old text isn't known

_locks_guard = threading.Lock()
_locks: dict[str, threading.Lock] = {}
_pruned_at = 0.0


class Busy(Exception):
    """Another turn of this chat still has its baseline."""


def _chat_lock(session_id: str) -> threading.Lock:
    """One chat's baseline is read and written by one turn at a time; other
    chats don't wait for it."""
    with _locks_guard:
        if len(_locks) > 2000:
            for key in [k for k, v in _locks.items() if not v.locked()]:
                _locks.pop(key, None)
        return _locks.setdefault(str(session_id), threading.Lock())


class _held:
    """The chat's baseline lock, waited for at most LOCK_SECONDS: a baseline
    that is slow to take never holds a chat's later turns."""

    def __init__(self, session_id: str):
        self.lock = _chat_lock(session_id)

    def __enter__(self) -> None:
        if not self.lock.acquire(timeout=LOCK_SECONDS):
            raise Busy()

    def __exit__(self, *exc: Any) -> None:
        self.lock.release()


def home() -> Path:
    from cognitrix.config import settings
    return Path(settings.workdir) / 'file-history'


def _manifest_path(session_id: str) -> Path:
    safe = ''.join(c for c in str(session_id) if c.isalnum() or c in '-_')[:80] or 'chat'
    return home() / 'chats' / f'{safe}.json'


def _blob_path(sha: str) -> Path:
    return home() / 'blobs' / sha[:2] / sha


# ---------------------------------------------------------------------------
# Listing folders
# ---------------------------------------------------------------------------

def _run_git(args: list[str], cwd: str, timeout: int = 60) -> bytes | None:
    git = shutil.which('git')
    if not git:
        return None
    kwargs: dict[str, Any] = {}
    if os.name == 'nt':
        kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
    # The folder is one an agent writes in, so nothing its git settings name
    # may run (a file-watcher command, hooks), and these reads never take the
    # repository's locks or rewrite its index.
    safe = ['-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=', '-c', 'core.untrackedCache=false']
    env = strip_pyinstaller_env(dict(os.environ))
    env.update({'GIT_OPTIONAL_LOCKS': '0', 'GIT_TERMINAL_PROMPT': '0'})
    try:
        got = subprocess.run([git, *safe, '-C', cwd, *args], capture_output=True, timeout=timeout,  # noqa: S603
                             stdin=subprocess.DEVNULL, env=env, **kwargs)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return got.stdout if got.returncode == 0 else None


def _in_repo(folder: str) -> bool:
    out = _run_git(['rev-parse', '--is-inside-work-tree'], folder, timeout=20)
    return bool(out) and out.strip() == b'true'


def _split(out: bytes | None) -> list[str]:
    return [p for p in (out or b'').decode('utf-8', 'replace').split('\0') if p]


@dataclass
class Listing:
    files: dict[str, tuple[int, int]] = field(default_factory=dict)
    """Full path -> (mtime_ns, size)."""
    clean: dict[str, str] = field(default_factory=dict)
    """Full path -> 'g:<blob>:<repo dir>' for files git has as they are (only with refs)."""
    cloud: set[str] = field(default_factory=set)
    """Files kept only in the cloud: noted by size and time, never opened."""
    full: bool = True
    """False when the listing stopped early (MAX_FILES or LIST_SECONDS)."""
    deadline: float = field(default_factory=lambda: time.monotonic() + LIST_SECONDS)

    def left(self, most: int) -> int:
        """Seconds a git call may take: never far past the listing's deadline."""
        return max(1, min(most, int(self.deadline - time.monotonic()) + 1))

    def stop(self) -> bool:
        if len(self.files) >= MAX_FILES or time.monotonic() > self.deadline:
            self.full = False
            return True
        return False


# Windows: a file kept only in the cloud (OneDrive and the like). Opening it
# downloads it, which can take minutes or wait on a sign-in, so it is only
# noted by its size and time (the baseline still knows it existed).
_CLOUD_ONLY = 0x1000 | 0x40000 | 0x400000   # OFFLINE | RECALL_ON_OPEN | RECALL_ON_DATA_ACCESS


def _cloud_only(st: os.stat_result) -> bool:
    return bool(getattr(st, 'st_file_attributes', 0) & _CLOUD_ONLY)


def _stat_into(listing: Listing, path: str) -> None:
    try:
        st = os.stat(path)
    except OSError:
        return
    if not os.path.isfile(path) or os.path.islink(path):
        return
    listing.files[path] = (st.st_mtime_ns, st.st_size)
    if _cloud_only(st):
        listing.cloud.add(path)


def _add_repo(where: str, listing: Listing, refs: bool) -> bool:
    """Files git keeps in ``where`` (tracked plus new, not ignored). False
    when git can't list them."""
    names = _split(_run_git(['ls-files', '-co', '--exclude-standard', '-z'], where, timeout=listing.left(120)))
    if not names and _run_git(['rev-parse', '--git-dir'], where, timeout=listing.left(20)) is None:
        return False
    for rel in names:
        if listing.stop():
            break
        if os.path.basename(rel) in SKIP_FILES:
            continue
        _stat_into(listing, os.path.normpath(os.path.join(where, rel)))
    if refs:
        dirty = set(_split(_run_git(['diff-files', '--name-only', '--relative', '-z'], where,
                                    timeout=listing.left(120))))
        for line in _split(_run_git(['ls-files', '-s', '-z'], where, timeout=listing.left(120))):
            head, _, rel = line.partition('\t')
            parts = head.split()
            if len(parts) < 3 or parts[2] != '0' or rel in dirty or not parts[0].startswith('100'):
                continue
            full = os.path.normpath(os.path.join(where, rel))
            if full in listing.files:
                listing.clean[full] = f'g:{parts[1]}:{where}'
    return True


def _linked(path: str) -> bool:
    """A symlink or a Windows junction: it can lead out of the folder."""
    return os.path.islink(path) or getattr(os.path, 'isjunction', lambda _p: False)(path)


def list_folder(root: str, listing: Listing, refs: bool = False) -> None:
    root = os.path.normpath(root)
    if not os.path.isdir(root):
        return
    if _in_repo(root) and _add_repo(root, listing, refs):
        return
    for dirpath, dirnames, filenames in os.walk(root):
        if listing.stop():
            break
        if dirpath != root and ('.git' in dirnames or '.git' in filenames) and _add_repo(dirpath, listing, refs):
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith('.')
                       and not _linked(os.path.join(dirpath, d))]
        for name in filenames:
            if listing.stop():
                dirnames[:] = []
                break
            if name in SKIP_FILES:
                continue
            _stat_into(listing, os.path.join(dirpath, name))


def _listing(roots: list[str], refs: bool = False) -> Listing:
    if len(roots) <= 1:
        listing = Listing()
        for root in roots:
            list_folder(root, listing, refs)
        return listing
    # Several folders are listed side by side (git takes seconds on a big
    # repository, and the end of each turn waits for this), then put together.
    from concurrent.futures import ThreadPoolExecutor

    listing = Listing()
    parts = [Listing(deadline=listing.deadline) for _ in roots]
    with ThreadPoolExecutor(max_workers=min(4, len(roots)), thread_name_prefix='folder-list') as pool:
        list(pool.map(lambda pair: list_folder(pair[0], pair[1], refs), zip(roots, parts, strict=True)))
    for part in parts:
        listing.files.update(part.files)
        listing.clean.update(part.clean)
        listing.cloud.update(part.cloud)
        listing.full = listing.full and part.full
    if len(listing.files) > MAX_FILES:
        listing.full = False
    return listing


# ---------------------------------------------------------------------------
# Texts
# ---------------------------------------------------------------------------

def as_text(data: bytes) -> str:
    """Bytes as the file tools read text: UTF-8, line ends made \\n."""
    return data.decode('utf-8', 'replace').replace('\r\n', '\n').replace('\r', '\n')


def _binary(data: bytes) -> bool:
    return b'\0' in data[:8192]


def _store(data: bytes) -> str:
    sha = hashlib.sha256(data).hexdigest()
    path = _blob_path(sha)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f'.{uuid.uuid4().hex}.tmp')
        tmp.write_bytes(zlib.compress(data, 6))
        os.replace(tmp, path)
    return f'b:{sha}'


def _ref_for(path: str, size: int, listing: Listing, budget: list[int], roots: list[str],
             until: float = float('inf')) -> str:
    if size > MAX_TEXT:
        return BIG
    if path in listing.clean:
        return listing.clean[path]
    if path in listing.cloud:
        return UNKEPT
    if budget[0] < size or time.monotonic() > until or not _inside(path, roots):
        return UNKEPT
    try:
        with open(path, 'rb') as fh:
            data = fh.read(MAX_TEXT + 1)
    except OSError:
        return UNKEPT
    if len(data) > MAX_TEXT:
        return BIG
    if _binary(data):
        return BINARY
    budget[0] -= len(data)
    return _store(data)


def _read_ref(ref: str) -> bytes | None:
    if ref.startswith('b:'):
        try:
            return zlib.decompress(_blob_path(ref[2:]).read_bytes())
        except (OSError, zlib.error):
            return None
    if ref.startswith('g:'):
        sha, _, where = ref[2:].partition(':')
        return _run_git(['cat-file', 'blob', sha], where, timeout=30)
    return None


# ---------------------------------------------------------------------------
# The chat's baseline
# ---------------------------------------------------------------------------

def _load(session_id: str) -> dict[str, Any]:
    try:
        data = json.loads(_manifest_path(session_id).read_text(encoding='utf-8'))
        if isinstance(data, dict):
            data.setdefault('roots', [])
            data.setdefault('files', {})
            data.setdefault('touched', [])
            return data
    except (OSError, ValueError):
        pass
    return {'roots': [], 'files': {}, 'touched': []}


def _save(session_id: str, data: dict[str, Any]) -> None:
    path = _manifest_path(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f'.{uuid.uuid4().hex}.tmp')
    tmp.write_text(json.dumps(data, separators=(',', ':')), encoding='utf-8')
    os.replace(tmp, path)


def _under(path: str, roots: list[str]) -> bool:
    for root in roots:
        root = os.path.normpath(root)
        if path == root or path.startswith(root.rstrip('\\/') + os.sep):
            return True
    return False


def too_broad(root: str) -> bool:
    """The home folder, a folder that holds it, or a whole drive: far too
    much to keep a baseline of (the main assistant works in home). Write and
    Edit still record their own changes there."""
    root = os.path.normcase(os.path.normpath(root))
    if os.path.dirname(root) == root or os.path.splitdrive(root)[1] in ('', os.sep):
        return True
    try:
        user_home = os.path.normcase(os.path.normpath(str(Path.home())))
    except (OSError, RuntimeError, KeyError):
        return False
    return user_home == root or user_home.startswith(root.rstrip('\\/') + os.sep)


def _clean_roots(roots: list[str], broad: bool = False) -> list[str]:
    """Folders as one baseline keeps them: too broad ones left out (unless
    ``broad``), and a folder inside another listed one dropped."""
    out: list[str] = []
    for r in roots:
        r = os.path.normpath(str(r or ''))
        if r and (broad or not too_broad(r)) and os.path.isdir(r) and r not in out:
            out.append(r)
    # A folder inside another listed one is covered by it.
    return [r for r in out if not any(o != r and _under(r, [o]) for o in out)]


def begin(session_id: str, roots: list[str]) -> dict[str, Any]:
    """Before a turn: a baseline for folders the chat hasn't worked in yet,
    and the person's own changes since the last turn taken in."""
    roots = _clean_roots(roots)
    if not session_id or not roots:
        return {'roots': 0}
    _maybe_prune()
    with _held(session_id):
        data = _load(session_id)
        known = [r for r in data['roots'] if r in roots]
        new = [r for r in roots if r not in data['roots']]
        files: dict[str, list] = data['files']
        touched = set(data['touched'])
        budget = [MAX_BASELINE_BYTES]
        until = time.monotonic() + COPY_SECONDS
        # When a baseline listing stopped early, a file missing from it that
        # is older than this wasn't made by the turn.
        data['at_ns'] = time.time_ns() - 2_000_000_000
        if new:
            listing = _listing(new, refs=True)
            for path, (mtime, size) in listing.files.items():
                if path not in files:
                    files[path] = [mtime, size, _ref_for(path, size, listing, budget, roots, until)]
            data['roots'] = [*data['roots'], *new]
            if not listing.full:
                data['partial'] = True
        if known:
            listing = _listing(known)
            for path, (mtime, size) in listing.files.items():
                if path in touched:
                    continue
                old = files.get(path)
                if old is None or old[0] != mtime or old[1] != size:
                    files[path] = [mtime, size, _ref_for(path, size, listing, budget, roots, until)]
            if listing.full:
                for path in [p for p in files if p not in listing.files and p not in touched and _under(p, known)]:
                    files.pop(path, None)
        _save(session_id, data)
        return {'roots': len(roots), 'new': len(new), 'files': len(files)}


@dataclass
class Change:
    path: str
    before: str | None = None
    """None: the file didn't exist when the chat started."""
    after: str | None = None
    """None: the file is gone."""
    same: bool = False
    """The file is back to how it was: the change is over."""
    binary: bool = False
    too_big: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {'path': self.path, 'before': self.before, 'after': self.after, 'same': self.same,
                'binary': self.binary, 'too_big': self.too_big}


def _inside(path: str, roots: list[str]) -> bool:
    """A regular file (not a link) whose real place is inside ``roots``, so
    nothing outside the chat's folders is ever read through a link."""
    if os.path.islink(path):
        return False
    real = os.path.realpath(path)
    return _under(real, [os.path.realpath(r) for r in roots])


def _current(path: str, roots: list[str]) -> tuple[bytes | None, bool]:
    """(bytes, too big). None when the file is gone, unreadable, or not
    really inside ``roots``."""
    if os.path.lexists(path) and not _inside(path, roots):
        return None, False
    try:
        size = os.path.getsize(path)
    except OSError:
        return None, False
    if size > MAX_TEXT:
        return b'', True
    try:
        with open(path, 'rb') as fh:
            data = fh.read(MAX_TEXT + 1)
    except OSError:
        return None, False
    return (b'', True) if len(data) > MAX_TEXT else (data, False)


def _allowed_roots(data: dict[str, Any], allowed: list[str] | None) -> list[str]:
    """The chat's baselined folders that may still be read: on a PC, only
    those it shares now (a folder unshared since is left alone)."""
    roots = [r for r in data['roots'] if os.path.isdir(r) and not too_broad(r)]
    if allowed is None:
        return roots
    ok = _clean_roots(allowed, broad=True)
    return [r for r in roots if _under(r, ok)]


def finish(session_id: str, with_text: bool = True, allowed: list[str] | None = None) -> list[Change]:
    """After a turn: every file in the chat's folders that isn't as it was
    when the chat started, plus files that just went back (``same``)."""
    if not session_id:
        return []
    with _held(session_id):
        data = _load(session_id)
        roots = _allowed_roots(data, allowed)
        if not roots:
            return []
        files: dict[str, list] = data['files']
        touched = set(data['touched'])
        listing = _listing(roots)
        candidates = set(touched)
        since = int(data.get('at_ns') or 0) if data.get('partial') else 0
        for path, (mtime, size) in listing.files.items():
            old = files.get(path)
            if old is None and (mtime < since or path in listing.cloud):
                continue
            if old is None or old[0] != mtime or old[1] != size:
                candidates.add(path)
        if listing.full:
            candidates |= {p for p in files if p not in listing.files and _under(p, roots)}
        out: list[Change] = []
        for path in sorted(candidates):
            base = files.get(path)
            if not _under(path, roots):
                continue
            now_bytes, now_big = _current(path, roots)
            if base is None and now_bytes is None:
                touched.discard(path)
                continue
            ref = base[2] if base else None
            change = Change(path)
            if base is not None and ref in (BIG, BINARY, UNKEPT):
                # Only the size and time are known from before.
                if now_bytes is not None and (base[0], base[1]) == listing.files.get(path, (None, None)):
                    if path in touched:
                        change.same = True
                        out.append(change)
                    touched.discard(path)
                    continue
                change.too_big = ref == BIG or now_big
                change.binary = ref == BINARY or (now_bytes is not None and _binary(now_bytes))
                if ref == UNKEPT and not change.too_big and not change.binary:
                    change.too_big = True
                change.after = None if now_bytes is None else ''
                change.before = ''
            else:
                old_bytes = _read_ref(ref) if ref else None
                if base is not None and old_bytes is None:
                    change.too_big = True
                    change.before = ''
                    change.after = None if now_bytes is None else ''
                elif now_bytes is not None and old_bytes is not None and now_bytes == old_bytes:
                    if path in touched:
                        change.same = True
                        out.append(change)
                    touched.discard(path)
                    continue
                elif now_big or (now_bytes is not None and _binary(now_bytes)) or \
                        (old_bytes is not None and _binary(old_bytes)):
                    change.too_big = now_big
                    change.binary = not now_big
                    change.before = None if base is None else ''
                    change.after = None if now_bytes is None else ''
                else:
                    change.before = None if old_bytes is None else as_text(old_bytes)
                    change.after = None if now_bytes is None else as_text(now_bytes)
                    if change.before is not None and change.after is not None and change.before == change.after:
                        if path in touched:
                            change.same = True
                            out.append(change)
                        touched.discard(path)
                        continue
            touched.add(path)
            if not with_text:
                change.before = None if change.before is None else ''
                change.after = None if change.after is None else ''
            out.append(change)
        data['touched'] = sorted(touched)
        _save(session_id, data)
        changed = [c for c in out if not c.same]
        return [c for c in out if c.same] + changed[:MAX_REPORT]


def texts(session_id: str, path: str, allowed: list[str] | None = None) -> Change | None:
    """One changed file's texts (for a PC answering in small pieces)."""
    for change in finish_one(session_id, path, allowed):
        return change
    return None


def finish_one(session_id: str, path: str, allowed: list[str] | None = None) -> list[Change]:
    with _held(session_id):
        data = _load(session_id)
        path = os.path.normpath(path)
        roots = _allowed_roots(data, allowed)
        if path not in set(data['touched']) or not _under(path, roots):
            return []
        base = data['files'].get(path)
        ref = base[2] if base else None
        now_bytes, now_big = _current(path, roots)
        change = Change(path)
        old_bytes = _read_ref(ref) if ref else None
        if now_big or (base is not None and old_bytes is None) or (now_bytes and _binary(now_bytes)):
            change.too_big = True
            change.before = '' if base is not None else None
            change.after = None if now_bytes is None else ''
            return [change]
        change.before = None if base is None else as_text(old_bytes or b'')
        change.after = None if now_bytes is None else as_text(now_bytes)
        return [change]


# ---------------------------------------------------------------------------
# Committed changes
# ---------------------------------------------------------------------------

def _repo_top(folder: str, tops: dict[str, str | None]) -> str | None:
    """The git work tree ``folder`` is in (None outside one)."""
    if folder not in tops:
        out = _run_git(['rev-parse', '--show-toplevel'], folder, timeout=20)
        top = out.decode('utf-8', 'replace').strip() if out else ''
        tops[folder] = os.path.normpath(top) if top else None
    return tops[folder]


def _existing_dir(path: str) -> str:
    """The nearest folder of ``path`` that is still there (a deleted file's
    folder can be gone too)."""
    d = os.path.dirname(path)
    while d and not os.path.isdir(d):
        parent = os.path.dirname(d)
        if parent == d:
            return ''
        d = parent
    return d


def committed(paths: list[str], allowed: list[str] | None = None) -> list[str]:
    """The paths (as given) whose file is exactly as git's last commit has
    it: tracked with nothing staged or unstaged, or deleted with the deletion
    committed. A file outside a git repository, ignored by git, or not yet
    added is never committed. ``allowed``: only files under these folders are
    looked at (a PC's shared folders)."""
    roots = None if allowed is None else _clean_roots(allowed, broad=True)
    tops: dict[str, str | None] = {}
    by_top: dict[str, list[tuple[str, str]]] = {}
    for given in paths:
        if not isinstance(given, str) or not given:
            continue
        path = os.path.normpath(given)
        if roots is not None and not _under(path, roots):
            continue
        if os.path.lexists(path) and (_linked(path) or not os.path.isfile(path)):
            continue
        folder = _existing_dir(path)
        top = _repo_top(folder, tops) if folder else None
        if not top:
            continue
        try:
            rel = os.path.relpath(os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path)),
                                  os.path.realpath(top))
        except ValueError:
            continue
        if rel == os.curdir or rel.startswith(os.pardir):
            continue
        by_top.setdefault(top, []).append((given, rel.replace(os.sep, '/')))
    out: list[str] = []
    for top, items in by_top.items():
        rels = [rel for _, rel in items]
        tracked: set[str] = set()
        dirty: set[str] = set()
        ok = True
        for chunk in [rels[i:i + 200] for i in range(0, len(rels), 200)]:
            listed = _run_git(['--literal-pathspecs', 'ls-files', '-z', '--', *chunk], top, timeout=30)
            status = _run_git(['--literal-pathspecs', 'status', '--porcelain=v1', '-z', '--no-renames',
                               '--untracked-files=no', '--', *chunk], top, timeout=60)
            if listed is None or status is None:
                ok = False
                break
            tracked |= set(_split(listed))
            dirty |= {entry[3:] for entry in _split(status) if len(entry) > 3}
        if not ok:
            continue
        for given, rel in items:
            if rel in dirty:
                continue
            if os.path.lexists(os.path.normpath(given)):
                if rel in tracked:
                    out.append(given)
            elif rel not in tracked and _run_git(['--literal-pathspecs', 'rev-list', '-1', 'HEAD', '--', rel], top,
                                                 timeout=30):
                # Gone, and git's history had it: the deletion was committed.
                out.append(given)
    return out


def drop_committed(session_id: str, paths: list[str], allowed: list[str] | None = None) -> list[str]:
    """The paths that are committed (``committed``), each made part of the
    chat's baseline again as it is now, so a later turn compares with the
    commit and doesn't bring the change back. Nothing while a turn of the
    chat holds its baseline."""
    try:
        with _held(session_id):
            done = committed(paths, allowed)
            if not done:
                return []
            data = _load(session_id)
            roots = [r for r in data['roots'] if os.path.isdir(r)]
            files: dict[str, list] = data['files']
            touched = set(data['touched'])
            budget = [MAX_BASELINE_BYTES]
            changed = False
            for given in done:
                path = os.path.normpath(given)
                touched.discard(path)
                if not _under(path, roots):
                    continue
                changed = True
                try:
                    st = os.stat(path)
                except OSError:
                    files.pop(path, None)
                    continue
                files[path] = [st.st_mtime_ns, st.st_size, _ref_for(path, st.st_size, Listing(), budget, roots)]
            if changed or set(data['touched']) != touched:
                data['touched'] = sorted(touched)
                _save(session_id, data)
            return done
    except Busy:
        return []


def forget(session_id: str) -> None:
    """Drop a chat's baseline (the chat was deleted)."""
    with _chat_lock(session_id):
        try:
            _manifest_path(session_id).unlink()
        except OSError:
            pass


def _maybe_prune() -> None:
    """Once a day: baselines of chats untouched for KEEP_DAYS go, then the
    stored texts nothing points to."""
    global _pruned_at
    now = time.time()
    if now - _pruned_at < 86_400:
        return
    _pruned_at = now
    try:
        chats = home() / 'chats'
        if not chats.is_dir():
            return
        keep: set[str] = set()
        for path in chats.glob('*.json'):
            try:
                if now - path.stat().st_mtime > KEEP_DAYS * 86_400:
                    path.unlink()
                    continue
                data = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            for entry in (data.get('files') or {}).values():
                ref = entry[2] if isinstance(entry, list) and len(entry) > 2 else ''
                if isinstance(ref, str) and ref.startswith('b:'):
                    keep.add(ref[2:])
        blobs = home() / 'blobs'
        if not blobs.is_dir():
            return
        for path in blobs.glob('*/*'):
            if path.name not in keep and now - path.stat().st_mtime > 86_400:
                try:
                    path.unlink()
                except OSError:
                    pass
    except Exception:
        logger.debug('Could not tidy the file history', exc_info=True)


# ---------------------------------------------------------------------------
# On a paired PC
# ---------------------------------------------------------------------------

PC_TEXT = 90_000   # chars of each side a PC sends in one answer
PC_ANSWER = 190_000   # chars of one whole answer (the hub cuts at 200,000)


def pc_call(args: dict[str, Any], roots: list[str], session_id: str) -> dict[str, Any]:
    """On the PC: 'begin' (baseline the shared writable folders), 'finish'
    (changed files, without texts), 'texts' (one file's texts) or
    'committed' (which of the chat's changed files git has committed since)."""
    action = str(args.get('action') or '')
    if action == 'committed':
        paths = [p for p in (args.get('paths') or []) if isinstance(p, str)][:2000]
        return {'paths': drop_committed(session_id, paths, allowed=roots)}
    if action == 'begin':
        return begin(session_id, roots)
    if action == 'finish':
        files = [c.to_dict() for c in finish(session_id, with_text=False, allowed=roots)]
        while files and len(json.dumps({'files': files})) > PC_ANSWER:
            files = files[:len(files) * 3 // 4]
        return {'files': files}
    if action == 'texts':
        change = texts(session_id, str(args.get('path') or ''), allowed=roots)
        if change is None:
            return {'gone': True}
        # Sized as sent: JSON escapes non-ASCII text, so measure the answer itself.
        if (change.before and len(change.before) > PC_TEXT) or (change.after and len(change.after) > PC_TEXT) \
                or len(json.dumps(change.to_dict())) > PC_ANSWER:
            change.too_big = True
            change.before = '' if change.before is not None else None
            change.after = '' if change.after is not None else None
        return change.to_dict()
    raise ValueError(f'Unknown file snapshot action {action!r}')
