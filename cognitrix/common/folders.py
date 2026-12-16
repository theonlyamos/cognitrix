"""Working folders: which folders an agent may use in a chat or task run.

A chat (Session) holds a list of folders. Every folder a person chose can be
read and changed, and one of them is the primary folder: relative paths and the
shell start there. New chats copy the agent's default folders (``Agent.folders``).

The list for the running turn travels in ``ToolExecutionContext.folders``, so
every file tool and the shell resolve paths through :func:`resolve_path` here.
When a turn has no folder list (CLI, internal calls) the app's working folder
(``settings.tools_root``) is the single read & write folder, as before.
"""

from __future__ import annotations

import contextvars
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cognitrix.app_settings import get as app_setting
from cognitrix.common.safe_exec import PathEscapesRoot

READ = 'read'
WRITE = 'write'
MAX_FOLDERS = 20


class FolderError(ValueError):
    """A folder can't be added (missing, blocked or not allowed)."""


class FolderReadOnly(PathEscapesRoot):
    """A write was refused because the folder is read only.

    Subclasses PathEscapesRoot so every file tool that already reports path
    refusals reports this one the same way.
    """


@dataclass(frozen=True)
class Folder:
    path: str
    access: str = WRITE
    name: str = ''
    primary: bool = False

    @property
    def writable(self) -> bool:
        return self.access == WRITE

    @property
    def root(self) -> Path:
        return Path(self.path)

    @property
    def label(self) -> str:
        return self.name or self.root.name or self.path

    def to_dict(self) -> dict[str, Any]:
        return {'path': self.path, 'access': self.access, 'name': self.label, 'primary': self.primary}


# ---------------------------------------------------------------------------
# Blocked and allowed locations
# ---------------------------------------------------------------------------

def _settings():
    from cognitrix.config import settings
    return settings


def workspaces_root() -> Path:
    """Where private scratch folders live (inside the data folder)."""
    return (Path(_settings().workdir) / 'workspaces').resolve()


APPS_FOLDER_NAME = 'apps'


def apps_root() -> Path:
    """Where agents build apps (``~/.cognitrix/apps``), one subfolder per app.

    Every agent may read and write here without asking (see
    :func:`active_folders`), so it can make an app and publish it.
    """
    path = (Path(_settings().workdir) / 'apps').resolve()
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return path


def apps_folder() -> Folder:
    return Folder(path=str(apps_root()), access=WRITE, name=APPS_FOLDER_NAME, primary=False)


def in_apps_root(path: Path) -> bool:
    try:
        return _inside(_norm(Path(os.path.realpath(os.fspath(path)))), _norm(apps_root()))
    except OSError:
        return False


def _apps_folder_allowed(*, restricted: bool | None = None, device_host: bool | None = None) -> bool:
    """Signed-in turns, the CLI and internal calls get the apps folder;
    calls made with an API key (apps' own keys included) don't."""
    from cognitrix.tools.utils import current_execution_context
    ctx = current_execution_context()
    is_device_host = getattr(ctx, 'device_host', False) if device_host is None else bool(device_host)
    if is_device_host:
        return False  # a call from the server on a paired PC: only its shared folders
    try:
        from cognitrix.hosted_apps.runner import apps_enabled
        if not apps_enabled():
            return False
    except Exception:
        pass
    is_restricted = ctx.restricted if restricted is None else bool(restricted)
    return not is_restricted


def with_apps_folder(
    folders: Iterable[Folder],
    *,
    restricted: bool | None = None,
    device_host: bool | None = None,
) -> tuple[Folder, ...]:
    """``folders`` plus the apps folder (read & write) when this turn may use it."""
    folders = tuple(folders)
    if not _apps_folder_allowed(restricted=restricted, device_host=device_host):
        return folders
    apps = apps_folder()
    key = _norm(apps.root)
    out = []
    found = False
    for f in folders:
        if _norm(f.root) == key:
            found = True
            out.append(Folder(f.path, WRITE, f.name, f.primary))
        else:
            out.append(f)
    if not found:
        out.append(apps)
    return tuple(out)


def blocked_paths() -> list[Path]:
    """Locations that can never be added or touched, even inside an allowed folder."""
    home = Path.home()
    names = [
        '.ssh', '.gnupg', '.aws', '.azure', '.kube', '.docker',
        '.config/gcloud', '.config/gh', '.netrc', '.git-credentials', '.pypirc',
        '.mozilla', '.config/google-chrome', '.config/chromium',
        'Library/Keychains', 'Library/Application Support/Google/Chrome',
        'AppData/Local/Google/Chrome/User Data', 'AppData/Roaming/Mozilla',
        'AppData/Local/Microsoft/Edge/User Data', 'AppData/Roaming/Microsoft/Credentials',
    ]
    paths = [home / n for n in names]
    paths.append(Path(_settings().workdir))  # database, keys, uploads, logs
    if os.name == 'nt':
        windir = os.environ.get('SystemRoot') or 'C:\\Windows'
        paths.append(Path(windir))
    else:
        paths += [Path(p) for p in ('/etc', '/proc', '/sys', '/dev', '/boot', '/var/run', '/run')]
    out = []
    for p in paths:
        try:
            out.append(p.expanduser().resolve())
        except OSError:
            continue
    return out


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def is_blocked(path: Path) -> bool:
    path = Path(os.path.normcase(str(path)))
    scratch = Path(os.path.normcase(str(workspaces_root())))
    if _inside(path, scratch):
        return False
    if _inside(path, Path(os.path.normcase(str(apps_root())))):
        return False
    if _inside(path, Path(os.path.normcase(str(_repos_root())))):
        return False  # project repository checkouts: only a chat's own are listed (with_repo_folders)
    for blocked in blocked_paths():
        b = Path(os.path.normcase(str(blocked)))
        # Blocked if the path is inside a blocked location, or would contain
        # one (adding the home folder itself is fine: blocked parts stay
        # blocked by the per-path check in resolve_path).
        if _inside(path, b):
            return True
    if os.name != 'nt' and str(path) == '/':
        return True
    if os.name == 'nt' and re.fullmatch(r'[a-z]:\\?', str(path)):
        return True  # a whole drive
    return False


# Folders this process was told to allow on top of allowed_roots(): the project
# folders of editors connected over the Agent Client Protocol (cognitrix/acp).
# The editor runs `cognitrix acp` on the person's own machine and names the
# folder it has open, so that folder is theirs to give.
_EXTRA_ROOTS: list[Path] = []


def allow_root(path: str | Path) -> None:
    resolved = Path(path).expanduser().resolve()
    if resolved not in _EXTRA_ROOTS:
        _EXTRA_ROOTS.append(resolved)


def allowed_roots() -> list[Path] | None:
    """Folders people may add folders from. ``None`` means anywhere not blocked.

    - ``COGNITRIX_ALLOWED_FOLDERS`` (os.pathsep separated) wins when set.
    - The desktop app runs on the person's own machine: anywhere not blocked.
    - A web server: only inside the app's working folder, so one user can't
      point an agent at the server's disk.
    """
    raw = app_setting('COGNITRIX_ALLOWED_FOLDERS', '').strip()
    if raw:
        return [Path(p).expanduser().resolve() for p in raw.split(os.pathsep) if p.strip()] + _EXTRA_ROOTS
    if os.environ.get('COGNITRIX_DESKTOP') == '1':
        return None
    return [Path(_settings().tools_root).expanduser().resolve(), *_EXTRA_ROOTS]


# ---------------------------------------------------------------------------
# Server-side folder browser (web app; the desktop app uses the OS picker)
# ---------------------------------------------------------------------------

MAX_BROWSE_ENTRIES = 1000
_BAD_FOLDER_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def browse_roots() -> list[Path]:
    """Where the folder browser starts: the allowed roots, else the home folder."""
    roots = allowed_roots()
    return roots if roots is not None else [Path.home().resolve()]


def _browsable(path: Path) -> bool:
    """A folder people may open in the browser and add from."""
    if is_blocked(path) or _inside(_norm(path), _norm(workspaces_root())):
        return False
    roots = allowed_roots()
    return roots is None or any(_inside(path, r) for r in roots)


def _open_browsable(raw: str) -> Path:
    candidate = Path(str(raw or '').strip()).expanduser()
    if not str(raw or '').strip() or not candidate.is_absolute():
        raise FolderError('Give a full folder path')
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise FolderError(f"Can't open '{raw}': {exc}") from None
    if not resolved.is_dir():
        raise FolderError(f"'{raw}' is not a folder on this machine")
    if not _browsable(resolved):
        raise FolderError(f"'{raw}' can't be opened here")
    return resolved


def _entry(path: Path, name: str | None = None) -> dict[str, Any]:
    return {'name': name or path.name or str(path), 'path': str(path), 'writable': os.access(path, os.W_OK)}


def browse_folder(path: str | None = None, *, hidden: bool = False) -> dict[str, Any]:
    """List the subfolders of ``path`` (never files) for the web folder browser.

    With no path it lists the starting folders. Every listed folder resolves
    inside the allowed roots: a link that points elsewhere is left out, and so
    are protected locations and chats' private scratch folders.
    """
    roots = browse_roots()
    if not path:
        return {'path': None, 'parent': None, 'entries': [_entry(r, str(r)) for r in roots if r.is_dir()],
                'truncated': False}
    folder = _open_browsable(path)
    parent = folder.parent
    restricted = allowed_roots() is not None
    if parent == folder or not _browsable(parent) or (restricted and any(_norm(folder) == _norm(r) for r in roots)):
        parent_path = None
    else:
        parent_path = str(parent)
    entries: list[dict[str, Any]] = []
    truncated = False
    try:
        children = sorted(folder.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        raise FolderError(f"Can't read '{folder}': {exc.strerror or exc}") from None
    for child in children:
        if not hidden and child.name.startswith('.'):
            continue
        try:
            if not child.is_dir():
                continue
            target = child.resolve()
        except OSError:
            continue
        if not _browsable(target):
            continue
        if len(entries) >= MAX_BROWSE_ENTRIES:
            truncated = True
            break
        entries.append(_entry(target, child.name))
    return {'path': str(folder), 'parent': parent_path, 'entries': entries, 'truncated': truncated,
            'writable': os.access(folder, os.W_OK)}


# ---------------------------------------------------------------------------
# Choosing the allowed folders (admins, Settings > Advanced)
# ---------------------------------------------------------------------------

def check_allowed(paths: Iterable[str]) -> list[dict[str, Any]]:
    """How each folder an admin wants to allow looks on this machine."""
    out: list[dict[str, Any]] = []
    for raw in paths:
        text = str(raw or '').strip()
        if not text:
            continue
        row: dict[str, Any] = {'path': text, 'ok': False, 'problem': ''}
        candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            row['problem'] = 'Give the full path, starting from the top of the disk.'
        else:
            try:
                resolved = candidate.resolve()
            except OSError as exc:
                row['problem'] = f"Can't be opened: {exc.strerror or exc}"
                out.append(row)
                continue
            row['path'] = str(resolved)
            if not resolved.exists():
                row['problem'] = 'There is no folder here on this machine.'
            elif not resolved.is_dir():
                row['problem'] = 'This is a file, not a folder.'
            elif is_blocked(resolved):
                row['problem'] = 'Protected: it holds keys, passwords or system files, or is a whole disk.'
            else:
                row['ok'] = True
                row['writable'] = os.access(resolved, os.W_OK)
        out.append(row)
    return out


def admin_browse(path: str | None = None, *, hidden: bool = False) -> dict[str, Any]:
    """Subfolders of any folder on this machine, for an admin choosing what to allow.
    Protected locations are listed but can't be chosen or opened."""
    def entry(target: Path, name: str | None = None) -> dict[str, Any]:
        blocked = is_blocked(target) and target.parent != target
        return {'name': name or target.name or str(target), 'path': str(target), 'can_allow': not is_blocked(target),
                'can_open': not blocked}

    if not path:
        starts = [Path.home().resolve()]
        if os.name == 'nt':
            starts += [Path(f'{letter}:\\') for letter in 'CDEFGH' if Path(f'{letter}:\\').exists()]
        else:
            starts.append(Path('/'))
        return {'path': None, 'parent': None, 'entries': [entry(p, str(p)) for p in starts if p.is_dir()],
                'truncated': False}
    candidate = Path(str(path).strip()).expanduser()
    if not candidate.is_absolute():
        raise FolderError('Give a full folder path')
    try:
        folder = candidate.resolve()
    except OSError as exc:
        raise FolderError(f"Can't open '{path}': {exc}") from None
    if not folder.is_dir():
        raise FolderError(f"'{path}' is not a folder on this machine")
    if is_blocked(folder) and folder.parent != folder:
        raise FolderError(f"'{path}' is protected and can't be opened here")
    entries: list[dict[str, Any]] = []
    truncated = False
    try:
        children = sorted(folder.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        raise FolderError(f"Can't read '{folder}': {exc.strerror or exc}") from None
    for child in children:
        if not hidden and child.name.startswith('.'):
            continue
        try:
            if not child.is_dir():
                continue
            target = child.resolve()
        except OSError:
            continue
        if len(entries) >= MAX_BROWSE_ENTRIES:
            truncated = True
            break
        entries.append(entry(target, child.name))
    return {'path': str(folder), 'parent': None if folder.parent == folder else str(folder.parent),
            'entries': entries, 'truncated': truncated, 'can_allow': not is_blocked(folder)}


def create_folder(parent: str, name: str) -> dict[str, Any]:
    """Make a new empty folder inside a browsable folder."""
    base = _open_browsable(parent)
    clean = str(name or '').strip()
    if not clean or clean in ('.', '..') or len(clean) > 120 or _BAD_FOLDER_NAME.search(clean):
        raise FolderError('Use a folder name without / \\ : * ? " < > |')
    target = base / clean
    try:
        target.mkdir()
    except FileExistsError:
        raise FolderError(f"'{clean}' already exists") from None
    except OSError as exc:
        raise FolderError(f"Can't create '{clean}': {exc.strerror or exc}") from None
    return _entry(target.resolve(), clean)


def validate_folder(
    path: str, access: str = WRITE, name: str = '', primary: bool = False,
    *, scratch: str | None = None,
) -> Folder:
    """Check one folder a person (or an approved request) wants to add.

    ``scratch`` is the chat's own scratch folder: it may stay in the list, but
    no other chat's scratch folder can be added. A folder someone chose can
    always be changed: there is no read only setting, and ``access`` (kept for
    lists saved before it went away) is not read.
    """
    raw = str(path or '').strip()
    if not raw:
        raise FolderError('Folder path is empty')
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        raise FolderError(f"'{raw}' is not a full path")
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise FolderError(f"Can't open '{raw}': {exc}") from None
    if not resolved.is_dir():
        raise FolderError(f"'{raw}' is not a folder on this machine")
    if is_blocked(resolved):
        raise FolderError(f"'{raw}' is a protected location and can't be used")
    if _inside(_norm(resolved), _norm(_repos_root())):
        raise FolderError(f"'{raw}' is a project's repository checkout. Agents get their own with Open Project Repo.")
    own_scratch = scratch is not None and _norm(resolved) == _norm(Path(scratch).resolve())
    if not own_scratch and _inside(_norm(resolved), _norm(workspaces_root())):
        raise FolderError(f"'{raw}' is another chat's private folder")
    roots = None if own_scratch else allowed_roots()
    if roots is not None and not any(_inside(resolved, r) for r in roots):
        raise FolderError(
            f"'{raw}' is outside the folders this server allows "
            f"({', '.join(str(r) for r in roots)})"
        )
    access = WRITE
    label = (name or '').strip()[:60] or resolved.name or str(resolved)
    return Folder(path=str(resolved), access=access, name=label, primary=bool(primary))


def normalize_folders(
    items: Iterable[Any] | None, *, validate: bool = True, scratch: str | None = None,
) -> list[Folder]:
    """Turn stored or submitted folders into a clean list.

    Drops duplicates, keeps at most MAX_FOLDERS and makes sure exactly one is
    primary. With ``validate`` (API input) each folder is checked and a bad
    one raises FolderError; stored lists skip folders that went missing.
    """
    out: list[Folder] = []
    seen: set[str] = set()
    for item in items or []:
        if isinstance(item, Folder):
            data = item.to_dict()
        elif isinstance(item, dict):
            data = item
        elif isinstance(item, str):
            data = {'path': item}
        else:
            if validate:
                raise FolderError('Each folder needs a path')
            continue
        try:
            folder = validate_folder(
                data.get('path', ''), WRITE, data.get('name', ''), bool(data.get('primary')),
                scratch=scratch,
            )
        except FolderError:
            if validate:
                raise
            continue
        key = os.path.normcase(folder.path)
        if key in seen:
            continue
        seen.add(key)
        out.append(folder)
        if len(out) > MAX_FOLDERS:
            if validate:
                raise FolderError(f'At most {MAX_FOLDERS} folders')
            out = out[:MAX_FOLDERS]
            break
    if out:
        primary_index = next((i for i, f in enumerate(out) if f.primary), 0)
        out = [
            Folder(f.path, f.access, f.name, i == primary_index) for i, f in enumerate(out)
        ]
        # Primary first: it's what relative paths and the shell start from.
        out.sort(key=lambda f: not f.primary)
    return out


def folders_to_dicts(folders: Iterable[Folder]) -> list[dict[str, Any]]:
    return [f.to_dict() for f in folders]


def read_only(folders: Iterable[Folder]) -> tuple[Folder, ...]:
    """Look-only copies, for a turn that may not change anything (a caller
    with limits, such as an API key). Never a setting a person picks."""
    return tuple(Folder(f.path, READ, f.name, f.primary) for f in folders)


def scratch_path(key: str) -> Path:
    safe = re.sub(r'[^A-Za-z0-9_.-]', '_', str(key or 'default'))[:80] or 'default'
    return workspaces_root() / safe


def scratch_folder(key: str) -> Folder:
    """A private read & write folder for one chat or task, made on first use."""
    path = scratch_path(key)
    path.mkdir(parents=True, exist_ok=True)
    return Folder(path=str(path.resolve()), access=WRITE, name='scratch', primary=True)


def legacy_default_folders() -> tuple[Folder, ...]:
    """The app's working folder, read & write: what every turn used before folders."""
    root = Path(_settings().tools_root).expanduser().resolve()
    return (Folder(path=str(root), access=WRITE, name=root.name or str(root), primary=True),)


# ---------------------------------------------------------------------------
# The running turn's folders
# ---------------------------------------------------------------------------

def active_folders() -> tuple[Folder, ...]:
    """This turn's folders, plus the shared apps folder every agent can write to
    and this chat's own checkouts of its project's repositories."""
    from cognitrix.tools.utils import current_execution_context
    folders = current_execution_context().folders
    return with_repo_folders(with_apps_folder(tuple(folders) if folders else legacy_default_folders()))


def _repos_root() -> Path:
    from cognitrix.projects.repos import repos_root
    return repos_root()


def repo_folders_for(
    project: Any,
    user_id: Any,
    *,
    session_id: Any = None,
    run_id: Any = None,
    read_only: bool = False,
    lead_session_id: Any = None,
    restricted: bool = False,
    device_host: bool = False,
) -> tuple[Folder, ...]:
    """Host checkouts of ``project.repos`` authorized for this turn.

    Includes the chat/task-run's own checkouts (WRITE, or READ if ``read_only``)
    and, for a swarm worker with a server-set ``lead_session_id`` in the same
    project and owner, read-only access to the lead chat's checkouts. Unrelated
    chats' checkouts and ``_clones/`` are never returned.
    """
    if device_host or restricted or project is None or not getattr(project, 'repos', None):
        return ()
    if not user_id or str(user_id) != str(getattr(project, 'user_id', '')):
        return ()
    try:
        from cognitrix.projects.repos import folder_names, host_folders, work_key
        names = tuple(folder_names(project.repos).values())
        if not names:
            return ()
        out: list[Folder] = []
        seen: set[Path] = set()
        own_key = work_key(session_id, run_id)
        if own_key:
            access = READ if read_only else WRITE
            for tree in host_folders(project.id, own_key, names):
                norm = _norm(tree)
                if norm not in seen:
                    seen.add(norm)
                    out.append(Folder(str(tree), access, tree.name, False))
        if lead_session_id and str(lead_session_id) != str(session_id or ''):
            lead_key = work_key(lead_session_id, None)
            if lead_key and lead_key != own_key:
                for tree in host_folders(project.id, lead_key, names):
                    norm = _norm(tree)
                    if norm not in seen:
                        seen.add(norm)
                        out.append(Folder(str(tree), READ, tree.name, False))
        return tuple(out)
    except Exception:
        return ()


def with_repo_folders(
    folders: Iterable[Folder],
    *,
    ctx: Any = None,
    project: Any = None,
    lead_session_id: Any = None,
) -> tuple[Folder, ...]:
    """``folders`` plus the worktrees Open Project Repo made for this chat (or
    task run) on this computer (projects/repos.py). Worked out from the turn's
    own project and chat, never stored, so no other chat's checkout can be
    reached."""
    folders = tuple(folders)
    if ctx is None:
        from cognitrix.tools.utils import current_execution_context
        ctx = current_execution_context()
    if getattr(ctx, 'device_host', False) or getattr(ctx, 'restricted', False):
        return folders
    if project is None:
        try:
            from cognitrix.projects.context import get as turn_project
            project = turn_project()
        except Exception:
            return folders
    lead_sid = lead_session_id if lead_session_id is not None else getattr(ctx, 'lead_session_id', None)
    trees = repo_folders_for(
        project,
        getattr(ctx, 'user_id', None),
        session_id=getattr(ctx, 'session_id', None),
        run_id=getattr(ctx, 'run_id', None),
        read_only=bool(getattr(ctx, 'read_only', False)),
        lead_session_id=lead_sid,
        restricted=bool(getattr(ctx, 'restricted', False)),
        device_host=bool(getattr(ctx, 'device_host', False)),
    )
    if not trees:
        return folders
    have = {_norm(f.root) for f in folders}
    extra = tuple(f for f in trees if _norm(f.root) not in have)
    return folders + extra


def primary_folder() -> Path:
    folders = active_folders()
    return next((f.root for f in folders if f.primary), folders[0].root)


def _norm(path: Path) -> Path:
    return Path(os.path.normcase(os.path.abspath(os.fspath(path))))


def lexical_path(value: str, base: Path | None = None) -> Path:
    candidate = Path(str(value)).expanduser()
    if candidate.drive and not candidate.is_absolute():
        raise PathEscapesRoot(f"Path '{value}' is not absolute")
    joined = candidate if candidate.is_absolute() else (base or primary_folder()) / candidate
    return Path(os.path.abspath(os.fspath(joined)))


def folder_for(path: Path, folders: Iterable[Folder] | None = None) -> Folder | None:
    """The most specific listed folder that holds ``path``."""
    target = _norm(path)
    best: Folder | None = None
    for folder in folders if folders is not None else active_folders():
        root = _norm(folder.root)
        if _inside(target, root) and (best is None or len(str(root)) > len(str(_norm(best.root)))):
            best = folder
    return best


def _names(folders: Iterable[Folder]) -> str:
    return ', '.join(f"{f.label} ({f.path})" for f in folders)


def resolve_path(value: str, *, write: bool = False) -> Path:
    """Resolve a tool's path inside this turn's folders.

    Relative paths start at the primary folder. Symlinks are followed before
    the check, so a link can't lead outside. Writes need a read & write folder.
    """
    folders = active_folders()
    lexical = lexical_path(value)
    folder = folder_for(lexical, folders)
    if folder is None:
        raise PathEscapesRoot(
            f"Path '{value}' is outside the working folders for this chat: {_names(folders)}. "
            "Ask the user to add the folder, or use Request Folder."
        )
    resolved = Path(os.path.realpath(os.fspath(lexical)))
    real_folder = folder_for(resolved, folders)
    if real_folder is None:
        raise PathEscapesRoot(f"Path '{value}' leads outside the working folders for this chat")
    # A folder the admin configured inside a protected place (say a test
    # setup) still works; otherwise protected places stay off limits.
    if is_blocked(resolved) and not is_blocked(real_folder.root):
        raise PathEscapesRoot(f"Path '{value}' is in a protected location")
    if write and not (folder.writable and real_folder.writable):
        ro = folder if not folder.writable else real_folder
        raise FolderReadOnly(
            f"This turn may only look at '{ro.label}', so '{value}' can't be changed."
        )
    return resolved


def folder_prompt(folders: Iterable[Folder]) -> str:
    folders = list(with_apps_folder(folders)) if folders else []
    if not folders:
        return ''
    lines = ['## Working folders', 'You can work with files in these folders:']
    for f in folders:
        bits = [] if f.writable else ['look only in this turn']
        if f.primary:
            bits.append('primary')
        lines.append(f"- {f.label}: {f.path}" + (f" ({', '.join(bits)})" if bits else ''))
    lines.append(
        'You can read and change files in these folders and everything inside them. '
        'Relative paths and shell commands start in the primary folder. Paths outside these folders are refused. '
        'If you need another folder, ask the user (or use the Request Folder tool if you have it).'
    )
    if any(_norm(f.root) == _norm(apps_root()) for f in folders):
        lines.append(
            f'Build web apps in the {APPS_FOLDER_NAME} folder ({apps_root()}), one subfolder per app '
            f'(e.g. {apps_root() / "team-dashboard"}), then publish that subfolder with Publish App. '
            'You can create and change files there without asking.'
        )
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# Granting a folder mid-turn (Request Folder, after approval)
# ---------------------------------------------------------------------------

FolderGrantSink = Callable[[Folder], None]
_grant_sink: contextvars.ContextVar[FolderGrantSink | None] = contextvars.ContextVar(
    'folder_grant_sink', default=None,
)


def set_grant_sink(sink: FolderGrantSink | None):
    return _grant_sink.set(sink)


def reset_grant_sink(token) -> None:
    _grant_sink.reset(token)


def grant_folder(folder: Folder) -> bool:
    """Add or upgrade a folder in the running chat. False when no chat is listening."""
    sink = _grant_sink.get()
    if sink is None:
        return False
    sink(folder)
    return True


def merge_folder(folders: list[Folder], new: Folder) -> list[Folder]:
    """Add ``new``, or upgrade the same folder to write access. Keeps the primary."""
    key = os.path.normcase(new.path)
    out: list[Folder] = []
    found = False
    for f in folders:
        if os.path.normcase(f.path) == key:
            found = True
            out.append(Folder(f.path, WRITE, f.name, f.primary))
        else:
            out.append(f)
    if not found:
        out.append(Folder(new.path, new.access, new.name, primary=not out))
    return out
